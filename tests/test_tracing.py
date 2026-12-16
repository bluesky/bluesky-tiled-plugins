"""In-process tests of the OpenTelemetry tracing of the plugins.

Spans are captured with an in-memory exporter; no collector is needed. The server
side is tested against a Tiled app with tracing enabled the way Tiled enables it,
by `OTEL_EXPORTER_OTLP_ENDPOINT`, so that the spans of the plugins are checked in
the trace of a request. The global tracer provider can only be set once per process,
so one provider is installed for the module and the exporter is cleared between tests.
"""

import copy

import pytest
import tiled.client
from tiled.client.container import Container
from examples.render import render_templated_documents
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tiled.media_type_registration import default_serialization_registry
from tiled.server.app import build_app

from bluesky_tiled_plugins import TiledWriter
from bluesky_tiled_plugins.exporters import json_seq_exporter
from bluesky_tiled_plugins.routers.validator import router as validator_router
from bluesky_tiled_plugins.tracing import span_in_trace, tracer

pytest.importorskip("opentelemetry.sdk")

# A syntactically valid endpoint that is never contacted: Tiled reuses the provider
# installed below instead of creating an OTLP exporter.
ENDPOINT = "http://otel-collector.invalid:4318"

# Global instrumentation installed by Tiled when tracing is enabled, to be undone so
# it does not leak into other test modules.
_GLOBAL_INSTRUMENTORS = [
    ("opentelemetry.instrumentation.asyncpg", "AsyncPGInstrumentor"),
    ("opentelemetry.instrumentation.redis", "RedisInstrumentor"),
    ("opentelemetry.instrumentation.httpx", "HTTPX2ClientInstrumentor"),
]


@pytest.fixture(scope="module")
def span_exporter():
    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    yield exporter
    for module, cls in _GLOBAL_INSTRUMENTORS:
        try:
            getattr(__import__(module, fromlist=[cls]), cls)().uninstrument()
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _clear_spans(span_exporter):
    span_exporter.clear()
    yield
    span_exporter.clear()


