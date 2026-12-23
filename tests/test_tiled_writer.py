import json
import logging
import os
import uuid
from collections.abc import Iterator
from typing import cast
from urllib.parse import parse_qs, urlparse

import httpx2

from bluesky import RunEngine
import bluesky.plan_stubs as bps
import bluesky.plans as bp
import h5py
import numpy as np
import ophyd.sim
import pytest
import tifffile as tf
from bluesky.protocols import (
    Collectable,
    HasName,
    Readable,
    Reading,
    StreamAsset,
    WritesStreamAssets,
)
from event_model.documents.event_descriptor import DataKey
from event_model.documents.stream_datum import StreamDatum
from event_model.documents.stream_resource import StreamResource
import tiled.catalog
import tiled.client
from tiled.client import record_history
from tiled.server.app import build_app
from tiled.client.utils import ClientError
from tiled.structures.core import Spec
from tiled.utils import safe_json_dump
from examples.render import render_templated_documents

from bluesky_tiled_plugins import TiledWriter
from bluesky_tiled_plugins.writing.validator import ValidationException


# Several fixtures in this module intentionally exercise the (deprecated but still
# supported) join_method="concat" layout. The dedicated test for the deprecation
# warning lives in test_consolidators.py; here we silence it so the strict
# filterwarnings=["error"] policy does not turn expected concat usage into errors.
pytestmark = pytest.mark.filterwarnings(
    "ignore:.*join_method='concat'.*:DeprecationWarning"
)


class Named(HasName):
    name: str = ""
    root: str = "/root"
    parent = None

    def __init__(self, name: str, root: str) -> None:
        self.name = name
        self.root = root
        self.counter = 0


class StreamDatumReadableCollectable(Named, Readable, Collectable, WritesStreamAssets):
    """Produces no events, but only StreamResources/StreamDatums and can be read or collected"""

    def _get_hdf5_stream(
        self, data_key: str, index: int
    ) -> tuple[StreamResource | None, StreamDatum]:
        file_path = os.path.join(self.root, "dataset.h5")
        uid = f"{data_key}-uid"
        data_desc = self.describe()[
            data_key
        ]  # Descriptor dictionary for the current data key
        data_shape = cast("tuple[int, ...]", tuple(data_desc["shape"]))
        hdf5_dataset = f"/{data_key}/VALUE"

        stream_resource = None
        if self.counter == 0:
            # Backward compatibility test, ignore typing errors
            stream_resource = StreamResource(  # type: ignore[typeddict-unknown-key]
                parameters={
                    "dataset": hdf5_dataset,
                    "chunk_shape": (100, *data_shape[1:]),
                    "join_method": "concat",
                },
                data_key=data_key,
                root=self.root,
                resource_path="/dataset.h5",
                uri="file://localhost/" + file_path,
                spec="AD_HDF5_SWMR_STREAM",
                mimetype="application/x-hdf5",
                uid=uid,
            )
            # Initialize an empty HDF5 dataset (3D: var 1 dim, fixed 2 and 3 dims)
            with h5py.File(file_path, "a") as f:
                dset = f.require_dataset(
                    hdf5_dataset,
                    data_shape,
                    maxshape=(None, *data_shape[1:]),
                    dtype=np.dtype("float64"),
                    chunks=(100, *data_shape[1:]),
                )

        indx_min, indx_max = self.counter, self.counter + index
        stream_datum = StreamDatum(
            stream_resource=uid,
            descriptor="",
            uid=f"{uid}/{self.counter}",
            indices={"start": indx_min, "stop": indx_max},
            seq_nums={
                "start": 0,
                "stop": 0,
            },  # seq_nums will be overwritten by RunBundler
        )

        # Write (append to) the hdf5 dataset
        with h5py.File(file_path, "a") as f:
            dset = f[hdf5_dataset]
            dset.resize([indx_max * data_shape[0], *data_shape[1:]])
            dset[indx_min * data_shape[0] : indx_max * data_shape[0], ...] = (
                np.random.randn((indx_max - indx_min) * data_shape[0], *data_shape[1:])
            )

        return stream_resource, stream_datum

    def _get_tiff_stream(
        self, data_key: str, index: int
    ) -> tuple[StreamResource | None, StreamDatum]:
        file_path = self.root
        for data_key in [f"{self.name}-sd3"]:
            uid = f"{data_key}-uid"
            data_desc = self.describe()[
                data_key
            ]  # Descriptor dictionary for the current data key
            data_shape = cast("tuple[int, ...]", tuple(data_desc["shape"]))
            stream_resource = None
            if self.counter == 0:
                # Backward compatibility test, ignore typing errors
                stream_resource = StreamResource(  # type: ignore[typeddict-unknown-key]
                    parameters={
                        "chunk_shape": (1, *data_shape),
                        "template": "{:05d}.tif",
                        "join_method": "stack",
                    },
                    data_key=data_key,
                    root=self.root,
                    uri="file://localhost/" + self.root + "/",
                    spec="AD_TIFF",
                    mimetype="multipart/related;type=image/tiff",
                    uid=uid,
                )

            indx_min, indx_max = self.counter, self.counter + index
            stream_datum = StreamDatum(
                stream_resource=uid,
                descriptor="",
                uid=f"{uid}/{self.counter}",
                indices={"start": indx_min, "stop": indx_max},
                seq_nums={
                    "start": 0,
                    "stop": 0,
                },  # seq_nums will be overwritten by RunBundler
            )

            # Write a tiff file
            data = np.random.randint(0, 255, data_shape, dtype="uint8")
            tf.imwrite(os.path.join(file_path, f"{self.counter:05}.tif"), data)

        return stream_resource, stream_datum

    def describe(self) -> dict[str, DataKey]:
        """Describe datasets which will be backed by StreamResources"""
        return {
            # Numerical data with 1 number per event in hdf5 format
            f"{self.name}-sd1": DataKey(
                source="file",
                dtype="number",
                dtype_numpy=np.dtype("float64").str,
                shape=[
                    1,
                ],
                external="STREAM:",
            ),
            # 2-D data with 5 frames per event in hdf5 format
            f"{self.name}-sd2": DataKey(
                source="file",
                dtype="array",
                dtype_numpy=np.dtype("float64").str,
                shape=[5, 10, 15],
                external="STREAM:",
            ),
            # 3-D data with 10 frames per event in tiff format
            f"{self.name}-sd3": DataKey(
                source="file",
                dtype="array",
                dtype_numpy=np.dtype("uint8").str,
                shape=[10, 5, 7, 4],
                external="STREAM:",
            ),
        }

    def describe_collect(self) -> dict[str, DataKey] | dict[str, dict[str, DataKey]]:
        return self.describe()

    def collect_asset_docs(self, index: int | None = None) -> Iterator[StreamAsset]:
        """Produce a StreamResource and StreamDatum for all data keys for 0:index"""
        index = index or 1
        data_keys_methods = {
            f"{self.name}-sd1": self._get_hdf5_stream,
            f"{self.name}-sd2": self._get_hdf5_stream,
            f"{self.name}-sd3": self._get_tiff_stream,
        }

        for data_key, method in data_keys_methods.items():
            stream_resource, stream_datum = method(data_key, index)
            if stream_resource is not None:
                yield "stream_resource", stream_resource
            yield "stream_datum", stream_datum

        self.counter += index

    def get_index(self) -> int:
        """Report how many frames were written"""
        return self.counter

    def read(self) -> dict[str, Reading]:
        """Produce an empty event"""
        return {}


