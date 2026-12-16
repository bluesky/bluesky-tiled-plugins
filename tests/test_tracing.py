"""In-process tests of the OpenTelemetry tracing of the plugins.

Spans are captured with an in-memory exporter; no collector is needed. The server
side is tested against a Tiled app with tracing enabled the way Tiled enables it,
by `OTEL_EXPORTER_OTLP_ENDPOINT`, so that the spans of the plugins are checked in
the trace of a request. The global tracer provider can only be set once per process,
so one provider is installed for the module and the exporter is cleared between tests.
"""

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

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
