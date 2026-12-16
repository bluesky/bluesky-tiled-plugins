import copy
import os
import re
from collections import defaultdict

from event_model import DocumentNames, schema_validators
from tiled.utils import safe_json_dump

from .tracing import span_in_trace

_DESCRIPTOR_VALIDATOR = schema_validators[DocumentNames.descriptor]

# Metadata keys that live on the Tiled stream node but are not part of
# the `EventDescriptor` schema and must be stripped before validation.
_NON_DESCRIPTOR_KEYS = frozenset({"_config_updates", "stream_name"})


def _to_builtin(value):
    """Recursively convert a table cell into JSON-serializable builtins.

    A cell read back from the internal table may be a numpy array or,
    for an nD array column, a numpy object array whose elements are
    themselves numpy arrays. Calling `tolist()` only on the outer object
    leaves the inner arrays untouched, so recurse into the resulting
    lists to convert every level.
    """
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, list):
        return [_to_builtin(v) for v in value]
    return value


def build_descriptor_docs(raw_metadata, stream_name, run_start_uid=None):
    """Reconstruct the sequence of `EventDescriptor` documents for a
    single stream from the raw metadata dictionary cached on its Tiled node.

    The stored metadata on a Tiled node is user-arbitrary, so this
    helper narrows the raw metadata down to the fields that make up a
    valid `EventDescriptor` document (per the `event_model` schema)
    and validates the result before returning it. Sharing this
    assembly logic between the JSON-Seq exporter and the client
    `descriptors` properties keeps their output byte-identical.

    Parameters
    ----------
    raw_metadata : dict
        The `metadata()` payload of the stream node. May contain
        arbitrary keys; only the ones defined by the `EventDescriptor`
        schema are consumed. Any `_config_updates` list is unfolded
        into subsequent descriptor documents.
    stream_name : str
        The `name` field to place on every reconstructed descriptor.
    run_start_uid : str or None
        The UID of the `RunStart` document that owns this stream. When
        supplied, it is written to `run_start` on every descriptor.

    Returns
    -------
    list of dict
        One or more descriptor documents validated against the
        `event_model` `EventDescriptor` schema.
    """
    base = {k: v for k, v in raw_metadata.items() if k not in _NON_DESCRIPTOR_KEYS}
    base["name"] = stream_name
    if run_start_uid is not None:
        base["run_start"] = run_start_uid
    object_keys = defaultdict(list)
    for key, val in base.get("data_keys", {}).items():
        if obj_name := val.get("object_name"):
            object_keys[obj_name].append(key)
    base["object_keys"] = dict(object_keys)

    descriptors = [base]
    for upd in raw_metadata.get("_config_updates", []):
        desc = copy.deepcopy(descriptors[-1])
        if "uid" in upd:
            desc["uid"] = upd["uid"]
        if "time" in upd:
            desc["time"] = upd["time"]
        for obj_name, obj in upd.get("configuration", {}).items():
            for key in obj.get("data", {}):
                desc["configuration"][obj_name]["data"][key] = obj["data"][key]
                desc["configuration"][obj_name]["timestamps"][key] = obj["timestamps"][
                    key
                ]
        descriptors.append(desc)

    for desc in descriptors:
        _DESCRIPTOR_VALIDATOR.validate(desc)
    return descriptors


def _synthesize_multipart_template(uris):
    """Infer an old-style filename template from a list of concrete URIs.

    Given URIs like ``file:///.../frame_000000.tif``, ``.../frame_000001.tif``,
    return ``(base_uri, template, start_index)`` such that
    ``base_uri + template % (start_index + i) == uris[i]`` for every ``i``.

    Returns ``(None, None, None)`` if the URIs don't fit a single numeric-field
    pattern; callers should fall back to a different strategy in that case.
    """
    if not uris:
        return None, None, None
    if len(uris) == 1:
        # Nothing to infer; treat the whole URI as the base.
        return uris[0], "", 0
    prefix = os.path.commonprefix(uris)
    slash = prefix.rfind("/")
    prefix = prefix[: slash + 1] if slash >= 0 else prefix
    suffix0 = uris[0][len(prefix) :]
    match = re.search(r"\d+", suffix0)
    if not match:
        return None, None, None
    lo, hi = match.span()
    width = hi - lo
    pre, post = suffix0[:lo], suffix0[hi:]
    start_index = int(suffix0[lo:hi])
    template = f"{pre}%0{width}d{post}"
    for i, u in enumerate(uris):
        if u != prefix + template % (start_index + i):
            return None, None, None
    return prefix, template, start_index