class SynSignalWithRegistry(ophyd.sim.SynSignalWithRegistry):
    """A readable image detector that writes a sequence of files and generates relevant Bluesky documents.

    Subclassed from ophyd.sim to match the updated schema of Resource documents.
    """

    def __init__(self, *args, dtype_numpy="uint8", **kwargs):
        self.dtype_numpy = dtype_numpy
        super().__init__(*args, **kwargs)

    def stage(self):
        super().stage()
        parameters = {
            "chunk_shape": (1,),
            "template": "_{:d}." + self.save_ext,
            "join_method": "stack",
        }
        self._asset_docs_cache[-1][1]["resource_kwargs"].update(parameters)

    def describe(self):
        res = super().describe()
        for key in res:
            res[key]["external"] = "FILESTORE"
            res[key]["dtype_numpy"] = self.dtype_numpy
        return res


def test_stream_datum_readable_counts(RE, client, tmp_path):
    tw = TiledWriter(client)
    det = StreamDatumReadableCollectable(name="det", root=str(tmp_path))
    RE(bp.count([det], 3), tw)
    stream = client.values().last()["primary"]
    keys = sorted(set(stream.base.keys()).difference({"internal"}))

    assert stream[keys[0]].shape == (3,)
    assert stream[keys[1]].shape == (15, 10, 15)
    assert stream[keys[2]].shape == (3, 10, 5, 7, 4)
    assert stream[keys[0]].read() is not None
    assert stream[keys[1]].read() is not None
    assert stream[keys[2]].read() is not None


@pytest.mark.parametrize(
    ("frames_per_event", "frames_per_file", "descriptor_shape", "extra_params"),
    [
        (3, 1, [3, 5, 7], {"chunk_shape": [1, 5, 7]}),
        (6, 2, [6, 5, 7], {"chunk_shape": [2, 5, 7]}),
        (3, 1, [5, 7], {"chunk_shape": [1], "multiplier": 3}),
    ],
    ids=["single-frame-files", "multi-frame-files", "legacy-multiplier"],
)
def test_stacked_tiff_multiple_files_per_datum(
    client, tmp_path, frames_per_event, frames_per_file, descriptor_shape, extra_params
):
    data = np.arange(2 * frames_per_event * 5 * 7, dtype=np.uint16).reshape(
        2, frames_per_event, 5, 7
    )
    files = data.reshape(-1, frames_per_file, 5, 7)
    for index, frames in enumerate(files):
        image = frames[0] if frames_per_file == 1 else frames
        tf.imwrite(tmp_path / f"{index}.tif", image, photometric="minisblack")

    run_uid = uuid.uuid4().hex
    descriptor_uid = uuid.uuid4().hex
    resource_uid = uuid.uuid4().hex
    documents = [
        ("start", {"uid": run_uid, "time": 0.0}),
        (
            "descriptor",
            {
                "uid": descriptor_uid,
                "run_start": run_uid,
                "time": 0.0,
                "name": "primary",
                "data_keys": {
                    "image": {
                        "source": "file",
                        "dtype": "array",
                        "dtype_numpy": data.dtype.str,
                        "shape": descriptor_shape,
                        "external": "STREAM:",
                        "object_name": "detector",
                    }
                },
                "object_keys": {"detector": ["image"]},
                "configuration": {},
                "hints": {},
            },
        ),
        (
            "stream_resource",
            {
                "uid": resource_uid,
                "run_start": run_uid,
                "data_key": "image",
                "mimetype": "multipart/related;type=image/tiff",
                "uri": f"{tmp_path.as_uri()}/",
                "parameters": {
                    "template": "{:d}.tif",
                    **extra_params,
                },
            },
        ),
        (
            "stream_datum",
            {
                "uid": f"{resource_uid}/0",
                "stream_resource": resource_uid,
                "descriptor": descriptor_uid,
                "indices": {"start": 0, "stop": 1},
                "seq_nums": {"start": 1, "stop": 2},
            },
        ),
        (
            "stream_datum",
            {
                "uid": f"{resource_uid}/1",
                "stream_resource": resource_uid,
                "descriptor": descriptor_uid,
                "indices": {"start": 1, "stop": 2},
                "seq_nums": {"start": 2, "stop": 3},
            },
        ),
        (
            "stop",
            {
                "uid": uuid.uuid4().hex,
                "run_start": run_uid,
                "time": 1.0,
                "exit_status": "success",
                "reason": "",
                "num_events": {"primary": 2},
            },
        ),
    ]

    writer = TiledWriter(client)
    for name, document in documents:
        writer(name=name, doc=document)

    array = client[run_uid]["primary"]["image"]
    data_source = array.data_sources()[0]
    assert [
        os.path.basename(urlparse(asset.data_uri).path) for asset in data_source.assets
    ] == [f"{index}.tif" for index in range(len(files))]

    actual = array.read()
    assert actual.shape == (2, frames_per_event, 5, 7)
    np.testing.assert_array_equal(actual, data)

    actual = array.read(0)
    assert actual.shape == (frames_per_event, 5, 7)
    np.testing.assert_array_equal(actual, data[0])

    actual = array.read((0, 1))
    assert actual.shape == (5, 7)
    np.testing.assert_array_equal(actual, data[0, 1])


def test_stream_datum_readable_with_two_detectors(RE, client, tmp_path):
    det1 = StreamDatumReadableCollectable(name="det1", root=str(tmp_path))
    det2 = StreamDatumReadableCollectable(name="det2", root=str(tmp_path))
    tw = TiledWriter(client)
    RE(bp.count([det1, det2], 3), tw)
    stream = client.values().last()["primary"]
    keys = sorted(set(stream.base.keys()).difference({"internal"}))

    assert stream[keys[0]].shape == (3,)
    assert stream[keys[1]].shape == (15, 10, 15)
    assert stream[keys[2]].shape == (3, 10, 5, 7, 4)
    assert stream[keys[3]].shape == (3,)
    assert stream[keys[4]].shape == (15, 10, 15)
    assert stream[keys[5]].shape == (3, 10, 5, 7, 4)
    assert stream[keys[0]].read() is not None
    assert stream[keys[1]].read() is not None
    assert stream[keys[2]].read() is not None
    assert stream[keys[3]].read() is not None
    assert stream[keys[4]].read() is not None
    assert stream[keys[5]].read() is not None


def test_stream_datum_collectable(RE, client, tmp_path):
    det = StreamDatumReadableCollectable(name="det", root=str(tmp_path))
    tw = TiledWriter(client)
    RE(collect_plan(det, name="primary"), tw)
    stream = client.values().last()["primary"]
    keys = sorted(set(stream.base.keys()).difference({"internal"}))

    assert stream[keys[0]].read() is not None
    assert stream[keys[1]].read() is not None
    assert stream[keys[2]].read() is not None


