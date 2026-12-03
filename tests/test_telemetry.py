from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.genai import types
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind, StatusCode

from ask_ai import llm
from tests.conftest import FakeAssistant
from tests.helpers import create_post, sign_up


@pytest.fixture(scope="session")
def span_exporter() -> InMemorySpanExporter:
    # The global tracer provider can only be set once, so the tests share it.
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def spans(span_exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    span_exporter.clear()
    return span_exporter


def find_span(spans: InMemorySpanExporter, name: str) -> ReadableSpan:
    [span] = [s for s in spans.get_finished_spans() if s.name == name]
    return span


def test_reply_is_traced_with_the_request(
    client: TestClient, spans: InMemorySpanExporter
):
    post = create_post(client, sign_up(client), "@claude why is the sky blue?")

    request = find_span(spans, "POST /posts")
    reply = find_span(spans, "reply_to_post")
    assert request.kind == SpanKind.SERVER
    assert reply.context.trace_id == request.context.trace_id
    assert reply.attributes == {
        "ask_ai.assistant": "claude",
        "ask_ai.post_id": post["id"],
    }
    assert reply.status.status_code == StatusCode.UNSET


def test_failed_reply_is_an_error(
    client: TestClient,
    assistants: dict[str, FakeAssistant],
    spans: InMemorySpanExporter,
):
    assistants["gemini"].error = RuntimeError("API is down")
    create_post(client, sign_up(client), "@gemini hello")

    reply = find_span(spans, "reply_to_post")
    assert reply.status.status_code == StatusCode.ERROR
    [event] = reply.events
    assert event.name == "exception"
    assert event.attributes["exception.message"] == "API is down"


def test_gemini_call_is_traced(
    monkeypatch: pytest.MonkeyPatch, spans: InMemorySpanExporter
):
    response = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text="Blue.")])
            )
        ],
        model_version="gemini-test-001",
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=12, candidates_token_count=3
        ),
    )
    client = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **kwargs: response)
    )
    monkeypatch.setattr(llm, "_gemini_client", lambda: client)
    monkeypatch.setattr(llm.settings, "gemini_model", "gemini-test")

    assert llm.ask_gemini("@gemini why is the sky blue?") == "Blue."

    span = find_span(spans, "chat gemini-test")
    assert span.kind == SpanKind.CLIENT
    # No prompt or answer, just the metadata.
    assert span.attributes == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "gcp.gemini",
        "gen_ai.request.model": "gemini-test",
        "gen_ai.response.model": "gemini-test-001",
        "gen_ai.usage.input_tokens": 12,
        "gen_ai.usage.output_tokens": 3,
    }
