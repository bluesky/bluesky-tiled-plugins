(tracing)=

# Trace the Writing and Validation of Runs

The plugins are instrumented with [OpenTelemetry](https://opentelemetry.io/)
tracing, like [Tiled](https://blueskyproject.io/tiled/user-guide/tracing.html)
and the
[bluesky RunEngine](https://blueskyproject.io/bluesky/main/otel-tracing.html). A
trace records the timeline of one operation as a tree of spans; it shows where
exactly the time is spent when writing or validating a run, on the client and on
the server alike.

Tracing is off unless configured. The plugins only emit spans through the
OpenTelemetry API, which costs next to nothing when no tracer provider is
configured in the process.

## On the server

The Tiled server traces every request when the `OTEL_EXPORTER_OTLP_ENDPOINT`
environment variable is set; see the Tiled documentation for the setup and the
export to a collector. The work of the plugins then appears in the trace of its
request:

| Span                       | Parent                   | What it covers                                                                                                                                 |
| -------------------------- | ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `tiled.validate`           | `tiled.app`              | The validation endpoint, `/custom/validate/{path}`. Its duration is also reported as `validate` in the `Server-Timing` header of the response. |
| `btp.validate.structure`   | `tiled.validate`         | Validating the structure of all the external data sources of the entry; attribute `data_sources`.                                              |
| `btp.validate.data_source` | `btp.validate.structure` | One data source, opened in a worker thread; attributes `stream`, `data_key`, `mimetype`, `assets`.                                             |
| `btp.validate.read`        | `tiled.validate`         | Reading a sample of the data of one data key; attributes `stream`, `data_key`.                                                                 |
| `btp.export.json_seq`      | `tiled.pack`             | Building the documents of a run for the `application/json-seq` export; attributes `run_uid`, `documents`.                                      |

These spans are started only inside a traced request, so a request that is not
traced (tracing off, URL excluded, or trace not sampled) does not produce traces
of its own.

## On the client

In the process that writes to Tiled, e.g. the one running the `RunEngine`,
configure a tracer provider and an exporter with the OpenTelemetry SDK; the
[bluesky documentation](https://blueskyproject.io/bluesky/main/otel-tracing.html)
has an example. Writing a run with the `TiledWriter` is then one trace:

| Span                                     | Parent                                               | What it covers                                                                                                                                                    |
| ---------------------------------------- | ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `btp.run.write`                          | _(the span current when the Start document arrives)_ | The run, from its Start to its Stop document; attributes `btp.run.uid`, `btp.run.scan_id`, `btp.run.plan_name`. An error while writing the run is recorded on it. |
| `btp.run.start`                          | `btp.run.write`                                      | Creating the container of the run.                                                                                                                                |
| `btp.stream.create`, `btp.stream.update` | `btp.run.write`                                      | Creating the container of a stream, or updating its configuration; attribute `stream`.                                                                            |
| `btp.internal_data.write`                | `btp.run.write`                                      | Writing a batch of the internal (tabular and array) data of a stream; attributes `stream`, `rows`.                                                                |
| `btp.data_source.register`               | `btp.run.write`                                      | Registering the external data of a stream resource; attributes `stream`, `data_key`, `mimetype`.                                                                  |
| `btp.data_source.update`                 | `btp.run.write`                                      | Updating a data source with the data of stream datums; attributes `data_key`, `patch_shape`.                                                                      |
| `btp.run.stop`                           | `btp.run.write`                                      | Flushing the cached data, writing the Stop document; attribute `exit_status`.                                                                                     |
| `btp.run.validate`                       | `btp.run.stop`                                       | Validating the run, if the writer is asked to (deprecated).                                                                                                       |
| `btp.run.close_streams`                  | `btp.run.stop`                                       | Closing the live streams of the nodes of the run.                                                                                                                 |

The clients of runs and streams add spans of their own: `btp.validate` for each
request of `BlueskyRun.validate()` or `BlueskyEventStream.validate()`
(attributes `btp.validate.path`, `.fix`, `.read`), `btp.run.documents` for
`BlueskyRun.documents()` and `btp.stream.read` for reading a stream (attributes
`btp.stream.name`, `.variables`).

### One trace across the client and the server

The Tiled Python client (0.2.25 or later, which this package requires) sends the
trace context with its requests, in the standard `traceparent` header, while a
span is being recorded. A Tiled server with tracing enabled then adds its spans
to the trace of the application instead of starting a new one for each request:
the `btp.run.write` trace of a run also shows what the server did with each
request of the writer, and so does the trace of an application reading a run.
See the Tiled documentation on tracing.

### One trace with the RunEngine

The `RunEngine` records a span for each run (`Bluesky RunEngine run`) and for
its potentially long operations (`... wait`, `... set`, ...), but it does not
make the span of the run the current one while the run executes, so these spans,
and the `btp.run.write` span of the writer, are not nested in it. They all join
one trace when the plan is run inside a span of the application:

```python
from opentelemetry import trace

with trace.get_tracer("my_experiment").start_as_current_span("alignment"):
    RE(my_plan())
```

The spans of the `RunEngine` and of the writer are then children of the
`alignment` span, with the spans of the Tiled server under those of the writer.
