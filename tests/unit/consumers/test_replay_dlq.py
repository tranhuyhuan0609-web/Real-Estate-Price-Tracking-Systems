"""DLQ archive consumer and Kafka replay, with fake Kafka and Mongo collection."""

import json
from types import SimpleNamespace
from typing import Any

import pytest

from real_estate_price_tracking_systems.infrastructure.messaging import dlq as dlq_module
from real_estate_price_tracking_systems.infrastructure.messaging.dlq import replay_from_kafka
from real_estate_price_tracking_systems.infrastructure.messaging.dlq_consumer import (
    DLQEventConsumerService,
)
from tests.fakes import FakePublisher
from tests.unit.consumers.test_consumers import FakeKafka


def dlq_msg(offset: int, value: Any, partition: int = 0, key: bytes | None = None) -> Any:
    return SimpleNamespace(topic="dlq", partition=partition, offset=offset, key=key, value=value)


def record(site: str = "meeyland", n: int = 1, error: str = "ValueError") -> dict[str, Any]:
    return {
        "failed_at": "2026-11-01T00:00:00+00:00",
        "consumer_group": "g",
        "raw_key": f"{site}_{n}",
        "raw_payload": {"site_id": site, "listing_key": f"{site}_{n}", "n": n},
        "error_type": error,
        "error_message": "boom",
    }


# --- the archive consumer --------------------------------------------------------------------


class FakeCollection:
    def __init__(self) -> None:
        self.ops: list[Any] = []
        self.fail = False

    async def bulk_write(self, operations: list[Any], ordered: bool = True) -> None:
        if self.fail:
            raise ConnectionError("mongo down")
        assert ordered is False
        self.ops += operations


def archiver(kafka: FakeKafka, collection: FakeCollection) -> DLQEventConsumerService:
    return DLQEventConsumerService(
        collection=collection, consumer_factory=lambda: kafka, group_id="dlq_writer", run_once=True
    )


def test_the_document_id_is_the_kafka_coordinates() -> None:
    doc = archiver(FakeKafka(), FakeCollection()).decode(dlq_msg(7, record(), partition=2))
    assert doc["_id"] == "dlq_2_7"
    assert (doc["kafka_topic"], doc["kafka_partition"], doc["kafka_offset"]) == ("dlq", 2, 7)
    assert "ingested_at" in doc and doc["error_type"] == "ValueError"


def test_an_existing_kafka_field_is_kept() -> None:
    doc = archiver(FakeKafka(), FakeCollection()).decode(
        dlq_msg(1, {**record(), "kafka_topic": "orig"})
    )
    assert doc["kafka_topic"] == "orig"


def test_a_non_object_record_is_still_archived() -> None:
    doc = archiver(FakeKafka(), FakeCollection()).decode(dlq_msg(1, "not json object"))
    assert doc["raw_payload"] == "not json object" and "failed_at" in doc


async def test_the_archive_write_is_set_on_insert() -> None:
    """So archiving the same record twice cannot overwrite what is already stored."""
    collection = FakeCollection()
    kafka = FakeKafka([dlq_msg(0, record(n=1)), dlq_msg(1, record(n=2))])

    consumer = archiver(kafka, collection)
    await consumer.run()

    assert len(collection.ops) == 2 and kafka.commits == 1
    for op in collection.ops:
        update = op._doc
        assert list(update) == ["$setOnInsert"] and op._upsert is True


async def test_an_archive_failure_is_retried_never_dropped() -> None:
    collection = FakeCollection()
    collection.fail = True
    kafka = FakeKafka([dlq_msg(0, record())])

    await archiver(kafka, collection).run()

    assert kafka.commits == 0 and len(kafka.seeks) == 1  # there is no DLQ for the DLQ


# --- replay from Kafka -----------------------------------------------------------------------