async def json_seq_exporter(mimetype, adapter, metadata, filter_for_access):
    """Export BlueskyRun as newline-delimited sequence of JSON documents.

    This callback is to be configured on the server-side to enable exporting
    BlueskyRun objects in JSON-Seq format.

    The resulting stream yields strings, each of which is a JSON document
    representing one of the standard Bluesky documents: start, descriptor,
    event, stream_resource, stream_datum, and stop, in the appropriate order.

    For example:

    ```
    {"name": "start", "doc": {...}}
    {"name": "descriptor", "doc": {...}}
    {"name": "event", "doc": {...}}
    {"name": "stream_resource", "doc": {...}}
    {"name": "stream_datum", "doc": {...}}
    ...
    {"name": "stop", "doc": {...}}
    ```
    """
    for spec in adapter.specs:
        if spec.name == "BlueskyRun" and spec.version.startswith("3."):
            break
    else:
        raise ValueError("This exporter only works with BlueskyRun v3.x")

    with span_in_trace(
        "btp.export.json_seq", run_uid=metadata.get("start", {}).get("uid")
    ) as span:
        result = await _build_documents(adapter, metadata, filter_for_access)
        if span is not None:
            span.set_attribute("documents", len(result))

    # RFC 7464: each record is preceded by the ASCII record-separator
    # character (\x1E) and terminated by a newline.
    # `safe_json_dump` accepts types that the builtin `json` module rejects
    # (numpy arrays and scalars, datetime objects, ...). It returns UTF-8 bytes.
    for doc in result:
        yield "\x1e" + safe_json_dump(doc).decode("utf-8") + "\n"