@pytest.fixture(scope="module")
def traced_client(catalog, span_exporter):
    """A client of a Tiled server with tracing enabled and the validation router."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", ENDPOINT)
        serialization_registry = copy.deepcopy(default_serialization_registry)
        serialization_registry.register(
            "BlueskyRun", "application/json-seq", json_seq_exporter
        )
        app = build_app(
            catalog,
            serialization_registry=serialization_registry,
            include_routers=[validator_router],
        )
    with tiled.client.Context.from_app(app) as context:
        yield tiled.client.from_context(context)


def write_run(client, external_assets_folder):
    tw = TiledWriter(client, validate=False)
    for item in render_templated_documents(
        "external_assets.json", external_assets_folder
    ):
        if item["name"] == "start":
            uid = item["doc"]["uid"]
        tw(item["name"], item["doc"])
    return uid


def spans_by_name(spans):
    by_name = {}
    for span in spans:
        by_name.setdefault(span.name, []).append(span)
    return by_name


def test_writer_emits_a_trace_per_run(client, external_assets_folder, span_exporter):
    """Writing a run is one trace: a root span of the run, with a span per operation."""
    uid = write_run(client, external_assets_folder)
    spans = [s for s in span_exporter.get_finished_spans() if s.name.startswith("btp.")]

    (root,) = [s for s in spans if s.parent is None]
    assert root.name == "btp.run.write"
    assert root.attributes["btp.run.uid"] == uid
    assert root.status.is_ok or root.status.status_code == trace.StatusCode.UNSET
    assert {s.context.trace_id for s in spans} == {root.context.trace_id}

    by_name = spans_by_name(spans)
    by_id = {s.context.span_id: s for s in spans}
    parent = {s.name: by_id[s.parent.span_id].name for s in spans if s.parent}
    assert parent["btp.run.start"] == "btp.run.write"
    assert parent["btp.run.stop"] == "btp.run.write"
    assert parent["btp.run.close_streams"] == "btp.run.stop"
    assert set(by_name) >= {
        "btp.run.start",
        "btp.stream.create",
        "btp.internal_data.write",
        "btp.data_source.register",
        "btp.data_source.update",
        "btp.run.stop",
        "btp.run.close_streams",
    }
    assert {s.attributes["stream"] for s in by_name["btp.stream.create"]} == {
        "primary",
        "secondary",
    }
    assert {s.attributes["mimetype"] for s in by_name["btp.data_source.register"]}
    # The run span lasts until the Stop document is written
    assert root.end_time >= max(s.end_time for s in by_name["btp.run.stop"])


def test_failed_run_is_recorded(
    client, external_assets_folder, span_exporter, monkeypatch
):
    """An error while writing the Stop document marks the span of the run."""
    tw = TiledWriter(client, validate=False)
    *documents, stop = render_templated_documents(
        "external_assets.json", external_assets_folder
    )
    for item in documents:
        tw(item["name"], item["doc"])

    def failing_update_metadata(*args, **kwargs):
        raise RuntimeError("The server is gone")

    monkeypatch.setattr(Container, "update_metadata", failing_update_metadata)
    with pytest.raises(RuntimeError, match="The server is gone"):
        tw(stop["name"], stop["doc"])

    (root,) = [
        s for s in span_exporter.get_finished_spans() if s.name == "btp.run.write"
    ]
    assert root.parent is None
    assert root.status.status_code == trace.StatusCode.ERROR
    assert "The server is gone" in root.status.description
    assert [e.name for e in root.events] == ["exception"]


def test_validation_is_traced_in_the_request(
    traced_client, external_assets_folder, span_exporter
):
    """The validation endpoint adds its phases to the trace of the request, and the
    client its own span; Tiled reports the validation in the Server-Timing header."""
    uid = write_run(traced_client, external_assets_folder)
    stream = traced_client[uid]["primary"]
    span_exporter.clear()

    assert stream.validate(keys=["det-key2"]) is True
    spans = span_exporter.get_finished_spans()
    by_name = spans_by_name(spans)
    by_id = {s.context.span_id: s for s in spans}

    def ancestors(span):
        while span.parent and (span := by_id.get(span.parent.span_id)):
            yield span.name

    (client_span,) = by_name["btp.validate"]
    assert client_span.attributes["btp.validate.path"] == f"{uid}/primary/det-key2"
    (request,) = by_name["POST /custom/validate/{path:path}"]
    # Tiled instruments httpx2 as well, so the request carries the trace context and
    # the server continues the trace of the client
    assert request.context.trace_id == client_span.context.trace_id

    (phase,) = by_name["tiled.validate"]
    assert list(ancestors(phase))[:2] == ["tiled.app", request.name]
    (structure,) = by_name["btp.validate.structure"]
    assert structure.attributes["data_sources"] == 1
    (data_source,) = by_name["btp.validate.data_source"]
    assert (data_source.attributes["stream"], data_source.attributes["data_key"]) == (
        "primary",
        "det-key2",
    )
    assert list(ancestors(data_source))[:2] == [
        "btp.validate.structure",
        "tiled.validate",
    ]
    (read,) = by_name["btp.validate.read"]
    assert next(ancestors(read)) == "tiled.validate"

    response = traced_client.context.http_client.post(
        f"/custom/validate/{uid}", json={"ignore_errors": None}
    )
    assert "validate;dur=" in response.headers["Server-Timing"]


def test_export_is_traced_in_the_request(
    traced_client, external_assets_folder, span_exporter
):
    """Exporting the documents of a run is a span in the trace of the request."""
    uid = write_run(traced_client, external_assets_folder)
    run = traced_client[uid]
    span_exporter.clear()

    documents = list(run.documents())
    by_name = spans_by_name(span_exporter.get_finished_spans())

    (export,) = by_name["btp.export.json_seq"]
    assert export.attributes["run_uid"] == uid
    assert export.attributes["documents"] == len(documents)
    (client_span,) = by_name["btp.run.documents"]
    assert client_span.context.trace_id == export.context.trace_id


def test_server_spans_only_in_a_recorded_trace(span_exporter):
    """The spans of the server side are children of the span of the request; without
    one being recorded (tracing disabled on the server, URL excluded or trace not
    sampled), they are not started, so they do not form traces of their own."""
    with span_in_trace("btp.test", key="value") as span:
        assert span is None
    assert not span_exporter.get_finished_spans()

    with tracer.start_as_current_span("request") as request:
        with span_in_trace("btp.test", key="value") as span:
            assert span.is_recording()
    (child, parent) = span_exporter.get_finished_spans()
    assert (child.name, dict(child.attributes)) == ("btp.test", {"key": "value"})
    assert child.parent.span_id == request.context.span_id == parent.context.span_id
