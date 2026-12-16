"""In-process tests of the OpenTelemetry tracing of the plugins.

Spans are captured with an in-memory exporter; no collector is needed. The server
side is tested against a Tiled app with tracing enabled the way Tiled enables it,
by `OTEL_EXPORTER_OTLP_ENDPOINT`, so that the spans of the plugins are checked in
the trace of a request. The global tracer provider can only be set once per process,
so one provider is installed for the module and the exporter is cleared between tests.
"""

import pytest
from tiled.client.container import Container
from examples.render import render_templated_documents
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from bluesky_tiled_plugins import TiledWriter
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