async def _build_documents(adapter, metadata, filter_for_access) -> list[dict]:
    """The documents of the run, as {"name": ..., "doc": ...}, in order."""
    adapter = await filter_for_access(adapter)
    start_doc = {"name": "start", "doc": metadata.get("start", {})}
    result = []

    # Generate descriptors
    stream_names = await adapter.keys_range(offset=0, limit=None)
    if "streams" in stream_names:
        # Check for backward compatibility with the old layout (with an intermediate "streams" node)
        streams_adapter = await adapter.lookup_adapter(["streams"])
        if "BlueskyEventStream" not in {s.name for s in streams_adapter.specs}:
            adapter = streams_adapter
            stream_names = await adapter.keys_range(offset=0, limit=None)

    for desc_name in stream_names:
        desc_node = await adapter.lookup_adapter([desc_name])
        desc_meta = desc_node.metadata()
        part_names = set(
            await desc_node.keys_range(offset=0, limit=None)
        )  # Composite parts

        # Reconstruct the descriptor sequence through the shared helper
        # so the client `descriptors` properties and the exporter emit
        # byte-identical, schema-validated documents.
        descriptor_docs = build_descriptor_docs(
            dict(desc_meta),
            stream_name=desc_name,
            run_start_uid=metadata.get("start", {}).get("uid"),
        )
        desc_time_uids = [{"uid": d["uid"], "time": d["time"]} for d in descriptor_docs]
        for desc_doc in descriptor_docs:
            result.append({"name": "descriptor", "doc": desc_doc})

        # Generate events
        # 1. Internal tabular data
        row_data = {}  # seq_num -> {key: value}
        row_ts = {}  # seq_num -> {key: timestamp}
        row_time = {}  # seq_num -> row time
        table_ts = defaultdict(dict)  # seq_num -> {key: timestamp} for every ts_ column
        if "internal" in part_names:
            internal_node = await desc_node.lookup_adapter(["internal"])
            df = await internal_node.read()
            keys = [
                k
                for k in df.columns
                if k not in {"seq_num", "time"} and not k.startswith("ts_")
            ]
            # Timestamps for internal-array data keys stay in the table (only the
            # values are split off into child nodes), so keep them all around to
            # restore timestamps when merging those arrays back into events below.
            ts_keys = [k[len("ts_") :] for k in df.columns if k.startswith("ts_")]
            for row in df.to_dict(orient="records"):
                sn = row["seq_num"]
                row_time[sn] = row["time"]
                data = row_data.setdefault(sn, {})
                ts = row_ts.setdefault(sn, {})
                for k in keys:
                    data[k] = _to_builtin(row[k])
                    ts[k] = row[f"ts_{k}"]
                for k in ts_keys:
                    table_ts[sn][k] = row[f"ts_{k}"]

        # 2. Internal (non-external) array data lives in its own child nodes,
        # either as regular arrays (e.g. large or string arrays written as zarr)
        # or as `ragged` arrays. Merge them back into the event sequence so
        # re-ingest routes them through the internal-array / ragged paths rather
        # than mistaking them for external stream resources. Genuinely external
        # data keys carry an `external` marker and are handled as stream
        # resources further below.
        data_keys_meta = desc_meta.get("data_keys", {})
        internal_array_keys = set()
        for part_name in sorted(part_names.difference(("internal",))):
            if data_keys_meta.get(part_name, {}).get("external"):
                continue
            part_node = await desc_node.lookup_adapter([part_name])
            values = (await part_node.read()).tolist()
            internal_array_keys.add(part_name)
            # Assume array rows are ordered by seq_num; if the internal
            # table is present, seq_nums start at 1 and are contiguous.
            seq_nums = (
                sorted(row_data.keys()) if row_data else list(range(1, len(values) + 1))
            )
            for sn, val in zip(seq_nums, values):
                row_data.setdefault(sn, {})[part_name] = val
                row_ts.setdefault(sn, {})[part_name] = table_ts.get(sn, {}).get(
                    part_name, row_time.get(sn, 0.0)
                )

        for sn in sorted(row_data.keys()):
            desc_uid = desc_time_uids[0]["uid"]
            row_t = row_time.get(sn, 0.0)
            for _desc_uid_time in desc_time_uids[1:]:
                if _desc_uid_time["time"] <= row_t:
                    desc_uid = _desc_uid_time["uid"]
            event_doc = {
                "seq_num": sn,
                "time": row_t,
                "uid": f"event-{desc_uid}-{sn}",
                "descriptor": desc_uid,
                "data": row_data[sn],
                "timestamps": row_ts[sn],
            }
            result.append({"name": "event", "doc": event_doc})

        # Generate Stream Resources and Datums
        desc_uid = desc_node.metadata()["uid"]
        for data_key in part_names.difference(("internal",)).difference(
            internal_array_keys
        ):
            # Loop over data_keys for external data only
            sres_uid = f"sr-{desc_uid}-{data_key}"  # can be anything (unique)
            dkey_node = await desc_node.lookup_adapter([data_key])
            ds = (await dkey_node.data_sources(include_assets=True))[0]
            asset_uris = [
                a.data_uri
                for a in sorted(ds.assets, key=lambda a: a.num or 0)
                if a.parameter in {"data_uris", "data_uri"}
            ]
            parameters = dict(ds.parameters)

            total_shape = ds.structure.shape
            datum_shape = desc_node.metadata()["data_keys"][data_key]["shape"]
            # Infer join_method from the relationship between total_shape and
            # datum_shape. `stack` adds a leading dimension per datum;
            # `concat` merges datums along an existing leading dimension.
            is_stacked = len(total_shape) == len(datum_shape) + 1
            n_datums = (
                total_shape[0] if is_stacked else total_shape[0] // datum_shape[0]
            )

            # Persist the inferred join_method so the emitted stream_resource
            # can be re-ingested with the same semantics regardless of the
            # consolidator's default join_method.
            parameters.setdefault("join_method", "stack" if is_stacked else "concat")

            # Multi-file (multipart) data sources persist adapter-only
            # parameters and drop the original filename template. Re-derive
            # a template from the concrete asset URIs so the emitted
            # stream_resource can be re-ingested by a MultipartRelated
            # consolidator.
            datum_offset = 0
            if len(asset_uris) > 1 and "template" not in parameters:
                base_uri, template, start_index = _synthesize_multipart_template(
                    asset_uris
                )
                if template is not None:
                    uri = base_uri
                    parameters["template"] = template
                    parameters.setdefault("chunk_shape", [1])

                    # If files don't start at index 0, offset the datum
                    # indices so consolidator regenerates the same URIs.
                    if start_index and datum_shape[0]:
                        datum_offset = start_index // datum_shape[0]
                else:
                    uri = asset_uris[0]
            else:
                uri = asset_uris[0] if asset_uris else ds.assets[0].data_uri

            sres_doc = {
                "data_key": data_key,
                "uid": sres_uid,
                "run_start": metadata.get("start", {}).get("uid"),
                "mimetype": ds.mimetype,
                "parameters": parameters,
                "uri": uri,
            }
            result.append({"name": "stream_resource", "doc": sres_doc})

            # Generate a single stream_datum document for the entire stream
            sdat_uid = f"sd-{desc_uid}-{data_key}-0"  # can be anything (unique)
            sdat_doc = {
                "uid": sdat_uid,
                "stream_resource": sres_uid,
                "descriptor": desc_uid,
                "indices": {
                    "start": datum_offset,
                    "stop": datum_offset + n_datums,
                },
                "seq_nums": {
                    "start": datum_offset + 1,
                    "stop": datum_offset + n_datums + 1,
                },
            }
            result.append({"name": "stream_datum", "doc": sdat_doc})

    # Make sure that the order of documents is (approximately) correct
    result = sorted(
        result,
        key=lambda x: (
            x["doc"].get("time", float("inf")),
            {"stream_resource": 0, "stream_datum": 1}.get(x["name"], 2),
        ),
    )

    # Combine events into event_pages
    #     if modules_available("databroker"):
    #         from databroker.mongo_normalized import batch_documents
    #
    #         result = [
    #             {"name": x[0], "doc": x[1]}
    #             for x in batch_documents([(y["name"], y["doc"]) for y in result], size=1000)
    #         ]

    result.append({"name": "stop", "doc": metadata.get("stop", {})})
    return [start_doc, *result]
