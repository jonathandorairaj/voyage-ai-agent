import asyncio
import os
import logging

from opentelemetry import trace, metrics
from opentelemetry.sdk.resources import Resource, SERVICE_NAME
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.instrumentation.requests import RequestsInstrumentor

logger = logging.getLogger(__name__)

# Load .env before anything imports langsmith: it reads (and caches) the
# LANGSMITH_* variables on first use. On Vercel there is no .env and this is a no-op.
from dotenv import load_dotenv  # noqa: E402

load_dotenv()


def langsmith_enabled() -> bool:
    return os.getenv("LANGSMITH_TRACING", "").lower() == "true" and bool(os.getenv("LANGSMITH_API_KEY"))


# Where a trace came from; attached to every LangSmith run so you can filter
# production vs preview vs local, and tie a trace to the commit that produced it.
# The VERCEL_* variables are set automatically on Vercel.
DEPLOYMENT_METADATA = {k: v for k, v in {
    "environment": os.getenv("VERCEL_ENV") or os.getenv("ENVIRONMENT") or "local",
    "git_commit": (os.getenv("VERCEL_GIT_COMMIT_SHA") or "")[:7],
    "git_branch": os.getenv("VERCEL_GIT_COMMIT_REF"),
    "deployment_url": os.getenv("VERCEL_URL"),
    "region": os.getenv("VERCEL_REGION"),
}.items() if v}


def setup_telemetry() -> None:
    """
    Initialise OpenTelemetry traces and metrics.
    Exporters point to the OTLP HTTP endpoint in OTEL_EXPORTER_OTLP_ENDPOINT
    (e.g. grafana/otel-lgtm on localhost:4318). When it's unset (e.g. on
    Vercel) telemetry stays off and the meters below are no-ops.
    """
    endpoint    = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        logger.info("OTEL_EXPORTER_OTLP_ENDPOINT not set — telemetry export disabled")
        return

    service     = os.getenv("OTEL_SERVICE_NAME", "voyage-api")
    environment = os.getenv("ENVIRONMENT", "development")

    resource = Resource(attributes={
        SERVICE_NAME:          service,
        "deployment.environment": environment,
    })

    # ── Traces ────────────────────────────────────────────────────────────────
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces")
        )
    )
    trace.set_tracer_provider(tracer_provider)

    # ── Metrics ───────────────────────────────────────────────────────────────
    metric_reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"),
        export_interval_millis=15_000,   # push every 15 s
    )
    meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    metrics.set_meter_provider(meter_provider)

    # ── Auto-instrument outbound HTTP (Google Maps / OpenWeather calls) ───────
    RequestsInstrumentor().instrument()

    logger.info("OpenTelemetry initialised → %s  (service=%s)", endpoint, service)


# ── Custom business meters ─────────────────────────────────────────────────────
# Import these wherever you want to record business events.

_meter = metrics.get_meter("voyage")

trips_counter = _meter.create_counter(
    name="voyage.trips.total",
    description="Number of trip planning requests",
    unit="1",
)

pdf_downloads_counter = _meter.create_counter(
    name="voyage.pdf.downloads.total",
    description="Number of PDF downloads",
    unit="1",
)

agent_errors_counter = _meter.create_counter(
    name="voyage.agent.errors.total",
    description="Number of agent-level errors",
    unit="1",
)

agent_duration_histogram = _meter.create_histogram(
    name="voyage.agent.duration",
    description="Time spent inside each agent (seconds)",
    unit="s",
)


def setup_langsmith() -> None:
    """
    Enable LangSmith tracing for the OpenAI Agents SDK.

    LangGraph runs and @traceable functions are traced by LangSmith on their own
    once LANGSMITH_TRACING=true and LANGSMITH_API_KEY are set. Agents SDK calls
    (Runner.run: LLM generations, tool calls, token usage) are not, so register
    LangSmith's processor with the SDK. Its spans nest under whichever LangSmith
    run is active (a LangGraph node or the traced sequential pipeline).

    add_trace_processor (not set_trace_processors) keeps OpenAI's own tracing too.
    """
    if not langsmith_enabled():
        logger.info("LANGSMITH_TRACING/LANGSMITH_API_KEY not set — LangSmith tracing disabled")
        return

    from agents import add_trace_processor
    from langsmith.wrappers import OpenAIAgentsTracingProcessor

    add_trace_processor(OpenAIAgentsTracingProcessor(metadata=DEPLOYMENT_METADATA))
    logger.info(
        "LangSmith tracing enabled (project=%s, environment=%s)",
        os.getenv("LANGSMITH_PROJECT", "default"), DEPLOYMENT_METADATA["environment"],
    )


def _flush_all() -> None:
    if langsmith_enabled():
        from langsmith.run_trees import get_cached_client

        # One shared client queues everything: LangGraph runs, @traceable runs and
        # the Agents SDK spans from OpenAIAgentsTracingProcessor.
        get_cached_client().flush(timeout=10)
    provider = trace.get_tracer_provider()
    if hasattr(provider, "force_flush"):        # only the SDK provider (OTel export on)
        provider.force_flush(timeout_millis=5000)


async def flush_traces() -> None:
    """
    Send any buffered traces before the request finishes.

    Trace exporters upload from background threads. On Vercel the function can
    be paused as soon as the response ends (there is no waitUntil for Python and
    only ~500 ms after SIGTERM), so anything still buffered would be lost. Call
    this at the end of every request that produces traces.
    """
    try:
        await asyncio.to_thread(_flush_all)
    except Exception:  # never fail a request because tracing couldn't upload
        logger.warning("Trace flush failed", exc_info=True)
