import contextlib
import contextvars
import copy
import itertools
import logging
import math
from collections import defaultdict, deque, namedtuple
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import posixpath
from typing import Any, Optional, cast
import warnings

import httpx2
import numpy
import pyarrow
from event_model import (
    DocumentNames,
    DocumentRouter,
    RunRouter,
    schema_validators,
    unpack_datum_page,
    unpack_event_page,
)
from event_model.documents import (
    Datum,
    DatumPage,
    DocumentType,
    Event,
    EventDescriptor,
    EventPage,
    Resource,
    RunStart,
    RunStop,
    StreamDatum,
    StreamResource,
)
from event_model.documents.event_descriptor import DataKey
from event_model.documents.stream_datum import StreamRange
from tiled.client import from_profile, from_uri
from tiled.client.array import ArrayClient
from tiled.client.base import BaseClient
from tiled.client.container import Container
from tiled.client.dataframe import DataFrameClient
from tiled.client.utils import handle_error, retry_context
from tiled.structures.core import Spec
from tiled.utils import ensure_uri, safe_json_dump
from opentelemetry import trace
from packaging.version import Version

from ..tracing import tracer
from ..utils import truncate_json_overflow, split_table
from ._dispatcher import Dispatcher
from ._json_writer import JSONLinesWriter, JSONDictWriter
from .consolidators import (
    ConsolidatorBase,
    DataSource,
    Patch,
    consolidator_factory,
)
from ..clients.catalog_of_bluesky_runs import CatalogOfBlueskyRuns

# Aggregate the Event table rows and StreamDatums in batches before writing to Tiled.
# Each batch is one request, so keep it small enough for Events that carry arrays.
BATCH_SIZE = 200

# Maximum size of internal arrays from Event docs to write to tabular (SQL) storage; larger arrays will be written
# as zarr. Set to 0 to write all internal arrays as zarr, and -1 to write all internal arrays to tabular storage.
MAX_ARRAY_SIZE = 16

# Maximum number of columns in a single table; larger tables will be split into multiple tables
MAX_TABLE_COLUMNS = 1024

# The first version of the Tiled server that closes the streams of a node and of all
# the nodes below it in one request. An older server ignores the request to do so and
# closes the stream of that node alone. This is a release and not a development
# version: a server built from a commit after the previous release reports
# "0.2.26.dev..." whether or not it has this.
RECURSIVE_STREAM_CLOSE_VERSION = Version("0.2.26")

# Disallow using reserved words as data_keys identifiers
# Related: https://github.com/bluesky/event-model/pull/223
RESERVED_DATA_KEYS = ["time", "seq_num"]

# A lookup table for converting broad JSON types to numpy dtypes
JSON_TO_NUMPY_DTYPE = {
    "number": "<f8",
    "array": "<f8",
    "boolean": "|b1",
    "string": "<U0",
    "integer": "<i8",
}

# A lookup table for converting Bluesky spec names to MIME types
MIMETYPE_LOOKUP = defaultdict(
    lambda: "application/octet-stream",
    {
        "HDF5": "application/x-hdf5",
        "AD_HDF5": "application/x-hdf5",
        "AD_HDF5_SINGLE": "application/x-hdf5",
        "AD_HDF5_SWMR": "application/x-hdf5",
        "AD_HDF5_SWMR_STREAM": "application/x-hdf5",
        "AD_HDF5_SWMR_SLICE": "application/x-hdf5",
        "PIL100k_HDF5": "application/x-hdf5",
        "XSP": "application/x-hdf5",
        "XSP3": "application/x-hdf5",
        "XPS3": "application/x-hdf5",
        "XSP3_BULK": "application/x-hdf5",
        "XSP3_STEP": "application/x-hdf5",
        "AD_TIFF": "multipart/related;type=image/tiff",
        "AD_HDF5_GERM": "application/x-hdf5",
        "PIZZABOX_ENC_FILE_TXT_PD": "text/csv",
        "PANDA": "application/x-hdf5",
        "ROI_HDF5_FLY": "application/x-hdf5",
        "ROI_HDF51_FLY": "application/x-hdf5",
        "SIS_HDF51_FLY_STREAM_V1": "application/x-hdf5",
        "MERLIN_FLY_STREAM_V2": "application/x-hdf5",
        "MERLIN_HDF5_BULK": "application/x-hdf5",
        "TPX_HDF5": "application/x-hdf5",
        "EIGER2_STREAM": "application/x-hdf5",
        "NPY_SEQ": "multipart/related;type=application/x-npy",
        "ZEBRA_HDF51_FLY_STREAM_V1": "application/x-hdf5",
    },
)

logger = logging.getLogger(__name__)


def concatenate_stream_datums(*docs: StreamDatum):
    """Concatenate consecutive StreamDatum documents into a single StreamDatum document"""

    if len(docs) == 1:
        return docs[0]

    if len({doc["descriptor"] for doc in docs}) > 1:
        raise ValueError(
            "All StreamDatum documents must reference the same descriptor."
        )
    if len({doc["stream_resource"] for doc in docs}) > 1:
        raise ValueError(
            "All StreamDatum documents must reference the same stream_resource."
        )
    docs = tuple(sorted(docs, key=lambda doc: doc["indices"]["start"]))
    for d1, d2 in itertools.pairwise(docs):
        if d1["indices"]["stop"] != d2["indices"]["start"]:
            raise ValueError("StreamDatum documents must be consecutive.")

    return StreamDatum(
        uid=docs[-1]["uid"],
        stream_resource=docs[-1]["stream_resource"],
        descriptor=docs[-1]["descriptor"],
        indices=StreamRange(
            start=docs[0]["indices"]["start"], stop=docs[-1]["indices"]["stop"]
        ),
        seq_nums=StreamRange(
            start=docs[0]["seq_nums"]["start"], stop=docs[-1]["seq_nums"]["stop"]
        ),
    )


# A named tuple to cache references to external data from Event documents.
ExternalEventDataReference = namedtuple(
    "ExternalEventDataReference",
    [
        "datum_id",  # The UID of the Datum document that references this external data
        "data_key",  # The data_key of the external data
        "desc_uid",  # The UID of the EventDescriptor document that this datum belongs to
        "seq_num",  # The sequence number of the Event document
    ],
)


class _ConditionalBackup:
    """Callback to save Bluesky data if the primary callback fails.

    Callback that tries to call the primary callback and, if it fails, flushes
    the buffer to backup callbacks.

    Once an error has been encountered in the primary callback, the primary
    callback is *abandoned* for the remainder of the run: all documents
    (including the buffered ones already seen) are sent to the backup callbacks
    only. This guarantees that a failed run never receives further writes --
    in particular the Stop document -- from the primary, so a partially
    written run can not masquerade as a complete one; the full document
    stream is preserved in the backups for later replay.

    This callback is intended to be used with a `RunRouter` and process
    documents from a single Bluesky run.
    """

    def __init__(
        self,
        primary_callback: Callable,
        backup_callbacks: list[Callable],
        maxlen: int = 1_000_000,
    ):
        self.primary_callback = primary_callback
        self.backup_callbacks = backup_callbacks
        self._buffer: deque[tuple[str, DocumentType]] = deque(maxlen=maxlen)
        self._primary_failed = False

    def __call__(self, name: str, doc: DocumentType):
        self._buffer.append((name, doc))

        if not self._primary_failed:
            try:
                self.primary_callback(name, doc)
            except Exception:
                logger.exception(
                    f"Primary callback {type(self.primary_callback).__name__} failed "
                    f"while processing a {name!r} document. No further documents from "
                    "this run will be sent to the primary callback; the full run is "
                    "routed to the backup callbacks instead."
                )
                self._primary_failed = True

        if self._primary_failed:
            for buffered_name, buffered_doc in self._buffer:
                for bcb in self.backup_callbacks:
                    try:
                        bcb(buffered_name, buffered_doc)
                    except Exception:
                        logger.exception(
                            f"Backup callback {bcb.__class__.__name__} failed "
                            f"while processing a {buffered_name!r} document."
                        )
            self._buffer.clear()


