"""Kafka event publisher built on aiokafka."""

import asyncio
import json
import logging
from typing import Any

from aiokafka import AIOKafkaProducer

from real_estate_price_tracking_systems.application.ports import EventPublisher

logger = logging.getLogger(__name__)


def _serialize(value: Any) -> bytes:
    return json.dumps(value, default=str, ensure_ascii=False).encode("utf-8")


class AioKafkaEventPublisher(EventPublisher):
    """Idempotent producer (``acks=all``) whose publish calls return only after the broker acked.

    Idempotence means a retry after a network blip cannot duplicate a record in its partition,
    and ``acks=all`` means an acknowledged record survives the loss of a broker. Both matter
    because the Bronze and Silver stages assume every published event is on the topic exactly
    once per attempt.
    """

    def __init__(self, bootstrap_servers: str, security: dict[str, Any] | None = None) -> None:
        """``security``: extra aiokafka kwargs (security_protocol, sasl_*, ssl_context)."""
        self.bootstrap_servers = bootstrap_servers
        self._security = {k: v for k, v in (security or {}).items() if k != "bootstrap_servers"}
        self._producer: AIOKafkaProducer | None = None

    async def start(self) -> None:
        if self._producer is not None:
            return
        producer = AIOKafkaProducer(
            bootstrap_servers=self.bootstrap_servers,
            acks="all",
            enable_idempotence=True,
            value_serializer=_serialize,
            key_serializer=lambda key: key.encode("utf-8") if isinstance(key, str) else key,
            **self._security,
        )
        await producer.start()
        self._producer = producer
        logger.info("Kafka producer started on %s", self.bootstrap_servers)

    async def stop(self) -> None:
        if self._producer is not None:
            producer, self._producer = self._producer, None
            await producer.stop()
            logger.info("Kafka producer stopped.")

    async def _ready(self) -> AIOKafkaProducer:
        if self._producer is None:
            await self.start()
        assert self._producer is not None
        return self._producer

    async def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
        producer = await self._ready()
        await producer.send_and_wait(topic=topic, key=key, value=value)

    async def publish_batch(self, topic: str, events: list[tuple[str, dict[str, Any]]]) -> None:
        if not events:
            return
        producer = await self._ready()
        # send() only enqueues the record and returns a future that resolves when the broker has
        # acknowledged it. Awaiting those futures is what surfaces a delivery error; without it a
        # failed batch would be reported as sent.
        delivery = await asyncio.gather(
            *(producer.send(topic=topic, key=key, value=value) for key, value in events)
        )
        await asyncio.gather(*delivery)
