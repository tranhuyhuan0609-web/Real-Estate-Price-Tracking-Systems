"""BaseConsumer semantics (commit / DLQ / rewind) and the Bronze consumer, with a fake Kafka."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pymongo.errors
import pytest
from aiokafka import TopicPartition

from real_estate_price_tracking_systems.application.use_cases.store_bronze import (
    StoreBronzeUseCase,
)
from real_estate_price_tracking_systems.domain.entities import RawEventMessage
from real_estate_price_tracking_systems.infrastructure.messaging import base_consumer
from real_estate_price_tracking_systems.infrastructure.messaging.base_consumer import BaseConsumer
from real_estate_price_tracking_systems.infrastructure.messaging.dlq import forward_to_dlq
from real_estate_price_tracking_systems.infrastructure.messaging.raw_consumer import (
    RawEventConsumerService,
)
from tests.fakes import FakePublisher, make_item

TOPIC = "raw"
DLQ = "dlq"


def msg(offset: int, value: Any = None, partition: int = 0, key: bytes | None = b"k") -> Any:
    return SimpleNamespace(
        topic=TOPIC,
        partition=partition,
        offset=offset,
        key=key,
        value=value if value is not None else {"n": offset},
    )


class FakeKafka:
    """A Kafka consumer double: hands out queued batches, records commits and seeks."""

    def __init__(self, *batches: list[Any]) -> None:
        self.batches = list(batches)
        self.commits = 0
        self.seeks: list[tuple[TopicPartition, int]] = []
        self.started = self.stopped = False
        self.consumer: BaseConsumer[Any, Any] | None = None

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def getmany(self, timeout_ms: int, max_records: int) -> dict[Any, list[Any]]:
        if not self.batches:
            return {}
        batch = self.batches.pop(0)
        grouped: dict[Any, list[Any]] = {}
        for m in batch:
            grouped.setdefault(TopicPartition(m.topic, m.partition), []).append(m)
        return grouped

    async def commit(self) -> None:
        self.commits += 1

    def seek(self, tp: TopicPartition, offset: int) -> None:
        self.seeks.append((tp, offset))


class ListConsumer(BaseConsumer[dict[str, Any], str]):
    """Stores events in a list; behaviour per event is scripted by ``fail``."""

    name = "test"

    def __init__(self, kafka: FakeKafka, dlq: FakePublisher | None, **kwargs: Any) -> None:
        super().__init__(
            consumer_factory=lambda: kafka,
            dlq_publisher=dlq,
            dlq_topic=DLQ,
            group_id="g",
            run_once=True,
            **kwargs,
        )
        self.stored: list[dict[str, Any]] = []
        self.fail: dict[int, Exception] = {}  # event n -> error
        self.batch_fails = False
        self.after: list[Any] = []

    def decode(self, msg: Any) -> dict[str, Any]:
        if msg.value.get("garbage"):
            raise ValueError("cannot decode")
        return dict(msg.value)

    async def process_batch(self, events: list[dict[str, Any]]) -> list[str]:
        if self.batch_fails or any(e["n"] in self.fail for e in events):
            raise RuntimeError("batch failed")
        self.stored += events
        return ["ok"] * len(events)

    async def process_one(self, event: dict[str, Any]) -> str:
        if event["n"] in self.fail:
            raise self.fail[event["n"]]
        self.stored.append(event)
        return "ok"

    def is_poison_pill(self, exc: Exception) -> bool:
        return isinstance(exc, ValueError)

    async def after_batch(self, results: list[tuple[dict[str, Any], str]]) -> None:
        self.after.append([e["n"] for e, _ in results])


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_: float) -> None: ...

    monkeypatch.setattr(base_consumer.asyncio, "sleep", instant)


def dlq_values(dlq: FakePublisher) -> list[dict[str, Any]]:
    return [value for _, _, value in dlq.singles]


async def run(kafka: FakeKafka, dlq: FakePublisher | None = None) -> ListConsumer:
    consumer = ListConsumer(kafka, dlq)
    await consumer.run()
    return consumer


# --- the happy path --------------------------------------------------------------------------


async def test_a_clean_batch_is_stored_and_committed() -> None:
    kafka = FakeKafka([msg(0), msg(1), msg(2)])
    dlq = FakePublisher()

    consumer = await run(kafka, dlq)

    assert [e["n"] for e in consumer.stored] == [0, 1, 2]
    assert (kafka.commits, kafka.seeks, consumer.total_processed) == (1, [], 3)
    assert consumer.after == [[0, 1, 2]] and not dlq.singles
    assert kafka.started and kafka.stopped


async def test_run_once_stops_after_idle_polls() -> None:
    kafka = FakeKafka()
    consumer = await run(kafka, FakePublisher())
    assert consumer.total_processed == 0 and kafka.stopped and kafka.commits == 0


async def test_each_batch_is_committed() -> None:
    kafka = FakeKafka([msg(0)], [msg(1)])
    await run(kafka, FakePublisher())
    assert kafka.commits == 2


# --- poison pills go to the DLQ --------------------------------------------------------------


async def test_an_undecodable_message_is_parked_and_the_rest_stored() -> None:
    kafka = FakeKafka([msg(0), msg(1, {"garbage": True}), msg(2)])
    dlq = FakePublisher()

    consumer = await run(kafka, dlq)

    assert [e["n"] for e in consumer.stored] == [0, 2]
    (record,) = dlq_values(dlq)
    assert (record["offset"], record["error_type"]) == (1, "ValueError")
    assert record["consumer_group"] == "g" and record["topic"] == TOPIC
    assert record["raw_key"] == "k" and record["raw_payload"] == {"garbage": True}
    assert (kafka.commits, kafka.seeks) == (1, [])  # parked counts as handled


async def test_a_bad_event_in_a_failing_batch_is_isolated_by_the_fallback() -> None:
    kafka = FakeKafka([msg(0), msg(1), msg(2)])
    dlq = FakePublisher()
    consumer = ListConsumer(kafka, dlq)
    consumer.fail = {1: ValueError("bad document")}

    await consumer.run()

    assert [e["n"] for e in consumer.stored] == [0, 2]  # the batch failed, then one by one
    assert [r["offset"] for r in dlq_values(dlq)] == [1]
    assert (kafka.commits, kafka.seeks) == (1, [])


async def test_a_batch_that_is_all_poison_is_still_committed() -> None:
    """Otherwise it would be redelivered, and parked again, after every restart."""
    kafka = FakeKafka([msg(0, {"garbage": True}), msg(1, {"garbage": True})])
    dlq = FakePublisher()

    consumer = await run(kafka, dlq)

    assert not consumer.stored and len(dlq.singles) == 2 and kafka.commits == 1


# --- transient errors rewind -----------------------------------------------------------------


async def test_a_transient_error_rewinds_to_the_failed_offset_without_committing() -> None:
    kafka = FakeKafka([msg(10), msg(11), msg(12)])
    dlq = FakePublisher()
    consumer = ListConsumer(kafka, dlq)
    consumer.fail = {11: ConnectionError("mongo down")}

    await consumer.run()

    assert kafka.seeks == [(TopicPartition(TOPIC, 0), 11)]
    assert kafka.commits == 0 and not dlq.singles
    # 12 was stored by the one-by-one fallback and will be delivered again after the seek:
    # that is at-least-once, and why every store must be idempotent.
    assert [e["n"] for e in consumer.stored] == [10, 12]
    assert consumer.total_processed == 1  # 12 is re-delivered by the seek, so not counted
    assert consumer.after == [[10]]


async def test_the_earliest_failed_offset_per_partition_is_rewound_to() -> None:
    kafka = FakeKafka([msg(5), msg(6), msg(7), msg(8), msg(3, partition=1), msg(4, partition=1)])
    consumer = ListConsumer(kafka, FakePublisher())
    consumer.fail = {6: ConnectionError("x"), 8: ConnectionError("y"), 4: ConnectionError("z")}

    await consumer.run()

    assert sorted((tp.partition, offset) for tp, offset in kafka.seeks) == [(0, 6), (1, 4)]
    assert kafka.commits == 0


async def test_when_the_dlq_is_down_a_poison_pill_is_retried_not_dropped() -> None:
    class DownPublisher(FakePublisher):
        async def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
            raise ConnectionError("kafka down")

    kafka = FakeKafka([msg(0), msg(1, {"garbage": True})])

    consumer = await run(kafka, DownPublisher())

    assert kafka.seeks == [(TopicPartition(TOPIC, 0), 1)] and kafka.commits == 0
    assert [e["n"] for e in consumer.stored] == [0]


async def test_without_a_dlq_publisher_nothing_is_parked() -> None:
    kafka = FakeKafka([msg(0, {"garbage": True})])
    await run(kafka, None)
    assert kafka.seeks == [(TopicPartition(TOPIC, 0), 0)] and kafka.commits == 0


async def test_a_failing_after_batch_hook_does_not_block_the_commit() -> None:
    kafka = FakeKafka([msg(0)])
    consumer = ListConsumer(kafka, FakePublisher())

    async def boom(results: Any) -> None:
        raise RuntimeError("hook")

    consumer.after_batch = boom  # type: ignore[method-assign]
    await consumer.run()
    assert kafka.commits == 1


async def test_stop_ends_the_loop() -> None:
    kafka = FakeKafka()
    consumer = ListConsumer(kafka, FakePublisher())
    consumer.run_once = False
    consumer.stop()
    await consumer.run()  # returns immediately because shutdown is already set
    assert kafka.stopped


# --- forward_to_dlq --------------------------------------------------------------------------


async def test_forward_to_dlq_reports_failure_instead_of_raising() -> None:
    class Down(FakePublisher):
        async def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
            raise ConnectionError("down")

    ok = await forward_to_dlq(Down(), DLQ, "g", msg(0), ValueError("x"))
    assert ok is False


async def test_forward_to_dlq_handles_a_message_without_a_key() -> None:
    dlq = FakePublisher()
    assert await forward_to_dlq(dlq, DLQ, "g", msg(3, key=None), ValueError("x")) is True
    (topic, key, record) = dlq.singles[0]
    assert (topic, key, record["raw_key"]) == (DLQ, "unknown_key", "")


# --- the Bronze consumer ---------------------------------------------------------------------


class FakeBronze:
    def __init__(self) -> None:
        self.events: list[RawEventMessage] = []
        self.error: Exception | None = None

    async def bulk_upsert_raw_events(self, events: list[RawEventMessage]) -> int:
        if self.error:
            raise self.error
        self.events += events
        return len(events)


def raw_event(n: int) -> dict[str, Any]:
    return RawEventMessage(
        listing_key=f"meeyland_{n}",
        site_id="meeyland",
        crawl_run_id="r1",
        parsed_data=make_item(n),
        raw_payload={"id": n},
    ).model_dump(mode="json")


def bronze_consumer(
    kafka: FakeKafka,
    bronze: FakeBronze,
    dlq: FakePublisher,
    indexes: Callable[[], None] | None = None,
) -> RawEventConsumerService:
    return RawEventConsumerService(
        use_case=StoreBronzeUseCase(bronze),
        consumer_factory=lambda: kafka,
        dlq_publisher=dlq,
        dlq_topic=DLQ,
        group_id="bronze",
        init_indexes=indexes,
        run_once=True,
    )


async def test_bronze_consumer_stores_valid_events_and_parks_invalid_ones() -> None:
    kafka = FakeKafka([msg(0, raw_event(1)), msg(1, {"listing_key": "x"}), msg(2, raw_event(3))])
    bronze, dlq = FakeBronze(), FakePublisher()

    await bronze_consumer(kafka, bronze, dlq).run()

    assert [e.listing_key for e in bronze.events] == ["meeyland_1", "meeyland_3"]
    (record,) = dlq_values(dlq)
    assert record["error_type"] == "ValidationError" and record["offset"] == 1
    assert kafka.commits == 1


async def test_bronze_connection_errors_are_retried_not_parked() -> None:
    kafka = FakeKafka([msg(0, raw_event(1))])
    bronze, dlq = FakeBronze(), FakePublisher()
    bronze.error = pymongo.errors.ServerSelectionTimeoutError("mongo down")

    await bronze_consumer(kafka, bronze, dlq).run()

    assert not dlq.singles and kafka.commits == 0
    assert kafka.seeks == [(TopicPartition(TOPIC, 0), 0)]


async def test_bronze_bad_documents_are_parked_after_the_fallback() -> None:
    kafka = FakeKafka([msg(0, raw_event(1))])
    bronze, dlq = FakeBronze(), FakePublisher()
    bronze.error = pymongo.errors.DocumentTooLarge("16MB")

    await bronze_consumer(kafka, bronze, dlq).run()

    assert [r["error_type"] for r in dlq_values(dlq)] == ["DocumentTooLarge"]
    assert kafka.commits == 1 and not kafka.seeks


async def test_bronze_setup_ensures_indexes_and_survives_failure() -> None:
    calls: list[str] = []

    def ok() -> None:
        calls.append("indexes")

    def broken() -> None:
        raise RuntimeError("mongo not ready")

    await bronze_consumer(FakeKafka(), FakeBronze(), FakePublisher(), ok).run()
    await bronze_consumer(
        FakeKafka(), FakeBronze(), FakePublisher(), broken
    ).run()  # must not raise
    assert calls == ["indexes"]
