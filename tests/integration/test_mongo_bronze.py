"""MongoBronzeRepository and the index setup against a real MongoDB."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError

from real_estate_price_tracking_systems.domain.entities import RawEventMessage
from real_estate_price_tracking_systems.infrastructure.persistence.mongo import (
    MongoBronzeRepository,
    init_dlq_mongo_indexes,
    init_mongo_indexes,
)
from tests.fakes import make_item

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


def event(n: int = 1, run: str = "r1", at: datetime = T0, payload: Any = None) -> RawEventMessage:
    return RawEventMessage(
        listing_key=f"meeyland_{n}",
        site_id="meeyland",
        crawl_run_id=run,
        scraped_at=at,
        parsed_data=make_item(n),
        raw_payload=payload or {"price": n},
    )


@pytest.fixture
async def bronze(mongo_uri: str) -> AsyncIterator[MongoBronzeRepository]:
    with MongoClient(mongo_uri) as client:
        client.drop_database("bronze_test")
    repo = MongoBronzeRepository(mongo_uri, db_name="bronze_test")
    try:
        yield repo
    finally:
        await repo.close()


async def doc(repo: MongoBronzeRepository, listing_key: str) -> dict[str, Any]:
    found = await repo.collection.find_one({"listing_key": listing_key})
    assert found is not None
    return found


async def test_a_new_listing_is_inserted(bronze: MongoBronzeRepository) -> None:
    assert await bronze.bulk_upsert_raw_events([event(1), event(2)]) == 2
    assert await bronze.collection.count_documents({}) == 2
    d = await doc(bronze, "meeyland_1")
    assert (d["site_id"], d["crawl_run_ids"], d["latest_raw_payload"]) == (
        "meeyland",
        ["r1"],
        {"price": 1},
    )


async def test_redelivery_is_idempotent(bronze: MongoBronzeRepository) -> None:
    await bronze.bulk_upsert_raw_events([event(1)])
    await bronze.bulk_upsert_raw_events([event(1)])  # Kafka delivered it twice

    assert await bronze.collection.count_documents({}) == 1
    assert (await doc(bronze, "meeyland_1"))["crawl_run_ids"] == ["r1"]


async def test_a_second_run_extends_the_history(bronze: MongoBronzeRepository) -> None:
    await bronze.bulk_upsert_raw_events([event(1, "r1", T0, {"price": 1})])
    await bronze.bulk_upsert_raw_events([event(1, "r2", T0 + timedelta(days=1), {"price": 2})])

    d = await doc(bronze, "meeyland_1")
    assert sorted(d["crawl_run_ids"]) == ["r1", "r2"]
    assert d["latest_raw_payload"] == {"price": 2}
    assert d["first_scraped_at"].replace(tzinfo=UTC) == T0
    assert d["last_scraped_at"].replace(tzinfo=UTC) == T0 + timedelta(days=1)


async def test_an_out_of_order_event_cannot_move_the_window_backwards(
    bronze: MongoBronzeRepository,
) -> None:
    newer = T0 + timedelta(days=2)
    await bronze.bulk_upsert_raw_events([event(1, "r2", newer)])
    await bronze.bulk_upsert_raw_events([event(1, "r1", T0)])  # an older replayed event

    d = await doc(bronze, "meeyland_1")
    assert d["first_scraped_at"].replace(tzinfo=UTC) == T0  # widened
    assert d["last_scraped_at"].replace(tzinfo=UTC) == newer  # not moved back


async def test_an_empty_batch_is_a_no_op(bronze: MongoBronzeRepository) -> None:
    assert await bronze.bulk_upsert_raw_events([]) == 0


def test_indexes_are_created_and_unique(mongo_uri: str) -> None:
    init_mongo_indexes(mongo_uri, "index_test")
    init_mongo_indexes(mongo_uri, "index_test")  # idempotent
    init_dlq_mongo_indexes(mongo_uri, "index_test")

    with MongoClient(mongo_uri) as client:
        raw = client["index_test"]["raw_listings"]
        assert {"idx_raw_listing_key", "idx_raw_crawl_run_ids", "idx_raw_last_scraped_at"} <= set(
            raw.index_information()
        )
        assert "idx_dlq_failed_at" in client["index_test"]["dlq_events"].index_information()
        raw.insert_one({"listing_key": "dup"})
        with pytest.raises(DuplicateKeyError):
            raw.insert_one({"listing_key": "dup"})
        client.drop_database("index_test")
