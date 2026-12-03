"""AioKafkaEventPublisher against a fake aiokafka producer: settings, serialisation, acks."""

import asyncio
import json
from datetime import date
from typing import Any

import pytest

from real_estate_price_tracking_systems.infrastructure.messaging import producer as producer_module
from real_estate_price_tracking_systems.infrastructure.messaging.producer import (
    AioKafkaEventPublisher,
)


class FakeProducer:
    """Mimics AIOKafkaProducer: send() enqueues and returns a future the broker later resolves."""

    instances: list["FakeProducer"] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.sent: list[tuple[str, Any, Any]] = []
        self.started = self.stopped = False
        self.fail_keys: set[str] = set()
        FakeProducer.instances.append(self)

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send(self, topic: str, key: Any, value: Any) -> asyncio.Future[Any]:
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.sent.append((topic, key, value))
        if key in self.fail_keys:
            future.set_exception(ConnectionError(f"delivery of {key} failed"))
        else:
            future.set_result(object())
        return future

    async def send_and_wait(self, topic: str, key: Any, value: Any) -> None:
        await (await self.send(topic, key, value))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> type[FakeProducer]:
    FakeProducer.instances = []
    monkeypatch.setattr(producer_module, "AIOKafkaProducer", FakeProducer)
    return FakeProducer


async def test_producer_is_idempotent_and_waits_for_all_replicas(fake: type[FakeProducer]) -> None:
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.start()

    kwargs = fake.instances[0].kwargs
    assert (kwargs["acks"], kwargs["enable_idempotence"]) == ("all", True)
    assert kwargs["bootstrap_servers"] == "kafka:9092"


async def test_security_options_are_passed_through_but_cannot_override_the_servers(
    fake: type[FakeProducer],
) -> None:
    publisher = AioKafkaEventPublisher(
        "kafka:9092", security={"security_protocol": "SASL_SSL", "bootstrap_servers": "evil:1"}
    )
    await publisher.start()

    kwargs = fake.instances[0].kwargs
    assert kwargs["security_protocol"] == "SASL_SSL" and kwargs["bootstrap_servers"] == "kafka:9092"


async def test_values_are_json_utf8_and_keys_are_bytes(fake: type[FakeProducer]) -> None:
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.start()
    kwargs = fake.instances[0].kwargs

    encoded = kwargs["value_serializer"]({"title": "Nhà đẹp", "when": date(2026, 1, 2)})
    assert json.loads(encoded) == {"title": "Nhà đẹp", "when": "2026-01-02"}
    assert "Nhà đẹp".encode() in encoded  # not \u-escaped
    assert kwargs["key_serializer"]("meeyland_1") == b"meeyland_1"


async def test_start_is_idempotent_and_publish_starts_lazily(fake: type[FakeProducer]) -> None:
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.publish("t", "k", {"a": 1})  # never started explicitly
    await publisher.start()

    assert len(fake.instances) == 1
    assert fake.instances[0].sent == [("t", "k", {"a": 1})]


async def test_batch_sends_every_event(fake: type[FakeProducer]) -> None:
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.publish_batch("t", [("a", {"n": 1}), ("b", {"n": 2})])

    assert [(k, v) for _, k, v in fake.instances[0].sent] == [("a", {"n": 1}), ("b", {"n": 2})]


async def test_an_empty_batch_does_nothing(fake: type[FakeProducer]) -> None:
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.publish_batch("t", [])
    assert not fake.instances  # not even started


async def test_a_failed_delivery_surfaces_instead_of_being_reported_as_sent(
    fake: type[FakeProducer],
) -> None:
    """send() only enqueues; the error lives in the future it returns."""
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.start()
    fake.instances[0].fail_keys = {"bad"}

    with pytest.raises(ConnectionError, match="bad"):
        await publisher.publish_batch("t", [("good", {}), ("bad", {})])


async def test_stop_closes_the_producer_and_allows_a_restart(fake: type[FakeProducer]) -> None:
    publisher = AioKafkaEventPublisher("kafka:9092")
    await publisher.start()
    await publisher.stop()
    await publisher.stop()  # harmless twice
    assert fake.instances[0].stopped

    await publisher.start()
    assert len(fake.instances) == 2
