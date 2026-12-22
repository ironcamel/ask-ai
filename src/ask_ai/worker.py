"""Answers the questions the API queues in RabbitMQ. Run it with `ask-ai-worker`.

Any number of workers can share the queue. Each answers up to LLM_THREADS
questions at once, and leaves the rest for the others.
"""

import asyncio
import logging
import signal

import aio_pika
from aio_pika.abc import AbstractIncomingMessage
from sqlalchemy import Engine

from ask_ai.assistants import LLM_THREADS, Assistant, get_assistants, reply_to_post
from ask_ai.config import settings
from ask_ai.database import engine
from ask_ai.queue import ReplyJob, declare_queue
from ask_ai.telemetry import setup_tracing

logger = logging.getLogger(__name__)


async def handle_message(
    engine: Engine, assistants: dict[str, Assistant], message: AbstractIncomingMessage
) -> None:
    """Answer one queued question, and remove it from the queue.

    The message is acknowledged only once the answer is posted, or the LLM call
    has failed, so a question isn't lost if the worker dies while answering it.
    A message that can't be handled at all is logged and dropped.
    """
    try:
        job = ReplyJob.model_validate_json(message.body)
        ask = assistants[job.name]
        await reply_to_post(
            engine, job.post_id, job.name, ask, job.query, job.comment_id
        )
    except Exception:
        logger.exception("Failed to answer a queued question: %r", message.body)
        await message.reject()
    else:
        await message.ack()


async def run(url: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    assistants = get_assistants()
    connection = await aio_pika.connect_robust(url)
    async with connection:
        channel = await connection.channel()
        # RabbitMQ sends only as many questions as can be answered at once.
        await channel.set_qos(prefetch_count=LLM_THREADS.total_tokens)
        queue = await declare_queue(channel)
        # Leaving the task group waits for the questions being answered, so a
        # stopped worker finishes them before it closes the connection.
        async with asyncio.TaskGroup() as answers:

            async def on_message(message: AbstractIncomingMessage) -> None:
                answers.create_task(handle_message(engine, assistants, message))

            consumer_tag = await queue.consume(on_message)
            logger.info("Waiting for questions on the %s queue", queue.name)
            await stop.wait()
            logger.info("Stopping, once the questions being answered are done")
            await queue.cancel(consumer_tag)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if settings.rabbitmq_url is None:
        raise SystemExit(
            "Set RABBITMQ_URL to the RabbitMQ server to take questions from"
        )
    setup_tracing("ask-ai-worker")
    asyncio.run(run(settings.rabbitmq_url))
