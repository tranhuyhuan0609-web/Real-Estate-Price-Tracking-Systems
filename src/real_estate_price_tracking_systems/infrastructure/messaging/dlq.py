"""Dead-letter queue: park the messages a consumer cannot process."""

import logging
from datetime import UTC, datetime
from typing import Any

from real_estate_price_tracking_systems.application.ports import EventPublisher

logger = logging.getLogger(__name__)


def dlq_record(consumer_group: str, msg: Any, exc: Exception) -> dict[str, Any]:
    """The JSON stored on the DLQ topic for one failed Kafka message."""
    key = getattr(msg, "key", None)
    return {
        "failed_at": datetime.now(UTC).isoformat(),
        "consumer_group": consumer_group,
        "topic": getattr(msg, "topic", "unknown"),
        "partition": getattr(msg, "partition", 0),
        "offset": getattr(msg, "offset", 0),
        "raw_key": key.decode("utf-8", errors="replace")
        if isinstance(key, bytes | bytearray)
        else str(key or ""),
        "raw_payload": getattr(msg, "value", None),
        "error_type": exc.__class__.__name__,
        "error_message": str(exc),
    }


async def forward_to_dlq(
    publisher: EventPublisher,
    dlq_topic: str,
    consumer_group: str,
    msg: Any,
    exc: Exception,
) -> bool:
    """Publish ``msg`` and the error to the DLQ topic.

    Returns False when the DLQ itself could not be written. The caller must then treat the
    message as *not handled* and retry it, because dropping it would lose the event.
    """
    record = dlq_record(consumer_group, msg, exc)
    try:
        await publisher.publish(
            topic=dlq_topic, key=str(record["raw_key"] or "unknown_key"), value=record
        )
    except Exception as err:
        logger.error("Failed to forward record to DLQ topic '%s': %s", dlq_topic, err)
        return False
    return True
