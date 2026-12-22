from collections.abc import Iterator

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from ask_ai.main import app
from ask_ai.queue import ReplyJob, get_reply_queue
from ask_ai.worker import handle_message
from tests.conftest import FakeAssistant
from tests.helpers import FakeReplyQueue, create_comment, create_post, sign_up


class FakeMessage:
    """Stands in for a message delivered by RabbitMQ."""

    def __init__(self, body: bytes):
        self.body = body
        self.outcome: str | None = None

    async def ack(self) -> None:
        self.outcome = "ack"

    async def reject(self) -> None:
        self.outcome = "reject"


@pytest.fixture
def reply_queue(client: TestClient) -> Iterator[FakeReplyQueue]:
    reply_queue = FakeReplyQueue()
    app.dependency_overrides[get_reply_queue] = lambda: reply_queue
    yield reply_queue


def handle(
    engine: Engine, assistants: dict[str, FakeAssistant], body: bytes
) -> FakeMessage:
    message = FakeMessage(body)
    anyio.run(handle_message, engine, assistants, message)
    return message


def test_mention_in_post_is_queued(
    client: TestClient,
    reply_queue: FakeReplyQueue,
    assistants: dict[str, FakeAssistant],
):
    post = create_post(client, sign_up(client), "  @claude why is the sky blue?\n")

    assert reply_queue.jobs == [
        ReplyJob(
            post_id=post["id"], name="claude", query="@claude why is the sky blue?"
        )
    ]
    # The worker answers it, not the API.
    assert assistants["claude"].queries == []
    assert client.get(f"/posts/{post['id']}/comments").json() == []


def test_mention_in_comment_is_queued(client: TestClient, reply_queue: FakeReplyQueue):
    alice = sign_up(client)
    post = create_post(client, alice)
    comment = create_comment(client, alice, post["id"], "@gemini what about it?")

    assert reply_queue.jobs == [
        ReplyJob(
            post_id=post["id"],
            name="gemini",
            query="@gemini what about it?",
            comment_id=comment["id"],
        )
    ]


def test_nothing_queued_without_mention(
    client: TestClient, reply_queue: FakeReplyQueue
):
    alice = sign_up(client)
    post = create_post(client, alice, "no question")
    create_comment(client, alice, post["id"], "@claude")

    assert reply_queue.jobs == []


def test_queue_failure_still_creates_post(
    client: TestClient, reply_queue: FakeReplyQueue
):
    reply_queue.error = ConnectionError("RabbitMQ is down")
    post = create_post(client, sign_up(client), "@claude hello")

    assert client.get(f"/posts/{post['id']}").status_code == 200


def test_worker_posts_answer(
    client: TestClient, test_engine: Engine, assistants: dict[str, FakeAssistant]
):
    post = create_post(client, sign_up(client))
    job = ReplyJob(post_id=post["id"], name="gemini", query="@gemini hi")

    message = handle(test_engine, assistants, job.model_dump_json().encode())

    assert message.outcome == "ack"
    assert assistants["gemini"].queries == ["@gemini hi"]
    [comment] = client.get(f"/posts/{post['id']}/comments").json()
    assert comment["body"] == "gemini says: @gemini hi"
    assert client.get(f"/users/{comment['user_id']}").json()["username"] == "gemini"


def test_worker_sends_thread_with_question_in_comment(
    client: TestClient, test_engine: Engine, assistants: dict[str, FakeAssistant]
):
    alice = sign_up(client)
    post = create_post(client, alice, "A post")
    # Without a mention, so the API doesn't answer it too.
    comment = create_comment(client, alice, post["id"], "What about it?")
    job = ReplyJob(
        post_id=post["id"],
        name="gemini",
        query="What about it?",
        comment_id=comment["id"],
    )

    message = handle(test_engine, assistants, job.model_dump_json().encode())

    assert message.outcome == "ack"
    [prompt] = assistants["gemini"].queries
    assert '<post author="alice">A post</post>' in prompt
    assert '<question author="alice">What about it?</question>' in prompt


def test_worker_handles_jobs_queued_before_comment_id(
    client: TestClient, test_engine: Engine, assistants: dict[str, FakeAssistant]
):
    post = create_post(client, sign_up(client))
    body = f'{{"post_id": {post["id"]}, "name": "claude", "query": "@claude hi"}}'

    message = handle(test_engine, assistants, body.encode())

    assert message.outcome == "ack"
    assert assistants["claude"].queries == ["@claude hi"]


def test_worker_acks_when_llm_fails(
    client: TestClient, test_engine: Engine, assistants: dict[str, FakeAssistant]
):
    assistants["claude"].error = RuntimeError("API is down")
    post = create_post(client, sign_up(client))
    job = ReplyJob(post_id=post["id"], name="claude", query="@claude hi")

    message = handle(test_engine, assistants, job.model_dump_json().encode())

    # Asking again would most likely fail again, and cost again.
    assert message.outcome == "ack"
    assert client.get(f"/posts/{post['id']}/comments").json() == []


def test_worker_skips_deleted_post(
    client: TestClient, test_engine: Engine, assistants: dict[str, FakeAssistant]
):
    job = ReplyJob(post_id=1, name="claude", query="@claude hi")

    message = handle(test_engine, assistants, job.model_dump_json().encode())

    assert message.outcome == "ack"
    assert client.get("/comments").json() == []


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b'{"post_id": 1}',
        ReplyJob(post_id=1, name="nobody", query="@nobody hi")
        .model_dump_json()
        .encode(),
    ],
)
def test_worker_rejects_bad_messages(
    test_engine: Engine, assistants: dict[str, FakeAssistant], body: bytes
):
    message = handle(test_engine, assistants, body)

    assert message.outcome == "reject"
    assert all(a.queries == [] for a in assistants.values())
