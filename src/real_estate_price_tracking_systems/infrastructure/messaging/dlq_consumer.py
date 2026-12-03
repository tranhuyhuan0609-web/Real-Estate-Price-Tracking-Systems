"""DLQ archiver: Kafka DLQ topic -> MongoDB ``dlq_events`` (the source of ``replay-dlq``)."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pymongo import UpdateOne

from real_estate_price_tracking_systems.infrastructure.messaging.base_consumer import BaseConsumer
from real_estate_price_tracking_systems.infrastructure.observability.metrics import Heartbeat


class DLQEventConsumerService(BaseConsumer[dict[str, Any], None]):
    """Archives DLQ records. Failures are always retried: there is no DLQ for the DLQ."""

    name = "dlq"

    def __init__(
        self,
        *,
        collection: Any,
        consumer_factory: Callable[[], Any],
        group_id: str,
        init_indexes: Callable[[], None] | None = None,
        batch_size: int = 50,
        run_once: bool = False,
        heartbeat: Heartbeat | None = None,
    ) -> None:
        super().__init__(
            consumer_factory=consumer_factory,
            dlq_publisher=None,
            dlq_topic="",
            group_id=group_id,
            batch_size=batch_size,
            run_once=run_once,
            heartbeat=heartbeat,
        )
        self.collection = collection
        self._init_indexes = init_indexes

    async def setup(self) -> None:
        if self._init_indexes is not None:
            try:
                await asyncio.to_thread(self._init_indexes)
            except Exception as exc:
                self.log.warning("Could not initialise MongoDB DLQ indexes: %s", exc)

    def decode(self, msg: Any) -> dict[str, Any]:
        """The archived document. Its ``_id`` is the record's Kafka coordinates, so archiving the
        same record twice (redelivery, a restart) is a no-op."""
        now = datetime.now(UTC).isoformat()
        doc: dict[str, Any] = (
            dict(msg.value)
            if isinstance(msg.value, dict)
            else {"raw_payload": msg.value, "failed_at": now}
        )
        doc.setdefault("ingested_at", now)
        doc.setdefault("kafka_topic", msg.topic)
        doc.setdefault("kafka_partition", msg.partition)
        doc.setdefault("kafka_offset", msg.offset)
        doc["_id"] = f"{msg.topic}_{msg.partition}_{msg.offset}"
        return doc

    async def process_batch(self, events: list[dict[str, Any]]) -> list[None]:
        operations = [
            UpdateOne({"_id": d["_id"]}, {"$setOnInsert": d}, upsert=True) for d in events
        ]
        await self.collection.bulk_write(operations, ordered=False)
        return [None] * len(events)

    async def process_one(self, event: dict[str, Any]) -> None:
        await self.process_batch([event])
