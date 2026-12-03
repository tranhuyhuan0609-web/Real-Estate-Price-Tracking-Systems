"""Dead-letter queue: park the messages a consumer cannot process."""

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from aiokafka import AIOKafkaConsumer
from pymongo import AsyncMongoClient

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


def _mongo_filter(site_id: str | None, error_type: str | None) -> dict[str, Any]:
    query: dict[str, Any] = {}
    if error_type:
        query["error_type"] = error_type
    if site_id:
        query["$or"] = [
            {"raw_payload.site_id": site_id},
            {"raw_key": {"$regex": f"^{re.escape(site_id)}_"}},
        ]
    return query


async def replay_from_mongo(
    *,
    mongo_uri: str,
    db_name: str,
    target_topic: str,
    publisher: EventPublisher,
    site_id: str | None = None,
    error_type: str | None = None,
    limit: int = 1000,
    delete_on_replay: bool = False,
) -> int:
    """Re-publish events archived in MongoDB ``dlq_events`` to ``target_topic``.

    Returns how many were republished. With ``delete_on_replay`` exactly those are removed from
    the archive; one that failed to publish stays, so replay can be run again.
    """
    client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongo_uri)
    try:
        collection = client[db_name]["dlq_events"]
        replayed_ids: list[Any] = []
        async for doc in collection.find(_mongo_filter(site_id, error_type)).limit(limit):
            raw_key = doc.get("raw_key") or "unknown_key"
            payload = doc.get("raw_payload") or {k: v for k, v in doc.items() if k != "_id"}
            if isinstance(payload, dict):
                payload.pop("_id", None)
            try:
                await publisher.publish(topic=target_topic, key=raw_key, value=payload)
            except Exception as exc:
                logger.error("Failed to replay doc %s: %s", doc.get("_id"), exc)
                continue
            replayed_ids.append(doc["_id"])

        logger.info("Replayed %d DLQ records from '%s.dlq_events'", len(replayed_ids), db_name)
        if delete_on_replay and replayed_ids:
            result = await collection.delete_many({"_id": {"$in": replayed_ids}})
            logger.info("Deleted %d replayed records from dlq_events", result.deleted_count)
        return len(replayed_ids)
    finally:
        await client.close()


async def replay_from_kafka(
    *,
    bootstrap_servers: str,
    dlq_topic: str,
    target_topic: str,
    publisher: EventPublisher,
    site_id: str | None = None,
    error_type: str | None = None,
    limit: int = 1000,
    security: dict[str, Any] | None = None,
) -> int:
    """Replay straight from the Kafka DLQ topic (while it is still retained).

    A throwaway consumer group reads the topic from the beginning, so a replay never moves the
    offsets of a real consumer.
    """
    consumer = AIOKafkaConsumer(
        dlq_topic,
        bootstrap_servers=bootstrap_servers,
        **{k: v for k, v in (security or {}).items() if k != "bootstrap_servers"},
        group_id=f"dlq_replay_tool_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}",
        enable_auto_commit=True,
        auto_offset_reset="earliest",
        value_deserializer=lambda m: json.loads(m.decode("utf-8")),
    )
    await consumer.start()
    replayed = 0
    try:
        logger.info("Listening on Kafka DLQ topic '%s'...", dlq_topic)
        while replayed < limit:
            records = await consumer.getmany(timeout_ms=3000, max_records=min(20, limit - replayed))
            if not records:
                logger.info("No more messages found on DLQ topic.")
                break
            for messages in records.values():
                for msg in messages:
                    value = msg.value
                    if not isinstance(value, dict):
                        continue
                    if error_type and value.get("error_type") != error_type:
                        continue
                    payload = value.get("raw_payload") or value
                    raw_key = value.get("raw_key") or (
                        msg.key.decode("utf-8") if msg.key else "unknown_key"
                    )
                    if site_id:
                        event_site = payload.get("site_id") if isinstance(payload, dict) else None
                        if event_site != site_id and not raw_key.startswith(f"{site_id}_"):
                            continue
                    await publisher.publish(topic=target_topic, key=raw_key, value=payload)
                    replayed += 1
                    logger.info(
                        "Replayed message offset %d (key=%s) -> %s",
                        msg.offset,
                        raw_key,
                        target_topic,
                    )
                    if replayed >= limit:
                        break
        return replayed
    finally:
        await consumer.stop()