class RunNormalizer(DocumentRouter):
    def __init__(
        self,
        patches: dict[str, Callable] | None = None,
        spec_to_mimetype: dict[str, str] | None = None,
    ):
        """Callback for updating Bluesky documents to their latest schema.

        This callback can be used to subscribe additional consumers that require
        the updated documents. Returns a shallow copy of the document to avoid modifying
        the original one.

        Parameters
        ----------

        patches : dict[str, Callable], optional
            A dictionary of patch functions to apply to the documents before modifying them.
            The keys are document names (e.g., "start", "stop", "descriptor", etc.), and the values
            are functions that take a document as input and return a modified document.
        spec_to_mimetype : dict[str, str], optional
            A dictionary mapping spec names to MIME types. This is used to convert `Resource`
            documents to the latest `StreamResource` schema.
            The supplied dictionary updates the default `MIMETYPE_LOOKUP` dictionary.
        """

        self._token_refs: dict[str, Callable] = {}
        self.dispatcher = Dispatcher()
        self.patches = patches or {}
        self.spec_to_mimetype = defaultdict(
            lambda: "application/octet-stream",
            {**MIMETYPE_LOOKUP, **(spec_to_mimetype or {})},
        )

        self._next_frame_index: dict[tuple[str, str], dict[str, int]] = defaultdict(
            lambda: {"carry": 0, "index": 0}
        )
        self._datum_cache: dict[str, Datum] = {}
        self._ext_ref_cache: list[
            ExternalEventDataReference
        ] = []  # Cache for references to external Event data
        self._desc_name_by_uid: dict[str, str] = {}
        self._sres_cache: dict[str, StreamResource] = {}
        self._emitted: set[str] = (
            set()
        )  # UIDs of the StreamResource documents that have been emitted
        self._int_keys: set[str] = set()  # Names of internal data_keys
        self._ext_keys: set[str] = set()
        self._specs_by_resource_uid = {}  # Keep track of spec by Resource uid, used to enrich datum_kwargs
        self.notes: list[
            str
        ] = []  # Human-readable notes about modifications made to the documents

    def _convert_resource_to_stream_resource(
        self, doc: Resource | StreamResource
    ) -> StreamResource:
        """Make changes to and return a shallow copy of StreamRsource dictionary adhering to the new structure.

        Kept for back-compatibility with old StreamResource schema from event_model<1.20.0
        or Resource documents that are converted to StreamResources.
        """
        stream_resource_doc = cast("StreamResource", doc)

        if "mimetype" not in doc:
            # The document is a `Resource` or a < v1.20 `StreamResource`.
            # Both are converted to latest version `StreamResource`.
            for expected_key in ("spec", "root", "resource_path", "resource_kwargs"):
                if expected_key not in doc:
                    raise RuntimeError(
                        f"`Resource` or `StreamResource` legacy document is missing a '{expected_key}'"
                    )

            # Convert the Resource (or old StreamResource) document to a StreamResource document
            resource_dict = cast("dict", doc)
            resource_spec = resource_dict.pop("spec")
            stream_resource_doc["mimetype"] = self.spec_to_mimetype[resource_spec]
            stream_resource_doc["parameters"] = resource_dict.pop("resource_kwargs", {})

            # Compose `root` and `resource_path` into a single path, then canonicalize as a URI.
            # A trailing `/` on `resource_path` is meaningful -- it signals the directory-URI convention
            # that the template will later append a filename to -- but `Path.absolute()` inside
            # `ensure_uri` normalizes it away, so we preserve and reattach it explicitly.
            resource_path = resource_dict.pop("resource_path", "")
            if root := resource_dict.pop("root", None):
                head = "/" if resource_path.startswith("/") else ""
                resource_path = posixpath.join(root + head, resource_path.lstrip("/"))
            tail = "/" if resource_path.endswith("/") else ""
            stream_resource_doc["uri"] = ensure_uri(resource_path).rstrip("/") + tail

            # Keep the Bluesky spec name in parameters
            stream_resource_doc["parameters"]["spec"] = resource_spec

            # Add the internal path within HDF5 files to the parameters for known Bluesky specs
            existing_dataset = stream_resource_doc["parameters"].get("dataset")
            if resource_spec in {"AD_HDF5", "AD_HDF5_SINGLE", "AD_HDF5_SWMR", "HDF5"}:
                stream_resource_doc["parameters"]["dataset"] = (
                    existing_dataset or "/entry/data/data"
                )
            elif resource_spec in {"XSP", "XSP3", "TPX_HDF5"}:
                stream_resource_doc["parameters"]["dataset"] = (
                    existing_dataset or "/entry/instrument/detector/data"
                )

        # Rename "frame_per_point" to a more recent (yet also deprecated) "multiplier"
        if val := stream_resource_doc["parameters"].pop("frame_per_point", None):
            stream_resource_doc["parameters"]["multiplier"] = val

        # Ensure that the internal path within HDF5 files is referenced with "dataset" parameter
        if stream_resource_doc["mimetype"] == "application/x-hdf5":
            stream_resource_doc["parameters"]["dataset"] = stream_resource_doc[
                "parameters"
            ].pop(
                "path",
                stream_resource_doc["parameters"].pop("dataset", ""),
            )

        # Ensure that only the necessary fields are present in the StreamResource document
        stream_resource_doc["data_key"] = stream_resource_doc.get("data_key", "")
        required_keys = {"data_key", "mimetype", "parameters", "uid", "uri"}
        for key in set(stream_resource_doc.keys()).difference(required_keys):
            stream_resource_doc.pop(key)  # type: ignore

        return stream_resource_doc

    def _convert_datum_to_stream_datum(
        self, datum_doc: Datum, data_key: str, desc_uid: str, seq_num: int
    ) -> tuple[StreamResource | None, StreamDatum]:
        """Convert the Datum document to the StreamDatum format

        This conversion requires (and is triggered when) the Event document is received. The function also returns
        a corresponding StreamResource document, if it hasn't been emitted yet.

        Parameters
        ----------

        datum_doc : Datum
            The Datum document to convert.
        data_key : str
            The data_key of the external data in the Event document; this parameter must be included in the new
            StreamResource document.
        desc_uid : str
            The UID of the EventDescriptor document that this datum belongs to.
        seq_num : int
            The sequence number of the Event document that this datum belongs to; 1-base index.

        Returns
        -------
        sres_doc : StreamResource, optional
            The corresponding StreamResource document, if it hasn't been emitted yet, otehrwise -- None.
        sdat_doc : StreamDatum
            The StreamDatum document corresponding to the Datum document.
        """

        # Some Datums contain datum_kwargs and the 'frame' field, which indicates the last index of the
        # frame. This should take precedence over the 'seq_num' field in the Event document. Keep the
        # last frame index in memory, since next Datums may refer to more than one frame (it is
        # assumed that Events always refer to a single frame). If `point_number` is provided in the
        # datum_kwargs, use it as the index.
        # There are cases when the frame_index is reset during the scan (e.g. if Datums for the same
        # data_key belong to different Resources), so the 'carry' field is used to keep track of the
        # previous frame index.
        # In case when the index needs to RESET for each Resource, the `indices` dictionary should be
        # included in the datum_kwargs directly.

        sres_uid = datum_doc["resource"]
        datum_kwargs = datum_doc.get("datum_kwargs", {})
        if indices := datum_kwargs.pop("indices", None):
            index_start, index_stop = indices["start"], indices["stop"]
        elif (point_number := datum_kwargs.pop("point_number", None)) is not None:
            index_start, index_stop = point_number, point_number + 1
        elif (frame := datum_kwargs.pop("frame", None)) is not None:
            desc_name = self._desc_name_by_uid[desc_uid]
            _next_index = self._next_frame_index[(desc_name, data_key)]
            index_start = sum(_next_index.values())
            _next_index["index"] = frame + 1
            index_stop = sum(_next_index.values())
            if index_stop < index_start:
                # The datum is likely referencing a next Resource, but the indexing must continue
                _next_index["carry"] = index_start
                index_stop = sum(_next_index.values())
        else:
            index_start, index_stop = seq_num - 1, seq_num
        indices = StreamRange(start=index_start, stop=index_stop)
        seq_nums = StreamRange(start=index_start + 1, stop=index_stop + 1)

        # Produce the Resource document, if needed (add data_key to match the StreamResource schema)
        # Emit a copy of the StreamResource document with a new uid scoped by
        # (resource, descriptor, data_key) so multiple descriptors that reference the same Resource
        # each get their own StreamResource and land on their own node in Tiled.
        sres_doc = None
        new_sres_uid = f"{sres_uid}-{desc_uid}-{data_key}"
        if (sres_uid in self._sres_cache) and (new_sres_uid not in self._emitted):
            sres_doc = copy.deepcopy(self._sres_cache[sres_uid])
            sres_doc["data_key"] = data_key
            sres_doc["parameters"].update(datum_kwargs)
            sres_doc["uid"] = new_sres_uid

        # Produce the StreamDatum document
        sdat_doc = StreamDatum(
            uid=datum_doc["datum_id"],
            stream_resource=new_sres_uid,
            descriptor=desc_uid,
            indices=indices,
            seq_nums=seq_nums,
        )

        return sres_doc, sdat_doc

    def start(self, doc: RunStart):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("start"):
            doc = patch(doc)
        self.emit(DocumentNames.start, doc)

    def stop(self, doc: RunStop):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("stop"):
            doc = patch(doc)

        # If there are any cached references to external data, emit StreamResources and StreamDatums now
        for datum_id, data_key, desc_uid, seq_num in self._ext_ref_cache:
            if datum_doc := self._datum_cache.pop(datum_id, None):
                sres_doc, sdat_doc = self._convert_datum_to_stream_datum(
                    datum_doc, data_key, desc_uid, seq_num
                )
                if (sres_doc is not None) and (sres_doc["uid"] not in self._emitted):
                    self.emit(DocumentNames.stream_resource, sres_doc)
                    self._emitted.add(sres_doc["uid"])
                self.emit(DocumentNames.stream_datum, sdat_doc)
            else:
                raise RuntimeError(
                    f"Cannot emit StreamDatum for {data_key} because the corresponding Datum document is missing."
                )

        doc["_run_normalizer_notes"] = (
            self.notes or []
        )  # Add notes about modifications to the stop document

        self.emit(DocumentNames.stop, doc)

    def descriptor(self, doc: EventDescriptor):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("descriptor"):
            doc = patch(doc)

        # Rename data_keys that use reserved words, "time" and "seq_num"
        for name in RESERVED_DATA_KEYS:
            if name in doc["data_keys"].keys():
                if f"{name}_" in doc["data_keys"].keys():
                    raise ValueError(
                        f"Cannot rename {name} to {name}_ because it already exists"
                    )
                doc["data_keys"][f"{name}_"] = doc["data_keys"].pop(name)
                for obj_data_keys_list in doc.get("object_keys", {}).values():
                    if name in obj_data_keys_list:
                        obj_data_keys_list.remove(name)
                        obj_data_keys_list.append(f"{name}_")
                self.notes.append(
                    f"Renamed data_key '{name}' to '{name}_' in stream {doc['name']}"
                )

        # Rename some fields (in-place) to match the current schema for the descriptor
        # Loop over all dictionaries that specify data_keys (both event data_keys or configuration data_keys)
        conf_data_keys = (
            obj["data_keys"].values() for obj in doc.get("configuration", {}).values()
        )
        for data_keys_spec in itertools.chain(
            doc["data_keys"].values(), *conf_data_keys
        ):
            # Determine numpy data type. From highest precedent to lowest:
            # 1. Try 'dtype_descr', optional, if present -- this is a structural dtype
            # 2. Try 'dtype_numpy', optional in the document schema.
            # 3. Try 'dtype_str', an old convention predataing 'dtype_numpy', not in the schema.
            # 4. Get 'dtype', required by the schema, which is a fuzzy JSON spec like 'number'
            #    and make a best effort to convert it to a numpy spec like '<u8'.
            # 5. If unable to do any of the above, do not set 'dtype_numpy' at all.
            dtype_descr = data_keys_spec.pop("dtype_descr", [])  # type: ignore
            dtype_str = data_keys_spec.pop("dtype_str", None)  # type: ignore
            if dtype_numpy := (
                list(map(list, dtype_descr))
                or data_keys_spec.get("dtype_numpy", dtype_str)
                or JSON_TO_NUMPY_DTYPE.get(data_keys_spec["dtype"])
            ):
                data_keys_spec["dtype_numpy"] = dtype_numpy

            # Ensure that shape is not None; otherwise, set it to an empty tuple
            if "shape" in data_keys_spec and data_keys_spec.get("shape") is None:
                data_keys_spec["shape"] = ()

        # Ensure that all event data_keys have object_name assigned, if known (for consistency)
        # If "object_keys" are not present, do not reconstruct them -- they are optional
        for obj_name, data_keys_list in doc.get("object_keys", {}).items():
            for key in data_keys_list:
                doc["data_keys"][key]["object_name"] = obj_name

        # Keep names of external and internal data_keys
        data_keys = doc.get("data_keys", {})
        self._int_keys.update(
            {k for k, v in data_keys.items() if "external" not in v.keys()}
        )
        self._ext_keys.update(
            {k for k, v in data_keys.items() if "external" in v.keys()}
        )
        for key in self._ext_keys:
            if key in data_keys:
                # Make sure the value of "external" is not None
                if data_keys[key].get("external") is None:
                    data_keys[key]["external"] = ""

        # Keep a reference to the descriptor name (stream) by its uid
        self._desc_name_by_uid[doc["uid"]] = doc["name"]

        # Emit the updated descriptor document
        self.emit(DocumentNames.descriptor, doc)

    def event(self, doc: Event):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("event"):
            doc = patch(doc)

        # Part 0. ----- Preprocessing -----
        # Rename data_keys that use reserved words, "time" and "seq_num"
        for name in RESERVED_DATA_KEYS:
            if name in doc["data"].keys():
                doc["data"][f"{name}_"] = doc["data"].pop(name)
                doc["timestamps"][f"{name}_"] = doc["timestamps"].pop(name)
            if name in doc.get("filled", {}).keys():
                doc["filled"][f"{name}_"] = doc["filled"].pop(name)

        # Part 1. ----- Internal Data -----
        # Emit a new Event with _internal_ data: select only keys without 'external' flag or those that are filled
        filled = doc.pop("filled", {})
        event_keys = [k for k in self._int_keys if filled.get(k, True)] + [
            k for k in self._ext_keys if filled.get(k, False)
        ]
        event_doc = copy.copy(
            doc
        )  # Keep another copy with the external data_keys intact
        event_doc["data"] = {k: v for k, v in doc["data"].items() if k in event_keys}
        event_doc["timestamps"] = {
            k: v for k, v in doc["timestamps"].items() if k in event_keys
        }
        self.emit(DocumentNames.event, event_doc)

        # Part 2. ----- External Data -----
        # Process _external_ data: Loop over all referenced Datums and all external data keys that are not filled
        for data_key, datum_id in doc["data"].items():
            if data_key not in set(self._ext_keys).difference(event_keys):
                continue  # Skip internal data_keys
            if datum_doc := self._datum_cache.pop(datum_id, None):
                sres_doc, sdat_doc = self._convert_datum_to_stream_datum(
                    datum_doc,
                    data_key,
                    desc_uid=doc["descriptor"],
                    seq_num=doc["seq_num"],
                )
                if (sres_doc is not None) and (sres_doc["uid"] not in self._emitted):
                    self.emit(DocumentNames.stream_resource, sres_doc)
                    self._emitted.add(
                        sres_doc["uid"]
                    )  # Mark the StreamResource as emitted
                self.emit(DocumentNames.stream_datum, sdat_doc)
            else:
                # This Event references a Datum that has not been received yet; cache and process it later
                missing = ExternalEventDataReference(
                    datum_id, data_key, doc["descriptor"], doc["seq_num"]
                )
                self._ext_ref_cache.append(missing)

    def resource(self, doc: Resource):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("resource"):
            doc = patch(doc)

        # Keep a reference to the spec of this Resource, if present
        doc["spec"] = doc.get("spec", "").upper()
        self._specs_by_resource_uid[doc["uid"]] = doc["spec"]

        # Convert the Resource document to StreamResource format
        self._sres_cache[doc["uid"]] = self._convert_resource_to_stream_resource(doc)

    def stream_resource(self, doc: StreamResource):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("stream_resource"):
            doc = patch(doc)

        # Convert the StreamResource document to the latest schema
        doc = self._convert_resource_to_stream_resource(doc)
        self.emit(DocumentNames.stream_resource, doc)

    def stream_datum(self, doc: StreamDatum):
        doc = copy.deepcopy(doc)
        if patch := self.patches.get("stream_datum"):
            doc = patch(doc)
        self.emit(DocumentNames.stream_datum, doc)

    def datum(self, doc: Datum):
        doc = copy.deepcopy(doc)
        # Mark the Datum document with the spec of the corresponding Resource, if known
        if spec := self._specs_by_resource_uid.get(doc["resource"]):
            doc["datum_kwargs"] = doc.get("datum_kwargs", {}) | {"_resource_spec": spec}

        # Apply any user-defined patches (may depend on the spec in `_resource_spec`)
        if patch := self.patches.get("datum"):
            doc = patch(doc)

        # Keep the Datum document in memory until it is referenced by an Event document
        self._datum_cache[doc["datum_id"]] = doc

    def datum_page(self, doc: DatumPage):
        for _doc in unpack_datum_page(doc):
            self.datum(_doc)

    def event_page(self, doc: EventPage):
        for _doc in unpack_event_page(doc):
            self.event(_doc)

    def emit(self, name, doc):
        """Check the document schema and send to the dispatcher"""
        schema_validators[name].validate(doc)
        self.dispatcher.process(name, doc)

    def subscribe(self, func, name="all"):
        """Convenience function for dispatcher subscription"""
        token = self.dispatcher.subscribe(func, name)
        self._token_refs[token] = func
        return token

    def unsubscribe(self, token):
        """Convenience function for dispatcher un-subscription"""
        self._token_refs.pop(token, None)
        self.dispatcher.unsubscribe(token)


