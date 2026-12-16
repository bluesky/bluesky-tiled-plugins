"""OpenTelemetry tracing of the work done by the plugins.

Spans are emitted through the OpenTelemetry API only. They are recorded when the
process has configured a tracer provider with an exporter, and cost next to nothing
otherwise.

On the server, Tiled configures tracing when `OTEL_EXPORTER_OTLP_ENDPOINT` is set and
traces every request, so the spans of the validation endpoint and of the exporters
appear in the trace of their request. See the Tiled documentation on tracing.

On the client, e.g. a process running the bluesky `RunEngine` with a `TiledWriter`,
the application configures tracing. The Tiled client sends the trace context with its
requests, so the server adds its spans to the trace of the application, e.g. to the
trace of writing a run. The spans of the `RunEngine` itself join the trace when the
application runs the plan in a span of its own, e.g. with `tracer.start_as_current_span`.
"""

import contextlib

from opentelemetry import trace

from ._version import __version__

tracer = trace.get_tracer("bluesky_tiled_plugins", __version__)


def span_in_trace(name: str, **attributes):
    """A child span of the current span, if it is being recorded; otherwise nothing.

    For the work done on the server while handling a request: the span is added to the
    trace of the request, and no trace is started for a request that is not traced
    (tracing disabled, URL excluded from tracing or trace not sampled).
    """
    if not trace.get_current_span().is_recording():
        return contextlib.nullcontext()
    return tracer.start_as_current_span(name, attributes=attributes)