def test_tiled_specs_from_start_doc(RE: RunEngine, client):
    """Custom specs passed via `tiled_specs` are attached to the run container."""
    tw = TiledWriter(client)
    RE(
        bp.count([ophyd.sim.det], 1),
        tw,
        tiled_specs=[{"name": "XAS_Calib", "version": "1.0"}, "TomographyFlyscan"],
    )
    run = client.values().last()
    specs = {spec.name: spec.version for spec in run.specs}

    assert specs["BlueskyRun"] == "3.0"
    assert specs["XAS_Calib"] == "1.0"
    assert "TomographyFlyscan" in specs
    # The marker key is consumed by the writer and not stored in start metadata.
    assert "tiled_specs" not in run.metadata["start"]


def test_tiled_specs_accepts_spec_objects(RE: RunEngine, client):
    """`tiled_specs` entries may also be `Spec` objects, mixed with dicts and strings."""
    tw = TiledWriter(client)
    RE(
        bp.count([ophyd.sim.det], 1),
        tw,
        tiled_specs=[
            Spec("TomoAlignmentScan", version="1"),
            {"name": "XAS_Calib", "version": "1.0"},
            "TomographyFlyscan",
        ],
    )
    run = client.values().last()
    specs = {spec.name: spec.version for spec in run.specs}

    assert specs["TomoAlignmentScan"] == "1"
    assert specs["XAS_Calib"] == "1.0"
    assert "TomographyFlyscan" in specs
    assert specs["BlueskyRun"] == "3.0"


def test_no_tiled_specs_leaves_default_spec(RE, client):
    """Without `tiled_specs`, only the default BlueskyRun spec is present."""
    tw = TiledWriter(client)
    RE(bp.count([ophyd.sim.det], 1), tw)
    run = client.values().last()

    assert [spec.name for spec in run.specs] == ["BlueskyRun"]


@pytest.mark.parametrize("frames_per_event", [1, 5, 10])
def test_handling_non_stream_resource(RE, client, tmp_path, frames_per_event):
    det = SynSignalWithRegistry(
        func=lambda: np.random.randint(
            0, 255, (frames_per_event, 10, 15), dtype="uint8"
        ),
        dtype_numpy=np.dtype("uint8").str,
        name="img",
        labels={"detectors"},
        save_func=tf.imwrite,
        save_path=str(tmp_path),
        save_spec="AD_TIFF",
        save_ext="tif",
    )
    tw = TiledWriter(client)
    RE(bp.count([det], 3), tw)
    extr = client.values().last()["primary"].base["img"]
    intr = client.values().last()["primary"].base["internal"]
    assert extr.shape == (3, frames_per_event, 10, 15)
    assert extr.read() is not None
    assert set(intr.columns) == {"seq_num", "time"}
    assert len(intr.read()) == 3
    assert (intr["seq_num"].read() == [1, 2, 3]).all()


def collect_plan(*objs, name="primary"):
    yield from bps.open_run()
    yield from bps.declare_stream(*objs, collect=True, name=name)
    yield from bps.collect(*objs, return_payload=False, name=name)
    yield from bps.close_run()


@pytest.mark.parametrize(
    "fname",
    [
        "internal_events",
        "external_assets",
        "external_assets_legacy",
        "external_assets_multipart_hdf5",
    ],
)
@pytest.mark.parametrize("batch_size", [0, 1, 1000, None])
@pytest.mark.filterwarnings(
    "ignore:Failed to convert ragged array to numpy:UserWarning:"
)
def test_with_correct_sample_runs(client, batch_size, external_assets_folder, fname):
    if batch_size is None:
        tw = TiledWriter(client)
    else:
        tw = TiledWriter(client, batch_size=batch_size)
    for item in render_templated_documents(fname + ".json", external_assets_folder):
        if item["name"] == "start":
            uid = item["doc"]["uid"]
        tw(**item)

    run = client[uid]

    for stream in run.values():
        assert stream.read() is not None


def test_dims_names(client, external_assets_folder):
    tw = TiledWriter(client)

    for item in render_templated_documents(
        "external_assets.json", external_assets_folder
    ):
        if item["name"] == "start":
            uid = item["doc"]["uid"]
        tw(**item)

    run = client[uid]

    assert run["primary"]["det-key1"].structure().dims is None
    assert run["primary"]["det-key2"].structure().dims == ("time", "dim_x", "dim_y")


def test_stack_consolidation_with_named_dimensions(client, tmp_path):
    expected = np.arange(3 * 4096, dtype="<i8").reshape(3, 1, 4096)
    with h5py.File(tmp_path / "dataset.h5", "w") as file:
        file.create_group("entry").create_group("data").create_dataset(
            "data_2", data=expected
        )

    tw = TiledWriter(client)
    for item in render_templated_documents(
        "external_assets_single_key.json", tmp_path.as_posix()
    ):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        elif name == "descriptor":
            doc["data_keys"]["det-key2"]["shape"] = [1, 4096]
            doc["data_keys"]["det-key2"]["dims"] = ["frame", "bin_count"]
        elif name == "stream_resource":
            doc["parameters"]["chunk_shape"] = [1, 1, 4096]
        tw(name, doc)

    stream = client[uid]["primary"]
    assert stream["det-key2"].shape == (3, 1, 4096)
    actual = stream.read()["det-key2"]
    assert actual.dims == ("time", "frame", "bin_count")
    np.testing.assert_array_equal(actual.values, expected)


@pytest.mark.parametrize(
    "batch_size, expected_patch_shapes, expected_patch_offsets",
    [(1, (1, 1, 1), (0, 1, 2)), (2, (2, 1), (0, 2)), (5, (3,), (0,))],
)
def test_data_source_patching(
    client,
    batch_size,
    expected_patch_shapes,
    expected_patch_offsets,
    external_assets_folder,
):
    tw = TiledWriter(client, batch_size=batch_size)

    with record_history() as history:
        for item in render_templated_documents(
            "external_assets.json", external_assets_folder
        ):
            tw(**item)

    def parse_data_source_uri(uri: str):
        """Given a full data_source URL, extract:
            - data_key (e.g. "det-key1")
            - decoded query parameters as tuples of ints

        Returns:
            (data_key, params_dict)
        """

        # data_key is the last component of the path
        data_key = urlparse(uri).path.rstrip("/").split("/")[-1]

        # parse query parameters and convert comma-separated values to tuples of ints
        params = {}
        for k, v in parse_qs(urlparse(uri).query).items():
            params[k] = tuple(map(int, v[0].split(",")))  # parse_qs gives lists

        return data_key, params

    put_uri_params = [
        parse_data_source_uri(str(req.url))
        for req in history.requests
        if req.method == "PUT" and "/data_source" in req.url.path
    ]

    # Check that each data key received the expected number of updates
    assert len(put_uri_params) == 3 * len(
        expected_patch_shapes
    )  # 3 data keys in the example
    for data_key in ("det-key1", "det-key2", "det-key3"):
        assert len([uri for dk, uri in put_uri_params if dk == data_key]) == len(
            expected_patch_shapes
        )

        # Check that the patch sizes and offsets (leftmost dimensions) match expectations
        actual_patch_sizes = tuple(
            params["patch_shape"][0] for dk, params in put_uri_params if dk == data_key
        )
        actual_patch_offsets = tuple(
            params["patch_offset"][0] for dk, params in put_uri_params if dk == data_key
        )
        assert actual_patch_sizes == expected_patch_shapes
        assert actual_patch_offsets == expected_patch_offsets


