"""The DLQ archive and replay_from_mongo against a real MongoDB."""

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from pymongo import AsyncMongoClient

from real_estate_price_tracking_systems.infrastructure.messaging.dlq import replay_from_mongo
from real_estate_price_tracking_systems.infrastructure.messaging.dlq_consumer import (
    DLQEventConsumerService,
)
from tests.fakes import FakePublisher
from tests.unit.consumers.test_consumers import FakeKafka

DB = "dlq_test"


def failure(site: str, n: int, error: str = "ValueError") -> dict[str, Any]:
    return {
        "failed_at": "2026-11-01T00:00:00+00:00",
        "consumer_group": "g",
        "raw_key": f"{site}_{n}",
        "raw_payload": {"site_id": site, "listing_key": f"{site}_{n}", "n": n},
        "error_type": error,
        "error_message": "boom",
    }


def kafka_msg(offset: int, value: dict[str, Any]) -> Any:
    return SimpleNamespace(topic="dlq", partition=0, offset=offset, key=b"k", value=value)


@pytest.fixture
async def archive(mongo_uri: str) -> AsyncIterator[Any]:
    client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(mongo_uri)
    await client.drop_database(DB)
    try:
        yield client[DB]["dlq_events"]
    finally:
        await client.drop_database(DB)
        await client.close()


async def archive_events(collection: Any, *messages: Any) -> None:
    consumer = DLQEventConsumerService(
        collection=collection,
        consumer_factory=lambda: FakeKafka(list(messages)),
        group_id="dlq_writer",
        run_once=True,
    )
    await consumer.run()


async def test_archiving_the_same_record_twice_keeps_one_document(archive: Any) -> None:
    message = kafka_msg(5, failure("mogi", 1))

    await archive_events(archive, message)
    await archive_events(archive, message)  # redelivered after a restart

    assert await archive.count_documents({}) == 1
    doc = await archive.find_one({})
    assert doc["_id"] == "dlq_0_5" and doc["error_type"] == "ValueError"


async def replay(mongo_uri: str, **kwargs: Any) -> tuple[int, FakePublisher]:
    publisher = FakePublisher()
    count = await replay_from_mongo(
        mongo_uri=mongo_uri, db_name=DB, target_topic="raw", publisher=publisher, **kwargs
    )
    return count, publisher


@pytest.fixture
async def archived(archive: Any) -> Any:
    await archive_events(
        archive,
        kafka_msg(0, failure("meeyland", 1, "ValueError")),
        kafka_msg(1, failure("mogi", 2, "ValueError")),
        kafka_msg(2, failure("mogi", 3, "DataError")),
    )
    return archive


async def test_replay_republishes_the_original_payloads(mongo_uri: str, archived: Any) -> None:
    count, publisher = await replay(mongo_uri)

    assert count == 3
    keys = sorted(k for _, k, _ in publisher.singles)
    assert keys == ["meeyland_1", "mogi_2", "mogi_3"]
    payload = next(v for _, k, v in publisher.singles if k == "mogi_2")
    assert payload == {"site_id": "mogi", "listing_key": "mogi_2", "n": 2}  # no wrapper, no _id
    assert await archived.count_documents({}) == 3  # kept unless asked to delete


async def test_replay_filters_by_site_and_error_type(mongo_uri: str, archived: Any) -> None:
    by_site, publisher = await replay(mongo_uri, site_id="mogi")
    assert by_site == 2 and {k for _, k, _ in publisher.singles} == {"mogi_2", "mogi_3"}

    by_both, publisher = await replay(mongo_uri, site_id="mogi", error_type="DataError")
    assert by_both == 1 and [k for _, k, _ in publisher.singles] == ["mogi_3"]


async def test_replay_honours_the_limit(mongo_uri: str, archived: Any) -> None:
    count, publisher = await replay(mongo_uri, limit=2)
    assert count == 2 and len(publisher.singles) == 2


async def test_delete_on_replay_removes_exactly_what_was_republished(
    mongo_uri: str, archived: Any
) -> None:
    count, _ = await replay(mongo_uri, site_id="mogi", delete_on_replay=True)

    assert count == 2
    remaining = [d["raw_key"] async for d in archived.find({})]
    assert remaining == ["meeyland_1"]


async def test_a_failed_publish_stays_in_the_archive(mongo_uri: str, archived: Any) -> None:
    class Flaky(FakePublisher):
        async def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
            if key == "mogi_2":
                raise ConnectionError("kafka down")
            await super().publish(topic, key, value)

    publisher = Flaky()
    count = await replay_from_mongo(
        mongo_uri=mongo_uri,
        db_name=DB,
        target_topic="raw",
        publisher=publisher,
        delete_on_replay=True,
    )

    assert count == 2
    assert sorted([d["raw_key"] async for d in archived.find({})]) == ["mogi_2"]  # retry later