class _RunWriter(DocumentRouter):
    def __init__(
        self,
        client: BaseClient,
        batch_size: int = BATCH_SIZE,
        max_array_size: int = MAX_ARRAY_SIZE,
        validate: bool = False,
        ignore_errors: Optional[list[str]] = None,
        streaming: bool = True,
        max_workers: int = 1,
    ):
        """Write documents from a single Bluesky Run into Tiled.

        This callback is intended to be used with a `RunRouter` and process documents from a single Bluesky run.
        It creates a new Tiled Container for the run and writes the internal data provided in Event documents
        as well as registers external files provided in StreamResource and StreamDatum documents.

        The callback is intended to be used with the most recent version of EventModel; to support legacy
        schemas, use the `RunNormalizer` callback first to update the documents before writing them to Tiled.

        Parameters
        ----------

        client : BaseClient
            The Tiled client to use for writing the data.

        See `TiledWriter` for the other parameters.
        """

        self.client = client
        self.root_node: None | Container = None
        self._desc_nodes: dict[
            str, Container
        ] = {}  # references to the descriptor nodes by their uid's and names
        self._sres_nodes: dict[str, BaseClient] = {}
        self._internal_tables: dict[
            str, DataFrameClient
        ] = {}  # references to the internal tables by desc_names
        self._internal_arrays: dict[
            str, ArrayClient
        ] = {}  # refs to the internal arrays by desc_name/data_key
        self._stream_resource_cache: dict[str, StreamResource] = {}
        self._consolidators: dict[str, ConsolidatorBase] = {}
        # The node of the external data of a data_key is registered when its data
        # is first written, which can be later than when its Consolidator is made.
        # These keep what is needed to register it: by sres_uid, the `full_data_key`
        # (desc_name + data_key) of the node; by `full_data_key`, the node of its
        # stream and, once it is registered, the metadata it was registered with.
        self._full_data_keys: dict[str, str] = {}
        self._sres_desc_nodes: dict[str, Container] = {}
        self._sres_metadata: dict[str, dict[str, Any]] = {}
        # The uris of the nodes of external data that were updated after they were
        # registered. Tiled publishes an update on the stream of the node itself (and
        # the registration of a node on the stream of its parent).
        self._updated_sres_uris: set[str] = set()
        self._internal_data_cache: dict[str, list[dict[str, Any]]] = defaultdict(list)
        # sres_uid : (concatenated) StreamDatum
        self._external_data_cache: dict[str, StreamDatum] = {}
        # data_keys corresponding to internal dxata written as arrays, by desc_name
        self._int_array_keys: dict[str, set[str]] = defaultdict(set)
        # data_keys with array data of inconsistent length, by desc_name
        self._int_ragged_array_keys: dict[str, set[str]] = defaultdict(set)
        # Mapping of dimension size -> shared dimension name for internal arrays,
        # by desc_name, so equal-sized dimensions align in the xarray Dataset.
        self._int_dims_names: dict[str, dict[int, str]] = defaultdict(dict)
        self._batch_size: int = batch_size
        self._max_array_size: int = max_array_size  # Max array size in SQL
        self._validate: bool = validate
        self._streaming: bool = streaming
        self._max_workers: int = max_workers
        self.ignore_errors = ignore_errors or []
        self.data_keys: dict[str, DataKey] = {}
        self.access_tags: list[str] | None = None
        self.notes: list[str] = []
        # The trace span of writing the run, from its Start to its Stop document, and
        # whether an operation on the run is being traced within it
        self._span: trace.Span | None = None
        self._in_traced_operation = False

    @contextlib.contextmanager
    def _traced(self, name: str, **attributes):
        """A span of an operation on the run in Tiled, as the current span.

        The documents of a run arrive in separate calls, so the span of the run can not
        be the current span while they are handled; the span of an operation is made
        a child of it instead (and of the operation in progress, if any; an error is
        recorded on all of them). Without a span of the run, nothing is recorded.
        """
        if self._span is None:
            yield
            return
        attributes = {k: v for k, v in attributes.items() if v is not None}
        if self._in_traced_operation:
            with tracer.start_as_current_span(name, attributes=attributes):
                yield
            return
        self._in_traced_operation = True
        try:
            with trace.use_span(self._span):
                with tracer.start_as_current_span(name, attributes=attributes):
                    yield
        finally:
            self._in_traced_operation = False

    def _map(self, func: Callable[[Any], Any], items: Iterable[Any]) -> list[Any]:
        """Call `func` on each item and return the results, in the order of the items.

        With `max_workers` > 1 the calls are made concurrently, in threads, each in a
        copy of the current context so that its spans join the current trace. All the
        calls are then made, even if one fails, and the first error (in the order of
        the items) is raised.
        """
        items = list(items)
        if self._max_workers <= 1 or len(items) <= 1:
            return [func(item) for item in items]
        with ThreadPoolExecutor(min(self._max_workers, len(items))) as executor:
            futures = [
                executor.submit(contextvars.copy_context().run, func, item)
                for item in items
            ]
        return [future.result() for future in futures]

    def _internal_dims(
        self, desc_name: str, shape: tuple[int | None, ...]
    ) -> tuple[str, ...]:
        """Return dimension names for an internal array.

        The leading (event) dimension is always `time`. Each subsequent
        dimension of a known size is named after that size, reusing a name for
        every recurrence of the size across all internal arrays in the stream,
        so equal-sized dimensions align in the xarray Dataset while different
        sizes stay distinct; these use a `dim_int_{i}` prefix. A dimension of
        unknown size (`None`, i.e. a ragged/variable-length dimension) can not
        be shared and is named `dim_rgd_{axis}` per array by its axis position.
        Both prefixes distinguish internal dimensions from external (regular)
        dimension names.
        """
        names = self._int_dims_names[desc_name]
        dims = ["time"]
        for axis, size in enumerate(shape[1:], start=1):
            if size is None:
                dims.append(f"dim_rgd_{axis}")
                continue
            if size not in names:
                names[size] = f"dim_int_{len(names) + 1}"
            dims.append(names[size])
        return tuple(dims)

    def _write_internal_data(
        self, data_cache: list[dict[str, Any]], desc_node: Container
    ):
        """Write the internal data table to Tiled and clear the cache."""

        desc_name = desc_node.item["id"]  # Name of the descriptor (stream)
        with self._traced(
            "btp.internal_data.write", stream=desc_name, rows=len(data_cache)
        ):
            self._do_write_internal_data(data_cache, desc_node, desc_name)

    def _do_write_internal_data(
        self, data_cache: list[dict[str, Any]], desc_node: Container, desc_name: str
    ):
        # 1. Write internal array data, if any; remove it from the tabular data
        for key in self._int_array_keys[desc_name]:
            arr_lst = [row[key] for row in data_cache if key in row]
            if not arr_lst:
                # No data received for this key in the current batch (e.g. it was
                # supplied out-of-band as an external stream resource); nothing to write.
                continue

            # Pad the arrays with NaNs to make them the same length if necessary
            min_len, max_len = (
                min(len(row) for row in arr_lst),
                max(len(row) for row in arr_lst),
            )
            if min_len != max_len:
                arr_lst = [row + [numpy.nan] * (max_len - len(row)) for row in arr_lst]
                msg = (
                    f"Array lengths for key '{key}' in stream '{desc_name}' are not consistent: "
                    f"min={min_len}, max={max_len}; the arrays are padded with NaNs."
                )
                logger.warning(msg)
                self.notes.append(msg)

            # Build the numpy array for this batch. For an existing node reuse its
            # dtype; otherwise take the declared dtype, letting numpy infer it
            # (e.g. a fixed-width string dtype) when the declared dtype is `Object`.
            arr_client = self._internal_arrays.get(f"{desc_name}/{key}")
            metadata = truncate_json_overflow(self.data_keys.get(key, {}))
            dtype = (
                arr_client.dtype
                if arr_client is not None
                else (metadata.get("dtype_numpy") or None)
            )
            if dtype is not None and numpy.dtype(dtype).kind == "O":
                dtype = None
            try:
                array = numpy.array(arr_lst, dtype=dtype)
            except ValueError as e:
                logger.error(
                    f"Error creating numpy array for key '{key}' in stream '{desc_name}': {e}."
                )
                array = numpy.array(arr_lst)
                logger.warning(f"Falling back to default dtype '{array.dtype}'")

            # A zero-length dimension can not be stored as a zarr array because
            # zarr can not chunk a zero-length dimension. Rather than fail the write
            # for the whole run, leave the values in the tabular data so they are
            # stored in the SQL table with their original dtype.
            if 0 in array.shape:
                msg = (
                    f"Internal array data for key '{key}' in stream '{desc_name}' has a "
                    f"zero-length dimension (shape {array.shape}) and can not be stored "
                    f"as a zarr array; it is stored in the internal table instead."
                )
                logger.warning(msg)
                self.notes.append(msg)
                continue

            # The array is written as a zarr node, so remove it from the tabular data.
            for row in data_cache:
                row.pop(key, None)

            # Create a new "internal" array data node or update the existing one
            if arr_client is None:
                metadata["dtype_numpy"] = str(array.dtype)
                arr_client = desc_node.write_array(
                    array,
                    key=key,
                    metadata=metadata,
                    dims=self._internal_dims(desc_name, array.shape),
                    access_tags=self.access_tags,
                )

                self._internal_arrays[f"{desc_name}/{key}"] = arr_client
                self.notes.append(
                    f"Internal array data for '{key}' in stream '{desc_name}' written as zarr."
                )
            else:
                arr_client.patch(
                    array,
                    offset=arr_client.shape[:1],
                    extend=True,
                )

        # 2. Write internal ragged array data, if any; remove it from the tabular data
        for key in self._int_ragged_array_keys[desc_name]:
            try:
                from tiled.structures.ragged import make_ragged_array
            except ImportError as err:
                raise ImportError(
                    "Writing ragged (variable-length) array data requires optional "
                    "dependencies. Install them with: "
                    "pip install bluesky-tiled-plugins[ragged]"
                ) from err

            arr_lst = [row.pop(key) for row in data_cache if key in row]
            shape = (len(arr_lst), *self.data_keys[key].get("shape", ()))
            array = make_ragged_array(arr_lst, shape=shape)

            # Create a new ragged array data node or update the existing one
            if not (arr_client := self._internal_arrays.get(f"{desc_name}/{key}")):
                metadata = truncate_json_overflow(self.data_keys.get(key, {}))
                arr_client = desc_node.write_ragged(
                    array,
                    key=key,
                    metadata=metadata,
                    dims=self._internal_dims(desc_name, shape),
                    access_tags=self.access_tags,
                )
                self._internal_arrays[f"{desc_name}/{key}"] = arr_client
                self.notes.append(
                    f"Internal data for '{key}' in stream '{desc_name}' written as ragged array."
                )
            else:
                arr_client.patch(array, offset=arr_client.shape[0], extend=True)

        # 3. Write internal tabular data; all data_keys for arrays have been removed from data_cache on step 1
        if not (table := pyarrow.Table.from_pylist(data_cache)):
            return  # Nothing to write

        suffix_and_tables = [("", table)]
        if table.num_columns > MAX_TABLE_COLUMNS:
            suffix_and_tables = [
                (f"_{i}", tab)
                for i, tab in enumerate(split_table(table, MAX_TABLE_COLUMNS))
            ]

        for suffix, table in suffix_and_tables:
            if not (df_client := self._internal_tables.get(f"{desc_name}{suffix}")):
                # Create a new "internal" data node and write the initial piece of data
                metadata = {
                    k: v for k, v in self.data_keys.items() if k in table.column_names
                }
                metadata = truncate_json_overflow(metadata)
                # Replace any nulls in the schema with string type
                schema = copy.copy(table.schema)
                for i, field in enumerate(table.schema):
                    if pyarrow.types.is_null(field.type):
                        schema = schema.set(i, field.with_type(pyarrow.string()))
                    elif pyarrow.types.is_list(field.type) and pyarrow.types.is_null(
                        field.type.value_type
                    ):
                        schema = schema.set(
                            i, field.with_type(pyarrow.list_(pyarrow.string()))
                        )
                # Initialize the table and keep a reference to the client
                df_client = desc_node.create_appendable_table(
                    schema=schema,
                    key=f"internal{suffix}",
                    metadata=metadata,
                    access_tags=self.access_tags,
                )
                self._internal_tables[f"{desc_name}{suffix}"] = df_client

            self._append_with_retry(df_client, table, desc_name)

    def _append_with_retry(self, df_client: DataFrameClient, table, desc_name: str):
        """Append rows to the internal table, retrying on transient errors.

        The Tiled client deliberately does not retry an append whose request may
        have already been processed by the server (e.g. the response was lost to
        a read timeout), because a retry can duplicate the appended rows. For
        Bluesky event data we accept that trade-off rather than failing the run.
        Such a retry is forced here, with a warning and a note recorded in the run
        metadata so that possibly duplicated rows can be identified later.

        Client errors (4xx) are not retried -- they would fail again."""
        try:
            df_client.append_partition(0, table)
            return
        except (httpx2.TransportError, httpx2.HTTPStatusError) as err:
            if (
                isinstance(err, httpx2.HTTPStatusError)
                and err.response.status_code < 500
                and err.response.status_code != 429
            ):
                raise  # A client error (4xx); retrying would not help.
            min_seq_num, max_seq_num = pyarrow.compute.min_max(
                table["seq_num"]
            ).values()
            if min_seq_num == max_seq_num:
                msg = f"Affected 'seq_num': {min_seq_num}."
            else:
                msg = f"Affected 'seq_num' range: {min_seq_num} - {max_seq_num}."
            msg = (
                f"Appending {table.num_rows} rows to the internal table of stream "
                f"'{desc_name}' failed with {err!r}; forcing a retry. If the failed "
                "attempt was in fact processed by the server, the rows may be duplicated."
                f" {msg}"
            )
            logger.warning(msg)
            self.notes.append(msg)

        for attempt in retry_context():
            with attempt:
                df_client.append_partition(0, table)

    def _update_consolidator(self, doc: StreamDatum):
        """Register the external data from StreamDatum in the Consolidator"""

        sres_uid, desc_uid = doc["stream_resource"], doc["descriptor"]
        sres_node, consolidator = self.get_sres_node(sres_uid, desc_uid)
        patch = consolidator.consume_stream_datum(doc)
        return sres_node, consolidator, patch

    def _update_data_source_for_node(
        self, node: BaseClient, data_source: DataSource, patch: Patch | None = None
    ):
        """Update DataSource of the node in Tiled corresponding to the StreamResource"""
        self._updated_sres_uris.add(node.uri)
        with self._traced(
            "btp.data_source.update",
            data_key=node.item["id"],
            patch_shape=patch.shape if patch else None,
        ):
            self._do_update_data_source_for_node(node, data_source, patch)

    def _do_update_data_source_for_node(
        self, node: BaseClient, data_source: DataSource, patch: Patch | None = None
    ):
        # Get and set the ID of the existing DataSource record
        data_source.id = node.data_sources()[0].id

        # Backompatibility: if the server is older than 0.2.4,
        # it can not accept the "properties" field in the data source.
        # This can be removed in later releases.
        if Version(node.context.server_info.library_version) < Version("0.2.4"):
            data_source = {
                k: v for k, v in asdict(data_source).items() if k != "properties"
            }

        for attempt in retry_context():
            with attempt:
                handle_error(
                    node.context.http_client.put(
                        node.uri.replace("/metadata/", "/data_source/", 1),
                        content=safe_json_dump({"data_source": data_source}),
                        params={
                            "patch_shape": ",".join(map(str, patch.shape)),
                            "patch_offset": ",".join(map(str, patch.offset)),
                        }
                        if patch
                        else None,
                    )
                )

    def _write_external_data(self, doc: StreamDatum):
        """Register (or update) the external data from StreamDatum in Tiled"""

        sres_node, consolidator, patch = self._update_consolidator(doc)
        self._update_data_source_for_node(
            sres_node, consolidator.get_data_source(), patch
        )

    def start(self, doc: RunStart):
        self._span = tracer.start_span(
            "btp.run.write",
            attributes={
                k: v
                for k, v in (
                    ("btp.run.uid", doc["uid"]),
                    ("btp.run.scan_id", doc.get("scan_id")),
                    ("btp.run.plan_name", doc.get("plan_name")),
                )
                if v is not None
            },
        )
        with self._traced("btp.run.start"):
            self._create_root_node(doc)

    def _create_root_node(self, doc: RunStart):
        doc = copy.copy(doc)
        self.access_tags = doc.pop("tiled_access_tags", None)  # type: ignore
        extra_specs = doc.pop("tiled_specs", None) or []
        self.root_node = self.client.create_container(
            key=doc["uid"],
            metadata={"start": truncate_json_overflow(dict(doc))},
            specs=[
                *(
                    s
                    if isinstance(s, Spec)
                    else Spec(s)
                    if isinstance(s, str)
                    else Spec(**s)
                    for s in extra_specs
                ),
                Spec("BlueskyRun", version="3.0"),
            ],
            access_tags=self.access_tags,
        )

    def _close_stream_tree(self) -> None:
        if self.root_node is None:
            return
        with self._traced("btp.run.close_streams"):
            self._do_close_stream_tree()

    def _do_close_stream_tree(self) -> None:
        if self._close_all_streams_at_once():
            return
        # Close the streams one by one: those of the data nodes, then those of the
        # streams of the run, then that of the run. A node of external data that was
        # registered with its complete data (see `streaming`) and not updated since
        # has no stream to close: nothing was published on it, and closing it would
        # only start one. Validation may have updated any of them.
        seen_uris: set[str] = set()
        levels: list[list[BaseClient]] = []
        for nodes in (
            itertools.chain(
                self._internal_arrays.values(),
                self._internal_tables.values(),
                (
                    node
                    for node in self._sres_nodes.values()
                    if self._validate or node.uri in self._updated_sres_uris
                ),
            ),
            self._desc_nodes.values(),
            (self.root_node,),
        ):
            levels.append([])
            for node in nodes:
                if node.uri not in seen_uris:
                    seen_uris.add(node.uri)
                    levels[-1].append(node)

        def close(node: BaseClient) -> Exception | None:
            try:
                node.close_stream()
            except Exception as error:
                logger.exception("Failed to close Tiled stream %s", node.uri)
                return error
            return None

        errors = [
            error
            for level in levels
            for error in self._map(close, level)
            if error is not None
        ]
        if errors:
            raise errors[0]

    def _close_all_streams_at_once(self) -> bool:
        """Close the streams of the run and of all the nodes in it, in one request.

        Returns False if the server cannot do this. Nothing is closed then, unless
        the server reports a version that can and still ignores the request: it has
        closed the stream of the run, which is closed again after those of its nodes.
        """
        node = cast("Container", self.root_node)
        server_version = Version(node.context.server_info.library_version)
        if server_version < RECURSIVE_STREAM_CLOSE_VERSION:
            return False
        for attempt in retry_context():
            with attempt:
                response = handle_error(
                    node.context.http_client.delete(
                        node.uri.replace("/metadata/", "/stream/close/", 1),
                        params={"recursive": True},
                    )
                )
        # A server that ignores `recursive` closes the stream of the run only, and
        # does not report how many streams it closed.
        content = response.json() if response.content else None
        return isinstance(content, dict) and "closed" in content

    def stop(self, doc: RunStop):
        if self.root_node is None:
            raise RuntimeError(
                "RunWriter is not properly initialized: no Start document has been recorded."
            )
        try:
            with self._traced("btp.run.stop", exit_status=doc.get("exit_status")):
                self._finish(doc)
        finally:
            self._span.end()

    def _finish(self, doc: RunStop):
        # Write the cached internal data
        for desc_name, data_cache in self._internal_data_cache.items():
            if data_cache:
                self._write_internal_data(
                    data_cache, desc_node=self._desc_nodes[desc_name]
                )
                data_cache.clear()

        # Write the cached StreamDatums data.
        # Only update the data_source _once_ per each StreamResource node, even if consuming multiple StreamDatums.
        patches: dict[str, list[Patch]] = defaultdict(list)  # by full_data_key
        for stream_datum_doc in self._external_data_cache.values():
            sres_uid = stream_datum_doc["stream_resource"]
            if self._streaming:
                _, _, patch = self._update_consolidator(stream_datum_doc)
            else:
                # Nobody follows the run: a node that is not registered yet is registered
                # below, when all its StreamDatums are consumed, with its complete data.
                consolidator = self._get_consolidator(
                    sres_uid, stream_datum_doc["descriptor"]
                )
                patch = consolidator.consume_stream_datum(stream_datum_doc)
            patches[self._full_data_keys[sres_uid]].append(patch)

        def write_data_source(full_data_key: str) -> BaseClient:
            if (sres_node := self._sres_nodes.get(full_data_key)) is None:
                return self._register_sres_node(full_data_key)
            self._update_data_source_for_node(
                sres_node,
                self._consolidators[full_data_key].get_data_source(),
                patch=Patch.combine_patches(patches[full_data_key]),
            )
            return sres_node

        for full_data_key, sres_node in zip(
            patches, self._map(write_data_source, patches)
        ):
            self._sres_nodes[full_data_key] = sres_node
        for sres_uid, full_data_key in self._full_data_keys.items():
            self._sres_nodes[sres_uid] = self._sres_nodes[full_data_key]

        # If the metadata on a consolidator (e.g. `frame_per_point`) is no longer what its node
        # was registered with, update the node
        def update_metadata(full_data_key: str) -> None:
            self._sres_nodes[full_data_key].update_metadata(
                metadata=self._consolidators[full_data_key].metadata,
                drop_revision=True,
            )

        self._map(
            update_metadata,
            [
                full_data_key
                for full_data_key, metadata in self._sres_metadata.items()
                if self._consolidators[full_data_key].metadata != metadata
            ],
        )

        # Concurrent requests are more than some servers can handle (see `max_workers`)
        if self._max_workers > 1:
            self._check_sres_nodes()

        # Write the stop document to the metadata, include notes from the normalizer, if any
        notes = list(dict.fromkeys(doc.pop("_run_normalizer_notes", []) + self.notes))
        md_update = {"stop": doc, **({"notes": notes} if notes else {})}
        self.root_node.update_metadata(metadata=md_update, drop_revision=True)

        # Validate the run if requested; this will raise an error if the run is invalid.
        # TODO: Validation in TiledWriter is deprecated and will be removed in a future release.
        if self._validate:
            with self._traced("btp.run.validate"):
                self.root_node.validate(
                    ignore_errors=self.ignore_errors, raise_on_error=True
                )
        self._close_stream_tree()

    def _check_sres_nodes(self) -> None:
        """Check that the nodes of all the data_keys with external data are in Tiled

        Each stream that has external data is listed, which takes one request for
        every 100 nodes in it. An error is raised if a node is not listed in its stream.
        """
        data_keys: dict[str, set[str]] = defaultdict(set)  # by the uri of the stream
        desc_nodes: dict[str, Container] = {}
        for full_data_key, desc_node in self._sres_desc_nodes.items():
            desc_nodes[desc_node.uri] = desc_node
            data_keys[desc_node.uri].add(self._consolidators[full_data_key].data_key)

        missing: list[str] = []
        for uri, desc_node in desc_nodes.items():
            desc_name = desc_node.item["id"]
            with self._traced(
                "btp.stream.check", stream=desc_name, data_keys=len(data_keys[uri])
            ):
                found = set(desc_node.keys())
            missing.extend(
                f"{desc_name}/{data_key}" for data_key in sorted(data_keys[uri] - found)
            )
        if missing:
            raise RuntimeError(
                f"Tiled does not have {len(missing)} of the nodes of external data that "
                f"were written to it: {', '.join(missing)}. The server may not be able to "
                "handle concurrent writes (max_workers > 1)."
            )

    def descriptor(self, doc: EventDescriptor):
        desc_name = doc["name"]  # Name of the descriptor/stream
        self.data_keys.update(doc.get("data_keys", {}))

        # Create a new Container with "composite" spec for the stream if it does not exist
        # Since the data_keys are guaranteed to be unique, we don't need to perform client-side validation of the
        # "composite" spec constraints and can use the `.base` (Container) client directly.
        if desc_name not in self._desc_nodes.keys():
            metadata = {
                k: v
                for k, v in doc.items()
                if k not in {"name", "object_keys", "run_start"}
            }
            with self._traced("btp.stream.create", stream=desc_name):
                desc_node = self.root_node.create_container(
                    key=desc_name,
                    metadata=truncate_json_overflow(metadata),
                    specs=[
                        Spec("BlueskyEventStream", version="3.0"),
                        Spec("composite"),
                    ],
                    access_tags=self.access_tags,
                ).base

            # Keep track of data_keys for internal array data to be written as zarr or ragged, if any
            for key, val in doc.get("data_keys", {}).items():
                if ("external" not in val.keys()) and (val.get("dtype") == "array"):
                    if None in val.get("shape", ()):
                        self._int_ragged_array_keys[desc_name].add(key)
                    elif 0 <= self._max_array_size < math.prod(val.get("shape", ())):
                        self._int_array_keys[desc_name].add(key)
                    elif (dtype_numpy := val.get("dtype_numpy")) and numpy.dtype(
                        dtype_numpy
                    ).kind in {"U", "S", "O"}:
                        # String/bytes/object arrays can not be stored in SQL in a
                        # readable form, so always write them as zarr arrays.
                        self._int_array_keys[desc_name].add(key)
        else:
            # Rare Case: This new descriptor likely updates stream configs mid-experiment
            # We assume tha the full descriptor has been already received, so we don't need to store everything
            # but only the uid, timestamp, and also data and timestamps in configuration (without conf specs).
            desc_node = self._desc_nodes[desc_name]
            updates = desc_node.metadata.get("_config_updates", []) + [
                {"uid": doc["uid"], "time": doc["time"]}
            ]
            if conf_meta := doc.get("configuration"):
                updates[-1].update({"configuration": conf_meta})
            # Update the metadata with the new configuration
            metadata = {"_config_updates": truncate_json_overflow(updates)}
            with self._traced("btp.stream.update", stream=desc_name):
                desc_node.update_metadata(metadata=metadata, drop_revision=True)

        self._desc_nodes[doc["uid"]] = self._desc_nodes[desc_name] = (
            desc_node  # Keep a reference to the node
        )

    def event(self, doc: Event):
        desc_uid = doc["descriptor"]
        desc_name = self._desc_nodes[desc_uid].item[
            "id"
        ]  # Name of the descriptor (stream)

        # Do not write the data immediately; collect it in a cache and write in bulk later
        data_cache = self._internal_data_cache[desc_name]
        row = {"seq_num": doc["seq_num"], "time": doc["time"], **doc["data"]}
        row.update({f"ts_{k}": v for k, v in doc["timestamps"].items()})
        data_cache.append(row)

        if len(data_cache) >= self._batch_size:
            self._write_internal_data(data_cache, desc_node=self._desc_nodes[desc_uid])
            data_cache.clear()

    def event_page(self, doc: EventPage):
        for _doc in unpack_event_page(doc):
            self.event(_doc)

    def stream_resource(self, doc: StreamResource):
        self._stream_resource_cache[doc["uid"]] = doc

    def _get_consolidator(
        self, sres_uid: str, desc_uid: str | None = None
    ) -> ConsolidatorBase:
        """Get the Consolidator of the data_key in StreamResource

        If it does not exist, make it from a cached StreamResource document, unless
        there is one for the same data_key already: this is then an additional
        StreamResource, whose data is concatenated with the existing one. No request
        is made to Tiled.

        The consolidators are referenced by both:
        - sres_uid: the uid of the StreamResource document
        - desc_name + data_key: the name of the descriptor (stream) and the data_key
        """

        if sres_uid in self._consolidators:
            return self._consolidators[sres_uid]

        if sres_uid not in self._stream_resource_cache:
            raise RuntimeError(
                f"Stream Resource {sres_uid} is referenced before being received."
            )
        if not desc_uid:
            raise RuntimeError(
                "Descriptor uid must be specified to initialize a Stream Resource node"
            )

        # Define `full_data_key` as desc_name + _ + data_key to ensure uniqueness across streams
        sres_doc = self._stream_resource_cache[sres_uid]
        desc_node = self._desc_nodes[desc_uid]
        full_data_key = (
            f"{desc_node.item['id']}_{sres_doc['data_key']}"  # desc_name + data_key
        )

        # Check if there already exists a Consolidator for this data_key
        if full_data_key in self._consolidators:
            consolidator = self._consolidators[full_data_key]
            consolidator.update_from_stream_resource(sres_doc)
        else:
            consolidator = consolidator_factory(sres_doc, desc_node.metadata)
            self._sres_desc_nodes[full_data_key] = desc_node

        self._consolidators[sres_uid] = self._consolidators[full_data_key] = (
            consolidator
        )
        self._full_data_keys[sres_uid] = full_data_key

        return consolidator

    def _register_sres_node(self, full_data_key: str) -> BaseClient:
        """Register the node of the external data of a data_key in Tiled

        The node gets the data source and the metadata that its Consolidator has now.
        """
        consolidator = self._consolidators[full_data_key]
        desc_node = self._sres_desc_nodes[full_data_key]
        data_source = consolidator.get_data_source()
        metadata = copy.deepcopy(consolidator.metadata)
        with self._traced(
            "btp.data_source.register",
            stream=desc_node.item["id"],
            data_key=consolidator.data_key,
            mimetype=data_source.mimetype,
        ):
            sres_node = desc_node.new(
                key=consolidator.data_key,
                structure_family=data_source.structure_family,
                data_sources=[data_source],
                metadata=metadata,
                specs=[],
                access_tags=self.access_tags,
            )
        self._sres_metadata[full_data_key] = metadata
        return sres_node

    def get_sres_node(
        self, sres_uid: str, desc_uid: str | None = None
    ) -> tuple[BaseClient, ConsolidatorBase]:
        """Get the Tiled node and the associate Consolidator corresponding to the data_key in StreamResource

        If the node does not exist, register it from a cached StreamResource document. Keep a reference to the
        node and the corresponding Consolidator object. If the node already exists, return the existing one.

        The nodes and consolidators are referenced by both:
        - sres_uid: the uid of the StreamResource document
        - desc_name + data_key: the name of the descriptor (stream) and the data_key
        """

        consolidator = self._get_consolidator(sres_uid, desc_uid)
        if sres_uid not in self._sres_nodes:
            full_data_key = self._full_data_keys[sres_uid]
            if full_data_key not in self._sres_nodes:
                self._sres_nodes[full_data_key] = self._register_sres_node(
                    full_data_key
                )
            self._sres_nodes[sres_uid] = self._sres_nodes[full_data_key]

        return self._sres_nodes[sres_uid], consolidator

    def stream_datum(self, doc: StreamDatum):
        if self._batch_size <= 1:
            # If batch size is 1, write the StreamDatum immediately
            self._write_external_data(doc)
            return

        # Try to concatenate and cache the StreamDatum document to process it later
        sres_uid = doc["stream_resource"]
        if cached_stream_datum_doc := self._external_data_cache.pop(sres_uid, None):
            try:
                _doc = concatenate_stream_datums(cached_stream_datum_doc, doc)
                if (
                    _doc["indices"]["stop"] - _doc["indices"]["start"]
                    >= self._batch_size
                ):
                    self._write_external_data(_doc)
                else:
                    self._external_data_cache[sres_uid] = _doc
            except ValueError:
                # If concatenation fails, write the cached document and then the new one immediately
                self._write_external_data(cached_stream_datum_doc)
                self._write_external_data(doc)
        else:
            self._external_data_cache[sres_uid] = doc


