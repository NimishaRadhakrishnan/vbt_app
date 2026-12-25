"""RedisPubSubBroadcaster implementation."""

from __future__ import annotations

import json
import logging

from redis.asyncio import Redis

from app.application.interfaces.websocket_broadcaster import WebSocketBroadcaster

logger = logging.getLogger(__name__)


class RedisPubSubBroadcaster(WebSocketBroadcaster):
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def broadcast(self, channel: str, message: dict) -> None:
        """Publish one message, and report honestly whether it went out.

        THE BUG THAT WAS HERE
        ---------------------
        The success log passed ``extra={"message": message}``. ``message``
        is a reserved attribute on ``logging.LogRecord``, so the logging
        call itself raised::

            KeyError: "Attempt to overwrite 'message' in LogRecord"

        The publish on the line above had already succeeded. The exception
        came from the *logging*, was caught by the handler below, and was
        reported as ``redis_pubsub_publish_failed`` - so every successful
        alert publish was logged as a failure.

        Found in the production logs on this server, not in a test:

            {"level": "ERROR", "logger": "...redis_pubsub_broadcaster",
             "message": "redis_pubsub_publish_failed", "channel": "alerts",
             "error": "\\"Attempt to overwrite 'message' in LogRecord\\""}

        Two consequences, both bad. A real publishing failure was
        indistinguishable from this one, and anyone reading the logs would
        conclude the alerts pipeline was broken when it was in fact
        working.

        The payload is logged under `payload` now, and truncated: an alert
        carries officer details, and a log line gets shipped, searched and
        kept.
        """
        try:
            payload = json.dumps(message)
        except (TypeError, ValueError) as e:
            # Serialisation is the one failure genuinely this object's
            # fault, and it means the message never left. Separated from
            # the publish so the two cannot be confused again.
            logger.error(
                "redis_pubsub_serialise_failed",
                extra={"channel": channel, "error": str(e)},
            )
            return

        try:
            await self._redis.publish(channel, payload)
        except Exception as e:
            logger.error(
                "redis_pubsub_publish_failed",
                extra={"channel": channel, "error": str(e)},
            )
            return

        # Outside the publish try/except on purpose: a logging problem must
        # never again be reported as a delivery problem.
        logger.info(
            "redis_pubsub_published",
            extra={"channel": channel, "payload": payload[:500]},
        )