class FakeReplayConsumer:
    instance: "FakeReplayConsumer"
    queued: list[list[Any]] = []  # batches the next consumer will hand out

    def __init__(self, *topics: str, **kwargs: Any) -> None:
        self.topics, self.kwargs = topics, kwargs
        self.batches = [list(batch) for batch in FakeReplayConsumer.queued]
        self.started = self.stopped = False
        FakeReplayConsumer.instance = self

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def getmany(self, timeout_ms: int, max_records: int) -> dict[Any, list[Any]]:
        if not self.batches:
            return {}
        return {"tp": self.batches.pop(0)[:max_records]}


@pytest.fixture
def kafka_replay(monkeypatch: pytest.MonkeyPatch) -> type[FakeReplayConsumer]:
    monkeypatch.setattr(dlq_module, "AIOKafkaConsumer", FakeReplayConsumer)
    return FakeReplayConsumer


async def replay(messages: list[Any], **kwargs: Any) -> tuple[int, FakePublisher]:
    FakeReplayConsumer.queued = [messages]
    publisher = FakePublisher()
    count = await replay_from_kafka(
        bootstrap_servers="kafka:9092",
        dlq_topic="dlq",
        target_topic="raw",
        publisher=publisher,
        **kwargs,
    )
    return count, publisher


async def test_kafka_replay_republishes_the_original_payload(
    kafka_replay: type[FakeReplayConsumer],
) -> None:
    count, publisher = await replay([dlq_msg(0, record(n=1)), dlq_msg(1, record(n=2))])

    assert count == 2
    assert [(t, k) for t, k, _ in publisher.singles] == [
        ("raw", "meeyland_1"),
        ("raw", "meeyland_2"),
    ]
    assert publisher.singles[0][2] == record(n=1)["raw_payload"]
    consumer = kafka_replay.instance
    assert consumer.started and consumer.stopped
    assert consumer.kwargs["auto_offset_reset"] == "earliest"
    assert consumer.kwargs["group_id"].startswith("dlq_replay_tool_")  # never a real group


async def test_kafka_replay_filters_by_site_and_error_type(
    kafka_replay: type[FakeReplayConsumer],
) -> None:
    messages = [
        dlq_msg(0, record("meeyland", 1, "ValueError")),
        dlq_msg(1, record("mogi", 2, "ValueError")),
        dlq_msg(2, record("mogi", 3, "DataError")),
    ]
    count, publisher = await replay(messages, site_id="mogi", error_type="ValueError")

    assert count == 1 and [k for _, k, _ in publisher.singles] == ["mogi_2"]


async def test_kafka_replay_stops_at_the_limit(kafka_replay: type[FakeReplayConsumer]) -> None:
    count, publisher = await replay([dlq_msg(i, record(n=i)) for i in range(10)], limit=3)
    assert count == 3 and len(publisher.singles) == 3


async def test_kafka_replay_skips_non_objects_and_falls_back_to_the_message_key(
    kafka_replay: type[FakeReplayConsumer],
) -> None:
    bare = {"site_id": "mogi", "listing_key": "mogi_9"}  # an archived event without the wrapper
    count, publisher = await replay([dlq_msg(0, "garbage"), dlq_msg(1, bare, key=b"mogi_9")])

    assert count == 1
    assert publisher.singles[0][1:] == ("mogi_9", bare)


async def test_kafka_replay_with_nothing_to_replay(kafka_replay: type[FakeReplayConsumer]) -> None:
    count, publisher = await replay([])
    assert count == 0 and not publisher.singles and kafka_replay.instance.stopped


async def test_security_options_reach_the_replay_consumer(
    kafka_replay: type[FakeReplayConsumer],
) -> None:
    await replay([], security={"security_protocol": "SSL", "bootstrap_servers": "evil:1"})
    kwargs = kafka_replay.instance.kwargs
    assert kwargs["security_protocol"] == "SSL" and kwargs["bootstrap_servers"] == "kafka:9092"


async def test_the_deserializer_reads_json(kafka_replay: type[FakeReplayConsumer]) -> None:
    await replay([])
    deserializer = kafka_replay.instance.kwargs["value_deserializer"]
    assert deserializer(json.dumps({"a": "Nhà"}, ensure_ascii=False).encode()) == {"a": "Nhà"}