@pytest.mark.filterwarnings(
    "ignore:The .validate. argument of TiledWriter is deprecated:DeprecationWarning"
)
@pytest.mark.parametrize("error_type", ["shape", "chunks", "dtype", "dims"])
@pytest.mark.parametrize("validate", [True, False])
def test_validate_external_data(client, external_assets_folder, error_type, validate):
    tw = TiledWriter(client, validate=validate)

    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the document to introduce an error
        if (error_type == "shape") and (name == "descriptor"):
            doc["data_keys"]["det-key2"]["shape"] = [2, 3]  # should be [13, 17]
        elif (error_type == "chunks") and name in {"resource", "stream_resource"}:
            doc["parameters"]["chunk_shape"] = [1, 2, 3]  # should be [3, 13, 17]
        elif (error_type == "dtype") and (name == "descriptor"):
            doc["data_keys"]["det-key2"]["dtype_numpy"] = np.dtype(
                "int32"
            ).str  # should be "int64"
        elif (error_type == "dims") and (name == "descriptor"):
            doc["data_keys"]["det-key2"]["dims"] = ["dim_2", "dim_3", "extra"]

        # Check that the warning is issued when data changes during the validation
        if name == "stop" and validate:
            with pytest.warns(UserWarning):
                tw(name, doc)
        else:
            tw(name, doc)

    # Try reading the imported data
    run = client[uid]
    if not validate and not error_type == "chunks":
        # An inconsistent array cannot be read back. Depending on the Tiled
        # version, the mismatch either fails to reshape client-side
        # (`ValueError`) or is rejected by the server (`ClientError`).
        with pytest.raises((ValueError, ClientError)):
            run["primary"].read()
    else:
        assert run["primary"].read() is not None
        assert run["primary"]["det-key2"].read().shape == (3, 13, 17)
        assert run["primary"]["det-key2"].structure().dims == ("time", "dim_2", "dim_3")


@pytest.mark.parametrize(
    "ignore_errors",
    (
        None,
        [],
        ["FileNotFoundError", "No such file or directory"],
        [r"(?i)Could not determine size of asset", r"(?i)Unable to synchronously open"],
    ),
)
@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.filterwarnings(
    "ignore:The .validate. argument of TiledWriter is deprecated:DeprecationWarning"
)
def test_ignore_validation_errors(client, external_assets_folder, ignore_errors):
    tw = TiledWriter(client, validate=True, ignore_errors=ignore_errors)

    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Corrupt the URI to trigger a validation error
        if name == "stream_resource":
            doc["uri"] += "_"

        if name == "stop":
            if ignore_errors:
                tw(name, doc)  # Should not raise due to ignored error
            else:
                with pytest.raises(ValidationException):
                    tw(name, doc)
        else:
            tw(name, doc)

    # Check that the data has been written
    assert uid in client

    # The run should have a stop document
    assert client[uid].stop is not None

    # The data would not be readable due to the wrong URI
    with pytest.raises(Exception):
        client[uid]["primary"].read()


@pytest.mark.parametrize("ignore_errors", (None, ["FileNotFoundError"]))
@pytest.mark.parametrize("fname", ["internal_events", "external_assets"])
def test_validate_reading(client, external_assets_folder, fname, ignore_errors):
    # NOTE: This is mainly just a smoke test
    tw = TiledWriter(client, validate=False, ignore_errors=ignore_errors)

    documents = render_templated_documents(fname + ".json", external_assets_folder)
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        tw(name, doc)

    # Check that the data has been written
    assert uid in client
    run_client = client[uid]
    assert run_client.stop is not None

    # Trigger the reading validation via the GET API
    response = run_client.context.http_client.get(
        run_client.uri.replace("/metadata/", "/validate/", 1),
        params={"fix": True, "read": True},
    )
    assert response is not None

    # Trigger the reading validation via the POST API with ignore_errors parameter
    response = run_client.context.http_client.post(
        run_client.uri.replace("/metadata/", "/validate/", 1),
        params={"fix": True, "read": True},
        content=safe_json_dump({"ignore_errors": ignore_errors}),
    )
    assert response is not None