class TiledWriter:
    def __init__(
        self,
        client: BaseClient,
        *,
        normalizer: type[DocumentRouter] | None = RunNormalizer,
        patches: dict[str, Callable] | None = None,
        spec_to_mimetype: dict[str, str] | None = None,
        backup_directory: str | None = None,
        backup_dictionary: dict | None = None,
        batch_size: int = BATCH_SIZE,
        max_array_size: int = MAX_ARRAY_SIZE,
        validate: Optional[bool] = None,
        ignore_errors: Optional[list[str]] = None,
        streaming: bool = True,
        max_workers: int = 1,
    ):
        """Callback for writing metadata and data from Bluesky documents into Tiled.

        This callback relies on the `RunRouter` to route documents from one or more runs into
        independent instances of the `_RunWriter` callback. The `RunRouter` is responsible for
        creating a new instance of the `_RunWriter` for each run.

        Parameters
        ----------

        client : `tiled.client.BaseClient`
            The Tiled client to use for writing data. This client must be initialized with
            the appropriate credentials and connection parameters to access the Tiled server.
        normalizer : Optional[DocumentRouter]
            A callback for normalizing Bluesky documents to the latest schema. If not provided,
            the default `RunNormalizer` will be used. The supplied normalizer should accept
            `patches` and `spec_to_mimetype` (or `**kwargs`) for initialization.
            To disable normalization and pass the incoming document directly to _RunWriter,
            set this parameter to `None`.
        patches : Optional[dict[str, Callable]]
            A dictionary of patch functions to apply to specific document types before normalizing
            and writing them. The keys should be the document names (e.g., "start", "stop",
            "descriptor", etc.), and the values should be functions that take a document and return
            a modified document of the same type.
            This argument is ignored if `normalizer` is set to `None`.
        spec_to_mimetype : Optional[dict[str, str]]
            A dictionary mapping spec names to MIME types. This is used to convert `Resource` documents
            to the latest `StreamResource` schema. If not provided, the default mapping will be used.
            This argument is ignored if `normalizer` is set to `None`.
        backup_directory : Optional[str]
            If specified, this directory will be used to back up runs that fail to be written
            to Tiled. All documents for the entire Bluesky Run will be written in JSONLines format,
            allowing for recovery in case of errors during the writing process.
        batch_size : int
            The number of Events or StreamDatums collect before writing them to Tiled (default 200).
            This is useful for reducing the number of write operations and improving performance when
            writing large amounts of data (e.g. database migration). For streaming applications,
            it is recommended to set this parameter to <= 1, so that each Event or StreamDatum is written
            to Tiled immediately after they are received.
        validate : bool
            If True, validate all data sources before writing to Tiled. This requires the access to the
            files on the client or remote validation endpoint to be enabled on the server.
        streaming : bool
            Set to False if the runs are not followed live by clients subscribed to them in Tiled, as when
            migrating existing data. A node of external data that is only written at the end of the run
            (see `batch_size`) is then registered with its complete data, in one request, instead of being
            registered empty and then updated. Subscribers are told of the new node, but not of new data
            in it, which is why this is not the default. Such a node has no stream of its own, so none
            is closed for it at the end of the run, unless the server closes the streams of all the
            nodes of the run at once.
        max_workers : int
            The number of threads that write the nodes of external data at the end of a run (default 1:
            they are written one by one). The documents are always handled one at a time, in the order
            they arrive. Only the requests that the Stop document causes for different nodes, which do
            not depend on each other, are sent concurrently, and all of them are answered before the
            Stop document is recorded and the streams are closed. With more than one worker, the nodes
            of a stream are not created in the order of its data_keys, which is the order in which
            Tiled lists them. The server must be able to handle concurrent writes: one whose catalog
            is a SQLite database in memory, as in tests and demonstrations, is not. With more than
            one worker, each stream that has external data is therefore listed before the Stop
            document is recorded (one more request, or one for every 100 nodes of the stream), and
            an error is raised if a node that was written is not in it.
        """

        self.client = client.include_data_sources()
        self.patches = patches or {}
        self.spec_to_mimetype = spec_to_mimetype or {}
        self.backup_directory = backup_directory
        self.backup_dictionary = backup_dictionary
        self._normalizer = normalizer
        self._run_router = RunRouter([self._factory])
        self._batch_size = batch_size
        self._max_array_size = max_array_size
        if validate:
            warnings.warn(
                "The `validate` argument of TiledWriter is deprecated and will be removed in a "
                "future release. Please consider validating the run after it has been written "
                "using the `BlueskyRunV3.validate` method on the Tiled client instead.",
                DeprecationWarning,
                stacklevel=2,
            )
        self._validate = bool(validate)
        self.ignore_errors = ignore_errors or []
        self._streaming = streaming
        if max_workers < 1:
            raise ValueError(f"max_workers must be at least 1, not {max_workers}")
        self._max_workers = max_workers

    def _factory(self, name, doc):
        """Factory method to create a callback for writing a single run into Tiled.

        If `normalizer` is specified, create a RunNormalizer callback to update documents
        to the latest schema before writing them to Tiled.

        If `backup_directory` or `backup_dictionary` is specified, create a JSONLinesWriter
        or JSONDictWriter callbacks to back up the documents.
        """
        cb = run_writer = _RunWriter(
            self.client,
            batch_size=self._batch_size,
            max_array_size=self._max_array_size,
            validate=self._validate,
            ignore_errors=self.ignore_errors,
            streaming=self._streaming,
            max_workers=self._max_workers,
        )

        if self._normalizer:
            # If normalize is True, create a RunNormalizer callback to update documents to the latest schema
            cb = self._normalizer(
                patches=self.patches, spec_to_mimetype=self.spec_to_mimetype
            )
            cb.subscribe(run_writer)

        backup_callbacks = []
        if self.backup_directory:
            backup_callbacks.append(JSONLinesWriter(self.backup_directory))
        if self.backup_dictionary is not None:
            backup_callbacks.append(JSONDictWriter(self.backup_dictionary))
        if backup_callbacks:
            cb = _ConditionalBackup(cb, backup_callbacks)

        return [cb], []

    @classmethod
    def from_uri(
        cls,
        uri,
        *,
        normalizer: type[DocumentRouter] | None = RunNormalizer,
        patches: dict[str, Callable] | None = None,
        spec_to_mimetype: dict[str, str] | None = None,
        backup_directory: str | None = None,
        batch_size: int = BATCH_SIZE,
        max_array_size: int = MAX_ARRAY_SIZE,
        validate: Optional[bool] = None,
        streaming: bool = True,
        max_workers: int = 1,
        **kwargs,
    ):
        client = from_uri(uri, **kwargs)
        return cls(
            client,
            normalizer=normalizer,
            patches=patches,
            spec_to_mimetype=spec_to_mimetype,
            backup_directory=backup_directory,
            batch_size=batch_size,
            max_array_size=max_array_size,
            validate=validate,
            streaming=streaming,
            max_workers=max_workers,
        )

    @classmethod
    def from_profile(
        cls,
        profile,
        *,
        normalizer: type[DocumentRouter] | None = RunNormalizer,
        patches: dict[str, Callable] | None = None,
        spec_to_mimetype: dict[str, str] | None = None,
        backup_directory: str | None = None,
        batch_size: int = BATCH_SIZE,
        max_array_size: int = MAX_ARRAY_SIZE,
        validate: Optional[bool] = None,
        streaming: bool = True,
        max_workers: int = 1,
        **kwargs,
    ):
        client = from_profile(profile, **kwargs)
        return cls(
            client,
            normalizer=normalizer,
            patches=patches,
            spec_to_mimetype=spec_to_mimetype,
            backup_directory=backup_directory,
            batch_size=batch_size,
            max_array_size=max_array_size,
            validate=validate,
            streaming=streaming,
            max_workers=max_workers,
        )

    def __call__(self, name, doc):
        self._run_router(name, doc)


