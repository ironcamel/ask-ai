"""A RabbitMQ queue of questions for the assistants, used when RABBITMQ_URL is set.

The API publishes each question here, and `ask-ai-worker` answers them. Unlike
a background task, a queued question survives the API restarting, and one a
worker dies while answering is delivered again, to it or another worker.
"""

from typing import Annotated

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractQueue, AbstractRobustConnection
from fastapi import Depends
from pydantic import BaseModel

from ask_ai.config import settings

QUEUE_NAME = "assistant_replies"


class ReplyJob(BaseModel):
    """A question for an assistant, whose answer goes on the post."""

    post_id: int
    name: str
    query: str
    # The comment the question was asked in, if it wasn't asked in the post.
    # Jobs queued before this field existed don't have it.
    comment_id: int | None = None


async def declare_queue(channel: AbstractChannel) -> AbstractQueue:
    # Both the API and the worker declare it, so either can start first. It's
    # durable, and the messages persistent, so questions outlive a restart of
    # RabbitMQ too.
    return await channel.declare_queue(QUEUE_NAME, durable=True)


class ReplyQueue:
    """The API's connection to the queue, opened when the app starts."""

    def __init__(self, url: str):
        self.url = url
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None

    async def connect(self) -> None:
        # A robust connection reconnects on its own if RabbitMQ goes away.
        self._connection = await aio_pika.connect_robust(self.url)
        self._channel = await self._connection.channel()
        await declare_queue(self._channel)

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()

    async def publish(self, job: ReplyJob) -> None:
        """Queue the job, returning once RabbitMQ has confirmed it's stored."""
        if self._channel is None:
            raise RuntimeError("The reply queue isn't connected")
        message = aio_pika.Message(
            job.model_dump_json().encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        )
        await self._channel.default_exchange.publish(
            message, routing_key=QUEUE_NAME, timeout=10
        )


reply_queue = ReplyQueue(settings.rabbitmq_url) if settings.rabbitmq_url else None


def get_reply_queue() -> ReplyQueue | None:
    return reply_queue


ReplyQueueDep = Annotated[ReplyQueue | None, Depends(get_reply_queue)]
