"""Tracing with OpenTelemetry, sent to OTEL_EXPORTER_OTLP_ENDPOINT when it's set.

FastAPI traces requests, and the Anthropic SDK its API calls, on their own,
with whatever tracer provider is set up. This sets one up that exports spans
over OTLP, and traces the database queries and RabbitMQ messages too. A queued
question's trace context goes along in its message, so the worker's answer is
part of the same trace as the request that asked it.
"""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.util.re import parse_env_headers

from ask_ai.config import settings


def setup_tracing(service_name: str) -> None:
    """Export spans, if OTEL_EXPORTER_OTLP_ENDPOINT is set, as service_name.

    Spans are sent in batches in the background, and the ones left are sent
    when the process exits.
    """
    endpoint = settings.otel_exporter_otlp_endpoint
    if endpoint is None:
        return
    headers = settings.otel_exporter_otlp_headers
    exporter = OTLPSpanExporter(
        endpoint=f"{endpoint.removesuffix('/')}/v1/traces",
        headers=parse_env_headers(headers.get_secret_value(), liberal=True)
        if headers
        else None,
    )
    # OTEL_RESOURCE_ATTRIBUTES, e.g. deployment.environment.name=production,
    # adds attributes to every span.
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)

    # It traces only the connections opened after it, so it comes before the
    # first query.
    PsycopgInstrumentor().instrument()
    AioPikaInstrumentor().instrument()