class _RunInserter:
    def __init__(self, client: CatalogOfBlueskyRuns):
        self._client = client

    def __call__(self, name, doc):
        self._client.post_document(name, doc)


class TiledInserter:
    """Callback for _inserting_ plain documents into Tiled

    This mimics the behavior of Databroker's `insert` method, which allows to insert
    documents into MongoDB collections without normalization or validation.
    """

    def __init__(
        self,
        client: CatalogOfBlueskyRuns,
        name: str,
        *,
        backup_directory: str | None = None,
        backup_dictionary: dict | None = None,
    ):
        self.name = name  # needed to mimic the databroker.Broker api
        self.client = client
        self.backup_directory = backup_directory
        self.backup_dictionary = backup_dictionary
        self._run_router = RunRouter([self._factory])

    def _factory(self, name, doc):
        """Factory method to create a callback for processing a single Bluesky run

        If backup_directory or backup_dictionary are specified, create conditional
        backup callback(s) for saving documents as JSON.
        """
        cb = _RunInserter(self.client)

        backup_callbacks = []
        if self.backup_directory:
            backup_callbacks.append(JSONLinesWriter(self.backup_directory))
        if self.backup_dictionary is not None:
            backup_callbacks.append(JSONDictWriter(self.backup_dictionary))
        if backup_callbacks:
            cb = _ConditionalBackup(cb, backup_callbacks)

        return [cb], []

    def insert(self, name, doc):
        self(name, doc)

    def __call__(self, name, doc):
        self._run_router(name, doc)
