import asyncio
import queue
from pathlib import Path

import httpx2
import numpy as np
import pytest
import tiled.catalog
from examples.render import render_templated_documents
from tiled.adapters.hdf5 import HDF5ArrayAdapter
from tiled.client import Context, from_context
from tiled.client.array import ArrayClient
from tiled.client.dataframe import DataFrameClient
from tiled.structures.array import ArrayStructure, BuiltinDtype
from tiled.server.app import build_app
from tiled.structures.data_source import Asset, DataSource, Management
from tiled.utils import ensure_uri

from bluesky_tiled_plugins import TiledWriter
from bluesky_tiled_plugins.writing.validator import (
    ValidationException,
    ValidationIncomplete,
    validate_data_source,
    validate_reading,
    validate_structure,
    validate,
    ReadingValidationException,
    StructureValidationException,
)
from bluesky_tiled_plugins.routers import validator as validator_router_module


def test_validate_structure_shape(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with an introduced shape error
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the document to introduce an error
        if name == "descriptor":
            doc["data_keys"]["det-key2"]["shape"] = [1, 2, 3]  # should be [1, 13, 17]

        tw(name, doc)  # Write the document

    # Get the client for the written data
    array_client = client[uid]["primary/det-key2"]
    assert isinstance(array_client, ArrayClient)

    # Try validating the structure
    with pytest.raises(StructureValidationException, match="Shape mismatch"):
        validate_structure(array_client, fix_errors=False)

    # Now validate and fix the error
    notes = validate_structure(array_client, fix_errors=True)
    assert array_client.shape == (3, 13, 17)
    assert array_client.read().shape == (3, 13, 17)
    assert any("Fixed shape mismatch" in note for note in notes)


def test_validate_structure_chunks(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with an introduced chunk shape error
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the document to introduce an error
        if name in {"resource", "stream_resource"}:
            doc["parameters"]["chunk_shape"] = [1, 2, 3]  # should be [3, 13, 17]

        tw(name, doc)  # Write the document

    # Get the client for the written data
    array_client = client[uid]["primary/det-key2"]
    assert isinstance(array_client, ArrayClient)

    # Try validating the structure
    with pytest.raises(StructureValidationException, match="Chunk shape mismatch"):
        validate_structure(array_client, fix_errors=False)

    # Now validate and fix the error
    notes = validate_structure(array_client, fix_errors=True)
    assert array_client.chunks == ((3,), (13,), (17,))
    assert array_client.read() is not None
    assert any("Fixed chunk shape mismatch" in note for note in notes)


def test_validate_structure_dtype(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with an introduced dtype error
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the document to introduce an error
        if name == "descriptor":
            doc["data_keys"]["det-key2"]["dtype_numpy"] = np.dtype(
                "int32"
            ).str  # should be "int64"

        tw(name, doc)  # Write the document

    # Get the client for the written data
    array_client = client[uid]["primary/det-key2"]
    assert isinstance(array_client, ArrayClient)

    # Try validating the structure
    with pytest.raises(StructureValidationException, match="Data type mismatch"):
        validate_structure(array_client, fix_errors=False)

    # Now validate and fix the error
    notes = validate_structure(array_client, fix_errors=True)
    assert array_client.dtype == np.dtype("int64")
    assert array_client.read() is not None
    assert any("Fixed dtype mismatch" in note for note in notes)


def test_validate_reading_array_success(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with TiledWriter
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        tw(name, doc)  # Write the document

    # Get the client for the written data
    array_client = client[uid]["primary/det-key2"]
    assert isinstance(array_client, ArrayClient)
    assert validate_reading(array_client) is None


def test_validate_reading_array_failure(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with TiledWriter, point to non-existent file
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Point to a non-existent file to simulate read error
        if name == "stream_resource":
            doc["uri"] += "_non_existent"

        tw(name, doc)  # Write the document

    # Get the client for the written data
    array_client = client[uid]["primary/det-key2"]
    assert isinstance(array_client, ArrayClient)

    # Validate reading should raise an exception
    with pytest.raises(ReadingValidationException):
        validate_reading(array_client)


def test_validate_reading_table_success(client):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with TiledWriter
    documents = render_templated_documents("internal_events.json", "")
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        tw(name, doc)  # Write the document

    # Get the client for the written data
    table_client = client[uid]["primary"].base["internal"]
    assert isinstance(table_client, DataFrameClient)
    assert validate_reading(table_client) is None


@pytest.mark.filterwarnings(
    "ignore",
    category=UserWarning,
    match="Tiled server does not support remote validation",
)
def test_validate_bluesky_run_success(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with TiledWriter
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        tw(name, doc)  # Write the document

    # Run the full validation
    assert validate(client[uid]) is True

    # There should be no validation notes since everything is correct
    assert client[uid].metadata.get("notes") is None

    # Try validation using the method on the client
    assert client[uid].validate() is True
    assert client[uid].metadata.get("notes") is None


@pytest.mark.filterwarnings(
    "ignore",
    category=UserWarning,
    match="Tiled server does not support remote validation",
)
@pytest.mark.parametrize("use_client_method", [False, True])
def test_validate_bluesky_run_failure(
    client, external_assets_folder, use_client_method
):
    tw = TiledWriter(client, validate=False)  # Do not validate on write (default)

    # Write documents with an introduced shape error
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]

        # Modify the document to introduce an error
        if name == "descriptor":
            doc["data_keys"]["det-key2"]["shape"] = [1, 2, 3]  # should be [1, 13, 17]

        tw(name, doc)  # Write the document

    # Run the full validation, which should fail/raise (remote validator raises a generic ValidationException,
    # while the local validator raises a more specific StructureValidationException)
    if use_client_method:
        with pytest.raises(
            (StructureValidationException, ValidationException), match="Shape mismatch"
        ):
            client[uid].validate(fix_errors=False, raise_on_error=True)
        assert client[uid].validate(fix_errors=False, raise_on_error=False) is False
    else:
        with pytest.raises(StructureValidationException, match="Shape mismatch"):
            validate(client[uid], fix_errors=False, raise_on_error=True)
        assert validate(client[uid], fix_errors=False, raise_on_error=False) is False

    # Now run validation with fixing enabled
    if use_client_method:
        assert client[uid].validate(fix_errors=True) is True
    else:
        assert validate(client[uid], fix_errors=True) is True

    # There should be validation notes about the fixes applied
    notes = client[uid].metadata.get("notes", [])
    assert any("Fixed shape mismatch" in note for note in notes)

    # Repeated validation is idempotent: existing notes are not duplicated,
    # and no new notes are appended when there is nothing left to fix.
    notes_before = list(client[uid].metadata.get("notes", []))
    if use_client_method:
        assert client[uid].validate(fix_errors=True) is True
    else:
        assert validate(client[uid], fix_errors=True) is True
    notes_after = list(client[uid].metadata.get("notes", []))
    assert notes_after == notes_before


@pytest.mark.filterwarnings(
    "ignore",
    category=UserWarning,
    match="Tiled server does not support remote validation",
)
def test_validate_notes_dedupe_on_repeat_with_ignored_errors(
    client, external_assets_folder
):
    """When a persistent (ignored) error would produce the same note on every
    validate() call, notes are deduped so repeat validation is idempotent."""
    tw = TiledWriter(client, validate=False)
    documents = render_templated_documents(
        "external_assets_single_key.json", external_assets_folder
    )
    for item in documents:
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        # Introduce a persistent structure error that cannot be fixed
        if name == "descriptor":
            doc["data_keys"]["det-key2"]["shape"] = [1, 2, 3]
        tw(name, doc)

    ignore = ["Shape mismatch"]
    # First run: appends a "failed with error: ... Shape mismatch ..." note.
    assert (
        validate(client[uid], fix_errors=False, ignore_errors=ignore, try_reading=False)
        is True
    )
    notes_after_first = list(client[uid].metadata.get("notes", []))
    assert any("Shape mismatch" in n for n in notes_after_first)

    # Second and third runs must not duplicate the same note.
    for _ in range(2):
        assert (
            validate(
                client[uid], fix_errors=False, ignore_errors=ignore, try_reading=False
            )
            is True
        )
    notes_after_repeats = list(client[uid].metadata.get("notes", []))
    assert notes_after_repeats == notes_after_first


@pytest.fixture
def remote_validation(client):
    """Skip the test if the server has no remote validation endpoint."""
    response = client.context.http_client.get("/custom/validate/")
    if response.status_code == httpx2.codes.NOT_FOUND:
        pytest.skip("Requires the remote validation router.")


@pytest.fixture
def invalid_run_uid(client, external_assets_folder):
    """A run with a wrong shape declared for the data key `primary/det-key2`."""
    return _write_invalid_run(client, external_assets_folder)


def _write_invalid_run(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)
    for item in render_templated_documents(
        "external_assets.json", external_assets_folder
    ):
        name, doc = item["name"], item["doc"]
        if name == "start":
            uid = doc["uid"]
        if name == "descriptor" and "det-key2" in doc["data_keys"]:
            doc["data_keys"]["det-key2"]["shape"] = [1, 2, 3]  # should be [1, 13, 17]
        tw(name, doc)
    return uid


def test_validate_remote_stream_and_data_key(
    client, invalid_run_uid, remote_validation, monkeypatch
):
    """The server validates a run, a stream or a data key, off its event loop."""
    uid = invalid_run_uid

    # Files must be opened in a worker thread, to keep the server responsive
    validate_data_source = validator_router_module.validate_data_source

    def off_event_loop(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return validate_data_source(*args, **kwargs)
        raise AssertionError("validate_data_source is called in the event loop")

    monkeypatch.setattr(validator_router_module, "validate_data_source", off_event_loop)

    def post(path, **params):
        response = client.context.http_client.post(
            f"/custom/validate/{path}", params=params, json={"ignore_errors": None}
        )
        return response.status_code, response.json()

    # A data key and a stream without errors
    for path in (f"{uid}/primary/det-key1", f"{uid}/secondary"):
        assert post(path, read=True) == (200, {"valid": True, "notes": []})

    # The data key with an error, by itself and as a part of its stream and run
    for path in (f"{uid}/primary/det-key2", f"{uid}/primary", uid):
        status_code, content = post(path)
        assert (status_code, content["valid"]) == (200, False)
        assert "'primary/det-key2' failed: Shape mismatch" in content["notes"][0]

    # Fix the error and read the data back in the same request
    status_code, content = post(f"{uid}/primary/det-key2", fix=True, read=True)
    assert (status_code, content["valid"]) == (200, True)
    assert content["notes"][0] == (
        "Structure validation of 'primary/det-key2': "
        "Fixed shape mismatch: (3, 1, 2, 3) -> (3, 13, 17)"
    )
    assert post(uid, read=True) == (200, {"valid": True, "notes": []})

    # Neither a container that is not a run or a stream, nor an array outside of
    # a stream can be validated
    assert post(client.create_container().item["id"])[0] == 400
    assert post(client.write_array([1, 2, 3]).item["id"], fix=True)[0] == 400


@pytest.fixture
def streaming_client(tmp_path):
    """A client connected to a server with remote validation and a streaming cache."""
    catalog = tiled.catalog.in_memory(
        writable_storage={
            "filesystem": str(tmp_path),
            "sql": f"duckdb:///{tmp_path}/test.db",
        },
        readable_storage=[str(tmp_path.parent)],
        cache_config={"uri": "memory://", "data_ttl": 60, "seq_ttl": 60},
    )
    app = build_app(catalog, include_routers=[validator_router_module.router])
    with Context.from_app(app) as context:
        yield from_context(context)


@pytest.mark.filterwarnings("ignore:Structure validation:UserWarning")
def test_validate_remote_closes_the_stream_it_updates(
    streaming_client, external_assets_folder
):
    """When validation fixes a data source, the server sends the update to the
    node's subscribers and then closes the node's live stream."""
    client = streaming_client
    uid = _write_invalid_run(client, external_assets_folder)
    updates, closed = queue.Queue(), queue.Queue()

    def on_update(update):
        updates.put(update)

    def on_closed(subscription):
        closed.put(subscription)

    # The writer already closed every node of the run; subscribe to what follows.
    subscription = client[uid]["primary"].base["det-key2"].subscribe()
    subscription.new_data.add_callback(on_update)
    subscription.stream_closed.add_callback(on_closed)
    subscription.start_in_thread()
    try:
        assert client[uid].validate()
        assert updates.get(timeout=5).shape == (3, 13, 17)
        assert closed.get(timeout=5) is subscription
    finally:
        subscription.disconnect()


@pytest.mark.filterwarnings("ignore:Structure validation:UserWarning")
@pytest.mark.parametrize(
    "stream, kwargs, expected",
    [
        (None, {}, [""]),  # The complete run in one request
        ("primary", {}, ["/primary"]),  # One stream in one request
        (
            "primary",  # One request for each of the given data keys of a stream
            {"keys": ["det-key1", "det-key2"]},
            ["/primary/det-key1", "/primary/det-key2"],
        ),
        ("primary", {"keys": "det-key2"}, ["/primary/det-key2"]),  # A single data key
    ],
)
def test_validate_run_stream_or_data_keys(
    client, invalid_run_uid, remote_validation, monkeypatch, stream, kwargs, expected
):
    """The clients of a run and of a stream request validation by the server."""
    uid = invalid_run_uid
    paths, post = [], client.context.http_client.post

    def recording_post(url, *args, **kwargs):
        if (path := httpx2.URL(url).path).startswith("/custom/validate/"):
            paths.append(path)
        return post(url, *args, **kwargs)

    monkeypatch.setattr(client.context.http_client, "post", recording_post)
    node = client[uid][stream] if stream else client[uid]

    # The error is reported, and no notes are written
    assert node.validate(fix_errors=False, **kwargs) is False
    with pytest.raises(ValidationException, match="Shape mismatch"):
        node.validate(fix_errors=False, raise_on_error=True, **kwargs)
    assert "notes" not in client[uid].metadata

    # The error is fixed, and the notes are written to the metadata of the run
    paths.clear()
    assert node.validate(**kwargs) is True
    assert paths == [f"/custom/validate/{uid}{path}" for path in expected]
    assert any("Fixed shape mismatch" in note for note in client[uid].metadata["notes"])


@pytest.mark.filterwarnings("ignore:Fixed:UserWarning")
def test_validate_handles_server_responses(client, invalid_run_uid, monkeypatch):
    """The clients report what the server responds, without validating themselves."""
    uid, prefix = invalid_run_uid, f"/custom/validate/{invalid_run_uid}"
    responses, post = {}, client.context.http_client.post

    def fake_post(url, *args, **kwargs):
        if not (path := httpx2.URL(url).path).startswith(prefix):
            return post(url, *args, **kwargs)
        status_code, content = responses[path.removeprefix(prefix)]
        if isinstance(content, Exception):
            raise content
        request = httpx2.Request("POST", url)
        return httpx2.Response(status_code, json=content, request=request)

    monkeypatch.setattr(client.context.http_client, "post", fake_post)
    run, stream = client[uid], client[uid]["primary"]

    # An older server can not validate a stream; the client does not do it instead
    responses["/primary"] = (400, None)
    with pytest.warns(UserWarning, match="status code 400"):
        assert stream.validate() is False
    with pytest.raises(ValidationException, match="status code 400"):
        stream.validate(raise_on_error=True)
    with pytest.raises(ValueError, match="No data keys"):
        stream.validate(keys=[])

    # The notes on the data keys validated before a failure are not lost,
    # and are not duplicated by repeated validation
    responses["/primary/det-key2"] = (200, {"valid": True, "notes": ["Fixed key2"]})
    responses["/primary/det-key1"] = (500, None)
    for _ in range(2):
        with pytest.warns(UserWarning, match="status code 500"):
            assert stream.validate(keys=["det-key2", "det-key1"]) is False
        assert client[uid].metadata["notes"] == ["Fixed key2"]
    with pytest.raises(ValidationException, match="status code 500"):
        stream.validate(keys=["det-key2", "det-key1"], raise_on_error=True)

    # The same for the complete run
    responses[""] = (500, None)
    with pytest.warns(UserWarning, match="status code 500"):
        assert run.validate() is False
    responses[""] = (200, {"valid": True, "notes": ["Fixed key2", "Fixed run"]})
    for _ in range(2):
        assert run.validate() is True
        assert client[uid].metadata["notes"] == ["Fixed key2", "Fixed run"]

    # If the server does not respond, the outcome is unknown, which is neither valid
    # nor invalid; the notes on the data keys validated before are still not lost
    responses["/primary/det-key1"] = (None, httpx2.RemoteProtocolError("Disconnected"))
    responses["/primary/det-key2"] = (200, {"valid": True, "notes": ["Fixed again"]})
    for raise_on_error in (False, True):
        with pytest.raises(ValidationIncomplete, match="Disconnected") as info:
            stream.validate(
                keys=["det-key2", "det-key1"], raise_on_error=raise_on_error
            )
        assert info.value.uid == uid
    assert client[uid].metadata["notes"] == ["Fixed key2", "Fixed run", "Fixed again"]


class RecordingHDF5ArrayAdapter(HDF5ArrayAdapter):
    uris = []

    @classmethod
    def from_uris(cls, *data_uris, **kwargs):
        cls.uris.append(data_uris)
        return super().from_uris(*data_uris, **kwargs)


@pytest.mark.parametrize(
    "parameter, nums, expected",
    [
        ("data_uris", (0, 1, 2), []),
        # Assets that are not told apart are all given to the adapter
        ("master", (0, 1, 2), []),
        ("data_uris", (0, 1), ["Fixed shape mismatch: (3, 13, 17) -> (2, 13, 17)"]),
        # A gap in the numbers shows that a file was referenced twice, and is kept once
        ("data_uris", (0, 2), "not numbered consecutively"),
    ],
)
def test_validate_data_source_assets(external_assets_folder, parameter, nums, expected):
    """The adapter is given the assets that hold the data; a shape is not fixed to
    match them, if there is a gap in their numbers."""
    folder = Path(external_assets_folder)
    uris = [
        ensure_uri(folder / f"multipart_hdf5/dataset_part_{i:06d}.h5") for i in nums
    ]
    data_source = DataSource(
        structure_family="array",
        mimetype="application/x-hdf5",
        management=Management.external,
        structure=ArrayStructure(
            data_type=BuiltinDtype.from_numpy_dtype(np.dtype("float64")),
            shape=(3, 13, 17),
            chunks=((1, 1, 1), (13,), (17,)),
        ),
        parameters={"dataset": "entry/data/data"},
        assets=[
            Asset(data_uri=uri, is_directory=False, parameter=parameter, num=num)
            for uri, num in zip(uris, nums)
        ],
    )
    if parameter == "data_uris":
        # A file without the data, which the adapter could not open
        other_uri = ensure_uri(folder / "dataset.h5")
        data_source.assets.insert(
            0, Asset(data_uri=other_uri, is_directory=False, parameter="master")
        )
    RecordingHDF5ArrayAdapter.uris.clear()

    def validate_it():
        return validate_data_source(
            data_source,
            fix_errors=True,
            adapters_by_mimetype={"application/x-hdf5": RecordingHDF5ArrayAdapter},
        )

    if isinstance(expected, str):
        with pytest.raises(StructureValidationException, match=expected):
            validate_it()
        return

    valid_data_source, notes = validate_it()
    assert notes[:1] == expected
    assert RecordingHDF5ArrayAdapter.uris == [tuple(uris)]
    # The size of every asset is found, and the chunks of the data in the files are
    # recorded, for the server to read a part of it without opening them all
    assert all(asset.size for asset in valid_data_source.assets)
    assert valid_data_source.properties == {"chunks": [[1] * len(nums), [13], [17]]}