@pytest.mark.parametrize("squeeze", [True, False])
def test_slice_and_squeeze(client, external_assets_folder, squeeze):
    tw = TiledWriter(client)

    documents = render_templated_documents(
        "external_assets_single_key_two_files.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the documents to add slice and squeeze parameters
        if name == "descriptor":
            doc["data_keys"]["det-key2"]["shape"] = [1, 17] if squeeze else [1, 5, 17]
        elif name in {"resource", "stream_resource"}:
            doc["parameters"]["slice"] = ":,5,:" if squeeze else ":,:5,:"
            doc["parameters"]["squeeze"] = squeeze
            doc["parameters"]["chunk_shape"] = [1]

        tw(name, doc)

    # Try reading the imported data
    assert client[uid]["primary"].read() is not None


@pytest.mark.filterwarnings(
    "ignore:The .validate. argument of TiledWriter is deprecated:DeprecationWarning"
)
@pytest.mark.parametrize("multiplier_key", ["multiplier", "frame_per_point"])
@pytest.mark.parametrize("validate", [True, False])
def test_legacy_with_multiplier_parameter(
    client, multiplier_key, validate, external_assets_folder
):
    tw = TiledWriter(client, validate=validate)

    documents = render_templated_documents(
        "external_assets_legacy.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the documents to add the multiplier parameter
        if name == "descriptor":
            doc["data_keys"]["det-key2"]["shape"] = [13, 17]
        elif name in {"resource", "stream_resource"}:
            doc["resource_kwargs"].pop("frame_per_point", None)  # Remove if exists
            doc["resource_kwargs"][multiplier_key] = 1

        # Check that the warning is issued when data changes during the validation
        if name == "stop" and validate:
            with pytest.warns(UserWarning):
                tw(name, doc)
        else:
            tw(name, doc)

    # Try reading the imported data
    assert client[uid]["primary"].read() is not None

    # Check the metadata and structure of the array
    arr = client[uid]["primary/det-key2"]
    assert arr.metadata["frame_per_point"] == 1  # always called "frame_per_point"
    if validate:
        assert arr.shape == (3, 1, 13, 17)
        assert arr.chunks == ((3,), (1,), (13,), (17,))
        assert arr.data_sources()[0].properties["chunks"] == [[3], [13], [17]]
    else:
        assert arr.shape == (3, 13, 17)
        assert arr.chunks == ((3,), (13,), (17,))
        assert not arr.data_sources()[0].properties


def test_shared_resource_multi_stream(client, external_assets_folder):
    """Two descriptors share one Resource; each must land on its own Tiled node.

    Mirrors the real-world case of an area detector triggered per stream,
    writing successive frames as a TIFF stack shared by all streams. Both
    descriptors use the same `data_key`; each Datum picks a specific file
    in the stack via a spec-specific `point_number` kwarg. Stream shapes
    differ (one image vs. two) to exercise per-stream frame counts.

    `point_number` is not a concept the writer understands; the caller
    normalizes it to the standard `indices` field via a `patches["datum"]`
    hook. With the fix, the writer emits a distinct StreamResource per
    (resource, descriptor, data_key), so each stream gets its own node
    instead of colliding onto the first descriptor's node.
    """

    def patch_datum(doc):
        kwargs = doc.get("datum_kwargs", {})

        # Override indices with the point_number if present:
        # Necessary to correctly apply the filename template to tiff files
        # when a single Resource is referenced by multiple descriptors.
        point_number = kwargs.pop("point_number", None)
        if point_number is not None:
            kwargs["indices"] = {"start": point_number, "stop": point_number + 1}
        return doc

    tw = TiledWriter(client, patches={"datum": patch_datum})

    for item in render_templated_documents(
        "external_assets_shared_resource.json", external_assets_folder
    ):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        tw(name, doc)

    # Stream `s0` holds a single frame (point 0); stream `s1` holds two
    # frames (points 1 and 2) from the same TIFF stack.
    expected_frames = {"s0": [0], "s1": [1, 2]}
    for stream_name, points in expected_frames.items():
        arr = client[uid][f"{stream_name}/det_image"]
        assert arr.shape == (len(points), 1, 10, 15), (
            f"{stream_name}: expected shape ({len(points)}, 1, 10, 15), got {arr.shape}"
        )
        data = np.asarray(arr.read())
        for row, point_number in enumerate(points):
            expected = tf.imread(
                os.path.join(
                    external_assets_folder, "tiff_files", f"img_{point_number:05}.tif"
                )
            )
            np.testing.assert_array_equal(data[row], expected)


def test_streams_with_no_events(client, external_assets_folder):
    tw = TiledWriter(client)

    for item in render_templated_documents(
        "external_assets_single_key_two_files.json", external_assets_folder
    ):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Skip the resource and datum documents
        if name in {"resource", "stream_resource", "datum", "stream_datum", "event"}:
            continue

        tw(name, doc)

    # Try reading the data -- should return an empty dataset
    assert client[uid]["primary"].read() is not None
    assert client[uid]["primary"].read().data_vars == {}
    assert client[uid]["primary"].metadata is not None


@pytest.fixture(scope="module")
def concurrent_client(tmp_path_factory):
    """The client of a server whose catalog is a file.

    A catalog in memory has a single database connection, which concurrent requests
    would share: it cannot be written by several threads at a time.
    """
    tmp_path = tmp_path_factory.mktemp("tiled_file_catalog")
    catalog = tiled.catalog.from_uri(
        f"sqlite:///{tmp_path}/catalog.db",
        init_if_not_exists=True,
        writable_storage={
            "filesystem": str(tmp_path),
            "sql": f"duckdb:///{tmp_path}/test.db",
        },
        readable_storage=[str(tmp_path.parent)],
    )
    with tiled.client.Context.from_app(build_app(catalog)) as context:
        yield tiled.client.from_context(context)


def _write_sample_run(client, external_assets_folder, fname, **kwargs):
    "Write a sample run with TiledWriter; return the run and the requests made."
    tw = TiledWriter(client, **kwargs)
    with record_history() as history:
        for item in render_templated_documents(fname + ".json", external_assets_folder):
            if item["name"] == "start":
                uid = item["doc"]["uid"]
            tw(**item)
    return client[uid], history.requests


def _requests_to(requests, method, endpoint):
    return [
        req
        for req in requests
        if req.method == method and f"/api/v1/{endpoint}/" in req.url.path
    ]


def _registrations(requests):
    """The requests that register a node of external data, by the path of the node.

    A node that has no assets yet is not registered at the `register` endpoint.
    """
    registrations = {}
    for req in requests:
        if req.method != "POST":
            continue
        body = json.loads(req.content)
        if any(ds["management"] == "external" for ds in body["data_sources"]):
            path = req.url.path.split("/", 4)[4]  # after /api/v1/<endpoint>/
            registrations[f"{path}/{body['id']}"] = body
    return registrations


def _assert_same_data(run, expected, same_order=True):
    "Check that two runs have the same streams, data keys, metadata, structure and data."
    assert set(run) == set(expected)
    for stream_name, expected_stream in expected.items():
        stream = run[stream_name]
        if same_order:
            assert list(stream.base) == list(expected_stream.base)
        assert set(stream.base) == set(expected_stream.base)
        for key, expected_node in expected_stream.base.items():
            node = stream.base[key]
            assert node.metadata == expected_node.metadata
            assert node.structure() == expected_node.structure()
            for ds, expected_ds in zip(
                node.include_data_sources().data_sources(),
                expected_node.include_data_sources().data_sources(),
                strict=True,
            ):
                assert ds.mimetype == expected_ds.mimetype
                assert ds.management == expected_ds.management
                if ds.management != "external":
                    continue  # the storage of each internal table is its own
                assert ds.parameters == expected_ds.parameters
                assert ds.properties == expected_ds.properties
                assert [(a.data_uri, a.parameter, a.num) for a in ds.assets] == [
                    (a.data_uri, a.parameter, a.num) for a in expected_ds.assets
                ]
            np.testing.assert_array_equal(node.read(), expected_node.read())


SAMPLE_RUNS_WITH_EXTERNAL_DATA = [
    "external_assets",
    "external_assets_legacy",
    "external_assets_multipart_hdf5",
    "external_assets_shared_resource",
    "external_assets_single_key_two_files",
]


@pytest.mark.parametrize("fname", SAMPLE_RUNS_WITH_EXTERNAL_DATA)
def test_external_nodes_registered_with_metadata(client, external_assets_folder, fname):
    """The metadata of a node of external data is set when the node is registered"""
    run, requests = _write_sample_run(client, external_assets_folder, fname)

    # Only the metadata of the run is updated, with its Stop document.
    patched = [req.url.path for req in _requests_to(requests, "PATCH", "metadata")]
    assert patched == [urlparse(run.uri).path]
    registrations = _registrations(requests)
    assert registrations
    for path, body in registrations.items():
        assert body["metadata"] == client[path].metadata
    if fname == "external_assets_legacy":
        assert [body["metadata"] for body in registrations.values()] == [
            {"spec": "AD_HDF5_SWMR_STREAM", "frame_per_point": 1}
        ]


@pytest.mark.parametrize("fname", SAMPLE_RUNS_WITH_EXTERNAL_DATA)
@pytest.mark.parametrize("max_workers", [1, 4])
def test_not_streaming(
    client, concurrent_client, external_assets_folder, fname, max_workers
):
    """With streaming=False, a node of external data that is written at the end of the
    run is registered once, with its complete data, and not updated"""
    if max_workers > 1:
        client = concurrent_client
    expected, requests = _write_sample_run(
        client, external_assets_folder, fname, batch_size=1000
    )
    num_nodes = len(_registrations(requests))
    assert len(_requests_to(requests, "PUT", "data_source")) == num_nodes > 0

    run, requests = _write_sample_run(
        client,
        external_assets_folder,
        fname,
        batch_size=1000,
        streaming=False,
        max_workers=max_workers,
    )
    assert len(_registrations(requests)) == num_nodes
    assert not _requests_to(requests, "PUT", "data_source")
    _assert_same_data(run, expected, same_order=(max_workers == 1))


@pytest.mark.parametrize("streaming", [True, False])
def test_node_registered_during_the_run_is_updated_at_its_end(
    concurrent_client, external_assets_folder, streaming
):
    """A node that was registered when a batch was written during the run is updated
    at the end of the run, whether streaming or not"""
    client = concurrent_client
    expected, _ = _write_sample_run(
        client, external_assets_folder, "external_assets", batch_size=1
    )
    run, requests = _write_sample_run(
        client,
        external_assets_folder,
        "external_assets",
        batch_size=2,
        streaming=streaming,
        max_workers=3,
    )
    # 3 data keys of 3 rows each: registered when the first 2 rows are written
    assert len(_registrations(requests)) == 3
    assert len(_requests_to(requests, "PUT", "data_source")) == 6
    _assert_same_data(run, expected)


@pytest.mark.parametrize("max_workers", [1, 4])
def test_streams_closed_in_one_request(
    concurrent_client, external_assets_folder, max_workers, monkeypatch
):
    """The streams of a run are closed in one request or, on a server that is too old
    for that, one by one: those of its data nodes, of its streams, then its own"""
    from packaging.version import Version

    from bluesky_tiled_plugins.writing import tiled_writer

    client = concurrent_client
    server_version = Version(client.context.server_info.library_version)
    if server_version >= tiled_writer.RECURSIVE_STREAM_CLOSE_VERSION:
        run, requests = _write_sample_run(
            client, external_assets_folder, "external_assets", max_workers=max_workers
        )
        (close,) = _requests_to(requests, "DELETE", "stream/close")
        assert close.url.path == urlparse(run.uri).path.replace(
            "/metadata/", "/stream/close/", 1
        )
        assert close.url.params["recursive"] == "true"

    monkeypatch.setattr(tiled_writer, "RECURSIVE_STREAM_CLOSE_VERSION", Version("9999"))
    run, requests = _write_sample_run(
        client, external_assets_folder, "external_assets", max_workers=max_workers
    )
    closes = _requests_to(requests, "DELETE", "stream/close")
    assert not any("recursive" in req.url.params for req in closes)
    closed = [req.url.path.split(run.item["id"], 1)[1].strip("/") for req in closes]
    data_nodes = {
        f"{stream_name}/{key}"
        for stream_name, stream in run.items()
        for key in stream.base
    }
    num_nodes = len(data_nodes)
    assert len(closed) == num_nodes + len(run) + 1
    assert set(closed[:num_nodes]) == data_nodes
    assert set(closed[num_nodes:-1]) == set(run)
    assert closed[-1] == ""


def _closed_one_by_one(run, requests):
    "The paths, in the run, of the nodes whose streams were closed, each by a request"
    closes = _requests_to(requests, "DELETE", "stream/close")
    assert not any("recursive" in req.url.params for req in closes)
    return [req.url.path.split(run.item["id"], 1)[1].strip("/") for req in closes]


def _data_nodes(run):
    "The paths, in the run, of its data nodes and of those that hold external data"
    nodes = {
        f"{stream_name}/{key}": node.include_data_sources().data_sources()[0]
        for stream_name, stream in run.items()
        for key, node in stream.base.items()
    }
    external = {path for path, ds in nodes.items() if ds.management == "external"}
    return set(nodes), external


@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.filterwarnings(
    "ignore:The .validate. argument of TiledWriter is deprecated:DeprecationWarning"
)
@pytest.mark.parametrize("max_workers", [1, 4])
def test_stream_not_closed_for_node_without_one(
    concurrent_client, external_assets_folder, max_workers, monkeypatch
):
    """When the streams are closed one by one, none is closed for a node of external
    data that was registered with its complete data and not updated since"""
    from packaging.version import Version

    from bluesky_tiled_plugins.writing import tiled_writer

    monkeypatch.setattr(tiled_writer, "RECURSIVE_STREAM_CLOSE_VERSION", Version("9999"))
    client = concurrent_client
    kwargs = {"streaming": False, "max_workers": max_workers}

    # Registered at the end of the run
    run, requests = _write_sample_run(
        client, external_assets_folder, "external_assets", batch_size=1000, **kwargs
    )
    nodes, external = _data_nodes(run)
    assert external and nodes - external
    assert not _requests_to(requests, "PUT", "data_source")
    closed = _closed_one_by_one(run, requests)
    assert sorted(closed) == sorted([*(nodes - external), *run, ""])

    # Registered during the run and updated at its end
    run, requests = _write_sample_run(
        client, external_assets_folder, "external_assets", batch_size=2, **kwargs
    )
    assert _requests_to(requests, "PUT", "data_source")
    closed = _closed_one_by_one(run, requests)
    assert sorted(closed) == sorted([*nodes, *run, ""])

    # Validation, here by the client, updates a node on its own
    run, requests = _write_sample_run(
        client,
        external_assets_folder,
        "external_assets",
        batch_size=1000,
        validate=True,
        **kwargs,
    )
    closed = _closed_one_by_one(run, requests)
    assert sorted(closed) == sorted([*nodes, *run, ""])


def test_max_workers_checks_the_nodes(
    concurrent_client, external_assets_folder, monkeypatch
):
    """With max_workers > 1, a node of external data that is not in Tiled after it was
    written is an error, and the run is left without its Stop document"""
    from bluesky_tiled_plugins.writing import tiled_writer

    client = concurrent_client
    kwargs = {"batch_size": 1000, "streaming": False}

    # One request for each stream that has external data, and no error
    run, requests = _write_sample_run(
        client, external_assets_folder, "external_assets", max_workers=4, **kwargs
    )
    _, external = _data_nodes(run)
    streams = {path.split("/")[0] for path in external}
    gets = [req for req in requests if req.method == "GET"]
    assert sorted(req.url.path.split(run.item["id"], 1)[1] for req in gets) == sorted(
        f"/{stream}" for stream in streams
    )
    assert all("/api/v1/search/" in req.url.path for req in gets)

    # A server that loses a node it has confirmed
    register = tiled_writer._RunWriter._register_sres_node

    def register_and_lose(self, full_data_key):
        node = register(self, full_data_key)
        if node.item["id"] == "det-key2":
            self._sres_desc_nodes[full_data_key].delete_contents("det-key2")
        return node

    monkeypatch.setattr(
        tiled_writer._RunWriter, "_register_sres_node", register_and_lose
    )
    with pytest.raises(RuntimeError, match="does not have 1 .*: primary/det-key2. "):
        _write_sample_run(
            client, external_assets_folder, "external_assets", max_workers=4, **kwargs
        )
    run = client.values().last()
    assert "det-key2" not in run["primary"].base
    assert "stop" not in run.metadata

    # The check is not made with one worker
    run, requests = _write_sample_run(
        client, external_assets_folder, "external_assets", max_workers=1, **kwargs
    )
    assert not [req for req in requests if req.method == "GET"]
    assert "det-key2" not in run["primary"].base
    assert "stop" in run.metadata


def test_max_workers(concurrent_client, external_assets_folder, monkeypatch):
    "All the nodes are written, then the first error is raised"
    client = concurrent_client
    with pytest.raises(ValueError, match="max_workers"):
        TiledWriter(client, max_workers=0)

    tw = TiledWriter(client, batch_size=1000, streaming=False, max_workers=4)
    registered = []
    from tiled.client.container import Container

    original_new = Container.new

    def failing_new(self, *args, **kwargs):
        if kwargs.get("data_sources"):
            registered.append(kwargs["key"])
            if kwargs["key"] in ("det-key1", "det-key3"):
                raise RuntimeError(f"cannot register {kwargs['key']}")
        return original_new(self, *args, **kwargs)

    monkeypatch.setattr(Container, "new", failing_new)
    with pytest.raises(RuntimeError, match="cannot register det-key1"):
        for item in render_templated_documents(
            "external_assets.json", external_assets_folder
        ):
            tw(**item)
    assert sorted(registered) == ["det-key1", "det-key2", "det-key3"]


@pytest.mark.parametrize("include_data_sources", [True, False])
@pytest.mark.parametrize(
    "fname", ["internal_events", "external_assets", "external_assets_legacy"]
)
def test_zero_gets(client, external_assets_folder, fname, include_data_sources):
    client = client.new_variation(include_data_sources=include_data_sources)
    assert client._include_data_sources == include_data_sources
    tw = TiledWriter(client)
    assert bool(tw.client._include_data_sources)

    with record_history() as history:
        for item in render_templated_documents(fname + ".json", external_assets_folder):
            tw(**item)

    # Count the number of GET requests
    num_gets = sum(1 for req in history.requests if req.method == "GET")
    assert num_gets == 0


def test_bad_document_order(client, external_assets_folder):
    """Test that the TiledWriter can handle documents in a different order than expected

    Emit datum documents in the end, before the Stop document, but after corresponding Event documents.
    """
    tw = TiledWriter(client)

    document_cache = []
    for item in render_templated_documents(
        "external_assets_legacy.json", external_assets_folder
    ):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        if name == "datum":
            document_cache.append({"name": name, "doc": doc})
            continue

        if name == "stop":
            for cached_item in document_cache:
                tw(**cached_item)

        tw(**item)

    run = client[uid]

    for stream in run.values():
        assert stream.read() is not None
        assert "time" in stream.keys()
        assert "seq_num" in stream.keys()
        assert (
            len(stream.keys()) > 2
        )  # There's at least one data key in addition to time and seq_num


def test_json_backup(client, tmpdir, monkeypatch):
    def patched_event(name, doc):
        raise RuntimeError("This is a test error to check the backup functionality")

    monkeypatch.setattr(
        "bluesky_tiled_plugins.writing.tiled_writer._RunWriter.event", patched_event
    )

    tw = TiledWriter(client, backup_directory=str(tmpdir))

    for item in render_templated_documents("internal_events.json", ""):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        tw(**item)

    run = client[uid]

    assert (
        "primary" in run
    )  # The Descriptor was processed and the primary stream was created
    assert run["primary"].read() is not None  # The stream can be read
    assert len(run["primary"].read()) == 0  # No events were processed due to the error
    # Once the primary callback has failed, it is abandoned for the rest of the
    # run: the failed (partial) run must NOT receive a stop document, so it can
    # not masquerade as a complete run. The full run lives in the backup.
    assert "stop" not in run.metadata

    # Check that the backup file was created
    filepath = tmpdir / f"{uid[:8]}.jsonl"
    assert filepath.exists()
    with open(filepath) as f:
        lines = [json.loads(line) for line in f if line.strip()]
    assert len(lines) == 7
    assert lines[0]["name"] == "start"
    assert lines[1]["name"] == "descriptor"
    assert lines[2]["name"].startswith("event")
    assert lines[6]["name"] == "stop"


class _LoseAppendResponseOnce(httpx2.BaseTransport):
    """Forward the first PATCH /table/partition request to the wrapped transport
    -- so the server fully processes the append -- but raise ReadTimeout to the
    caller, simulating a lost response for an append that actually succeeded."""

    def __init__(self, wrapped):
        self._wrapped = wrapped
        self.tripped = False

    def handle_request(self, request):
        response = self._wrapped.handle_request(request)
        if (
            not self.tripped
            and request.method == "PATCH"
            and "/table/partition/" in str(request.url)
        ):
            self.tripped = True
            raise httpx2.ReadTimeout("Simulated lost response", request=request)
        return response


def test_event_append_retried_with_possible_duplication(
    RE, client, monkeypatch, caplog
):
    """A failed internal-table append (e.g. a lost response) must not kill the
    scan: TiledWriter warns, records a note in the run metadata, and forces a
    retry -- accepting possibly duplicated rows (at-least-once semantics for
    event data; the Tiled client itself deliberately does not retry appends
    whose request may have been processed)."""
    transport = _LoseAppendResponseOnce(client.context.http_client._transport)
    monkeypatch.setattr(client.context.http_client, "_transport", transport)

    tw = TiledWriter(client)
    with caplog.at_level(logging.WARNING):
        RE(bp.count([ophyd.sim.det], 3), tw)

    assert transport.tripped
    run = client.values().last()
    assert "stop" in run.metadata  # The run completed normally

    # The first (lost-response) append landed server-side and the forced retry
    # appended the same batch again: rows are duplicated, none are lost.
    internal_table = run["primary"].base["internal"].read()
    assert sorted(internal_table["seq_num"]) == [1, 1, 2, 2, 3, 3]

    # The possible duplication is discoverable: a warning was logged and a note
    # was recorded in the run metadata.
    assert any("forcing a retry" in record.getMessage() for record in caplog.records)
    assert any("may be duplicated" in note for note in run.metadata.get("notes", []))


@pytest.mark.parametrize(
    "max_array_size, expected_scheme",
    [
        (0, "file"),
        (4, "file"),
        (16, "duckdb"),
        (-1, "duckdb"),
    ],
)
@pytest.mark.filterwarnings(
    "ignore:Failed to convert ragged array to numpy:UserWarning"
)
def test_internal_arrays_written_as_zarr(client, max_array_size, expected_scheme):
    tw = TiledWriter(client, max_array_size=max_array_size)

    for item in render_templated_documents("internal_events.json", ""):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        tw(**item)

    run = client[uid]

    assert run["primary"]["long"].shape == (3, 8)
    assert run["primary"]["long"].read() is not None

    # There's a table and it is stored in the SQL database
    internal_table = run["primary"].base["internal"]
    assert internal_table.read() is not None
    assert (
        urlparse(internal_table.data_sources()[0].assets[0].data_uri).scheme == "duckdb"
    )

    # String arrays are always written as zarr, regardless of their size, because
    # they can not be stored in the SQL table in a readable form.
    str_arr = run["primary"]["str_arr"]
    str_arr_expected = np.array(
        [["foo", "bar", "baz"], ["qux", "quux", "corge"], ["grault", "garply", "waldo"]]
    )
    assert str_arr.shape == (3, 3)
    assert str_arr.read().dtype == np.dtype("<U6")
    assert str_arr.read().shape == (3, 3)
    assert np.array_equal(str_arr.read(), str_arr_expected)
    assert "str_arr" not in internal_table.columns
    assert urlparse(str_arr.data_sources()[0].assets[0].data_uri).scheme == "file"

    # The "empty" data_key carries a zero-length array in every event. When
    # classified as an internal (zarr) array (max_array_size == 0) it holds no
    # data and can not be chunked by zarr, so it falls back to the tabular
    # store instead of being written as a separate zarr node.
    if max_array_size == 0:
        assert "empty" not in run["primary"].base
        assert "empty" in internal_table.columns

    # An nD per-event array (2x3 strings) is stored as a 3D zarr array and read
    # back with its full shape.
    str_img = run["primary"]["str_img"]
    assert str_img.shape == (3, 2, 3)
    assert str_img.read()[0].tolist() == [["aa", "bb", "cc"], ["dd", "ee", "ff"]]
    assert urlparse(str_img.data_sources()[0].assets[0].data_uri).scheme == "file"

    # Internal dimension names: the event axis is always "time"; inner dims are
    # named per size with a "dim_int_" prefix and shared across keys so
    # equal-sized dimensions align in the xarray Dataset.
    str_arr_dims = run["primary"].base["str_arr"].dims
    str_img_dims = run["primary"].base["str_img"].dims
    assert str_arr_dims[0] == str_img_dims[0] == "time"
    assert all(d.startswith("dim_int_") for d in str_arr_dims[1:] + str_img_dims[1:])
    # str_arr (size 3) and str_img's trailing axis (size 3) share a name; the
    # two str_img axes (sizes 2 and 3) get distinct names.
    assert str_img_dims[2] == str_arr_dims[1]
    assert str_img_dims[1] != str_img_dims[2]

    # Ragged arrays: the variable-length (None) axis is named "dim_rgd_{axis}"
    # while a fixed-size axis reuses a shared "dim_int_" name.
    ragged_dims = run["primary"].base["ragged"].dims
    assert ragged_dims[0] == "time"
    assert ragged_dims[-1] == "dim_rgd_2"
    assert ragged_dims[1].startswith("dim_int_")

    # Tabular columns share the same "time" event axis as the zarr arrays, so
    # the assembled dataset has no stray "dim0".
    dataset = run["primary"].read()
    assert "time" in dataset.sizes
    assert "dim0" not in dataset.sizes

    if expected_scheme == "file":
        assert (
            "long" in run["primary"].base
        )  # There's a separate node for the array data
        assert (
            "long" not in internal_table.columns
        )  # The internal table does not have a column for it
        assert (
            urlparse(run["primary"]["long"].data_sources()[0].assets[0].data_uri).scheme
            == "file"
        )
        # The size-8 "long" axis gets a different name than the size-3 str_arr
        # axis.
        long_dims = run["primary"].base["long"].dims
        assert long_dims[0] == "time"
        assert long_dims[1].startswith("dim_int_")
        assert long_dims[1] != str_arr_dims[1]
    else:
        assert "long" not in run["primary"].base
        assert "long" in internal_table.columns
        assert run["primary"]["long"].data_sources() is None


def test_large_internal_table_split_into_multiple_nodes(client, monkeypatch):
    """A stream whose internal table has more columns than `MAX_TABLE_COLUMNS`
    is stored as several `internal_{i}` nodes, each holding a disjoint subset
    of the columns; all columns remain readable through the stream.
    """
    from bluesky_tiled_plugins.writing import tiled_writer as tw_mod

    monkeypatch.setattr(tw_mod, "MAX_TABLE_COLUMNS", 4)

    ncols = 10
    keys = [f"col_{i:03d}" for i in range(ncols)]
    uid = uuid.uuid4().hex
    desc_uid = uuid.uuid4().hex
    docs = [
        ("start", {"uid": uid, "time": 0.0}),
        (
            "descriptor",
            {
                "uid": desc_uid,
                "run_start": uid,
                "time": 0.0,
                "name": "primary",
                "data_keys": {
                    k: {
                        "source": "sim",
                        "dtype": "number",
                        "shape": [],
                        "object_name": "det",
                    }
                    for k in keys
                },
                "object_keys": {"det": keys},
            },
        ),
        (
            "event",
            {
                "uid": uuid.uuid4().hex,
                "descriptor": desc_uid,
                "time": 0.0,
                "seq_num": 1,
                "data": {k: float(i) for i, k in enumerate(keys)},
                "timestamps": {k: 0.0 for k in keys},
                "filled": {},
            },
        ),
        (
            "stop",
            {
                "uid": uuid.uuid4().hex,
                "run_start": uid,
                "time": 1.0,
                "exit_status": "success",
                "num_events": {"primary": 1},
            },
        ),
    ]

    tw = TiledWriter(client)
    for name, doc in docs:
        tw(name=name, doc=doc)

    run = client[uid]
    base = run["primary"].base

    # The internal table (data columns plus their `ts_` timestamps and
    # `seq_num`/`time`) exceeds MAX_TABLE_COLUMNS and is split into a
    # contiguously numbered set of `internal_{i}` nodes.
    internal_nodes = sorted(k for k in base.keys() if k.startswith("internal"))
    assert len(internal_nodes) > 1
    assert internal_nodes == [f"internal_{i}" for i in range(len(internal_nodes))]

    # Each part holds at most MAX_TABLE_COLUMNS columns, and every data key is
    # stored in exactly one part.
    for node_key in internal_nodes:
        assert len(base[node_key].columns) <= 4
    stored = [
        c for node_key in internal_nodes for c in base[node_key].columns if c in keys
    ]
    assert sorted(stored) == keys

    # All columns are still readable through the assembled stream.
    dataset = run["primary"].read()
    for i, k in enumerate(keys):
        assert float(dataset[k].values[0]) == float(i)


@pytest.mark.parametrize("corrupt_uri", [False, True])
@pytest.mark.filterwarnings("ignore::UserWarning")
@pytest.mark.filterwarnings(
    "ignore:The .validate. argument of TiledWriter is deprecated:DeprecationWarning"
)
def test_bytes_roundtrip(client, external_assets_folder, corrupt_uri):
    """End-to-end registration of `bytes` data sources via `TiledWriter`.

    Covers both a single-file stream resource and a multi-file (templated)
    stream resource in one run. When `corrupt_uri` is set, the URIs are
    munged so the files do not exist -- validation must raise
    `ValidationException` (surfaced from `AssetValidationException`) rather
    than silently accepting the missing assets.
    """
    tw = TiledWriter(client, validate=True)
    uid = None
    documents = list(
        render_templated_documents("external_assets_bytes.json", external_assets_folder)
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        if corrupt_uri and name == "stream_resource":
            doc["uri"] += "_missing"
        if corrupt_uri and name == "stop":
            with pytest.raises(ValidationException):
                tw(name, doc)
        else:
            tw(name, doc)

    if corrupt_uri:
        # The run was created but validation on stop raised;
        # nothing further to assert about the (unwritten) sizes.
        assert uid in client
        return

    run = client[uid]

    single = run["primary"]["det-blob-single"].data_sources()[0]
    multi = run["primary"]["det-blob-multi"].data_sources()[0]

    assert single.structure_family == "bytes"
    assert single.mimetype == "application/octet-stream"
    assert len(single.assets) == 1
    assert single.assets[0].data_uri.endswith("/blob.bin")

    assert multi.structure_family == "bytes"
    assert len(multi.assets) == 3
    for i, asset in enumerate(multi.assets):
        assert asset.data_uri.endswith(f"blob_{i:05d}.bin")

    # With the remote validator router (app1) sizes are populated;
    # with the local fallback (app0) they remain unset.
    assert single.assets[0].size in (None, 15)
    assert all(a.size in (None, 10) for a in multi.assets)
