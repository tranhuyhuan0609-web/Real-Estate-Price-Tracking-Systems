"""Silver/Gold ingestion against a real PostGIS: stale replay, media change, feeds, batch order."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from real_estate_price_tracking_systems.application.ports import ListingObservation
from real_estate_price_tracking_systems.domain.entities import (
    AdvertiserData,
    AdvertiserKind,
    ParsedListingItem,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.listing_repo import (
    PgListingRepository,
)
from tests.fakes import make_item

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def item(
    n: int = 1,
    price: float | None = 2_000_000_000,
    phone: str | None = "0900000001",
    media: list[str] | None = None,
    title: str | None = None,
    source: str = "meeyland",
) -> ParsedListingItem:
    base = make_item(n, source)
    details = base.details.model_copy(
        update={
            "media_list": media,
            "title": title or base.details.title,
            "lng": 106.7,
            "lat": 10.8,
        }
    )
    return base.model_copy(
        update={
            "current_price_vnd": price,
            "current_price_per_m2": price / 100 if price else None,
            "details": details,
            "advertiser": AdvertiserData(
                advertiser_id=f"adv_{source}_{phone}" if phone else None,
                phone=phone,
                name="Nguyễn Văn A",
                kind=AdvertiserKind.BROKER,
            ),
        }
    )


def obs(
    it: ParsedListingItem, t: datetime = T0, run: str = "", feed: str | None = None
) -> ListingObservation:
    return ListingObservation(it, run, t, feed)


@pytest.fixture
async def repo(pg_pool: AsyncConnectionPool) -> PgListingRepository:
    async with pg_pool.connection() as conn:
        for site in ("meeyland", "mogi", "meeyland_rent"):
            await conn.execute(
                "INSERT INTO crawler_configs (site_id, name, config_json, interval_seconds) "
                "VALUES (%s, %s, '{}', 300)",
                (site, site),
            )
    return PgListingRepository(pg_pool)


async def fetch(pool: AsyncConnectionPool, sql: str, *params: Any) -> list[dict[str, Any]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)  # type: ignore[arg-type]
        return await cur.fetchall()


async def listing(pool: AsyncConnectionPool, key: str = "meeyland_1") -> dict[str, Any]:
    (row,) = await fetch(pool, "SELECT * FROM listings WHERE listing_key = %s", key)
    return row


async def history(pool: AsyncConnectionPool, key: str = "meeyland_1") -> list[tuple[str, int]]:
    rows = await fetch(
        pool,
        "SELECT price_status, price_diff_vnd FROM listing_price_history "
        "WHERE listing_key = %s ORDER BY history_id",
        key,
    )
    return [(r["price_status"], int(r["price_diff_vnd"])) for r in rows]


# --- insert and price history ----------------------------------------------------------------


async def test_a_new_listing_writes_every_table(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    assert await repo.ingest_batch_transactional([obs(item())]) == [(True, False)]

    row = await listing(pg_pool)
    assert (row["status"], row["price_status"], int(row["current_price_vnd"])) == (
        "active",
        "initial",
        2_000_000_000,
    )
    (details,) = await fetch(
        pg_pool,
        "SELECT title, ST_X(geom) AS x, ST_Y(geom) AS y FROM listing_details "
        "WHERE listing_key = 'meeyland_1'",
    )
    assert (details["x"], details["y"]) == (106.7, 10.8)  # the point is stored as geometry
    assert await history(pg_pool) == [("initial", 0)]
    assert [r["site_id"] for r in await fetch(pg_pool, "SELECT site_id FROM listing_feeds")] == [
        "meeyland"
    ]
    (adv,) = await fetch(pg_pool, "SELECT * FROM advertisers")
    assert (adv["advertiser_id"], adv["kind"]) == ("adv_meeyland_0900000001", "broker")


async def test_price_changes_are_recorded_and_unchanged_prices_are_not(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(price=2_000_000_000), T0)])
    same = await repo.ingest_batch_transactional([obs(item(price=2_000_000_000), T0 + DAY)])
    drop = await repo.ingest_batch_transactional([obs(item(price=1_800_000_000), T0 + 2 * DAY)])
    rise = await repo.ingest_batch_transactional([obs(item(price=1_900_000_000), T0 + 3 * DAY)])

    assert (same, drop, rise) == ([(False, False)], [(False, True)], [(False, True)])
    assert await history(pg_pool) == [
        ("initial", 0),
        ("decreased", -200_000_000),
        ("increased", 100_000_000),
    ]
    row = await listing(pg_pool)
    assert (row["price_status"], int(row["current_price_vnd"])) == ("increased", 1_900_000_000)


async def test_a_withdrawn_price_becomes_contact_without_history(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(price=2_000_000_000), T0)])
    result = await repo.ingest_batch_transactional([obs(item(price=None), T0 + DAY)])

    assert result == [(False, True)]
    assert (await listing(pg_pool))["price_status"] == "contact"
    assert await history(pg_pool) == [("initial", 0)]


# --- stale events ----------------------------------------------------------------------------


async def test_a_stale_replay_cannot_roll_a_listing_back(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    """A week-old DLQ message must not revive an expired listing or restore last week's price."""
    await repo.ingest_batch_transactional([obs(item(price=2_000_000_000), T0 + 7 * DAY)])
    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE listings SET status = 'expired', ended_at = NOW()")

    stale = await repo.ingest_batch_transactional(
        [obs(item(price=3_000_000_000, phone="0900000002", title="OLD TITLE"), T0)]
    )

    assert stale == [(False, False)]
    row = await listing(pg_pool)
    assert row["status"] == "expired"  # not revived
    assert int(row["current_price_vnd"]) == 2_000_000_000  # not rolled back
    assert row["first_seen_at"] == T0  # the window only widens
    assert await history(pg_pool) == [("initial", 0)]
    (details,) = await fetch(pg_pool, "SELECT title FROM listing_details")
    assert details["title"] == "Nhà 1"
    advertisers = await fetch(pg_pool, "SELECT advertiser_id FROM advertisers")
    assert [a["advertiser_id"] for a in advertisers] == ["adv_meeyland_0900000001"]


async def test_a_fresh_event_revives_an_expired_listing(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(), T0)])
    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE listings SET status = 'expired', missing_count = 3")

    await repo.ingest_batch_transactional([obs(item(), T0 + DAY)])

    row = await listing(pg_pool)
    assert (row["status"], row["missing_count"], row["ended_at"]) == ("active", 0, None)


async def test_a_stale_event_may_still_fill_a_missing_published_at(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(), T0 + DAY)])
    published = item().model_copy(update={"published_at": T0 - DAY})

    await repo.ingest_batch_transactional([obs(published, T0)])

    assert (await listing(pg_pool))["published_at"] == T0 - DAY


# --- details ---------------------------------------------------------------------------------


async def test_a_media_only_change_is_detected(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(media=["https://x/1.jpg"]), T0)])
    await repo.ingest_batch_transactional(
        [obs(item(media=["https://x/1.jpg", "https://x/2.jpg"]), T0 + DAY)]
    )

    (details,) = await fetch(pg_pool, "SELECT media_list FROM listing_details")
    assert details["media_list"] == ["https://x/1.jpg", "https://x/2.jpg"]


async def test_unchanged_details_are_not_rewritten(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(media=["https://x/1.jpg"]), T0)])
    before = (await fetch(pg_pool, "SELECT xmin::text AS v FROM listing_details"))[0]["v"]

    await repo.ingest_batch_transactional([obs(item(media=["https://x/1.jpg"]), T0 + DAY)])
    after = (await fetch(pg_pool, "SELECT xmin::text AS v FROM listing_details"))[0]["v"]

    assert before == after  # no new row version: no MVCC bloat on every re-crawl


async def test_a_missing_incoming_value_keeps_the_stored_one(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(media=["https://x/1.jpg"]), T0)])
    await repo.ingest_batch_transactional([obs(item(media=None), T0 + DAY)])

    (details,) = await fetch(pg_pool, "SELECT media_list FROM listing_details")
    assert details["media_list"] == ["https://x/1.jpg"]


async def test_a_known_advertiser_survives_a_crawl_that_saw_no_phone(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(), T0)])
    await repo.ingest_batch_transactional([obs(item(phone=None), T0 + DAY)])

    assert (await listing(pg_pool))["advertiser_id"] == "adv_meeyland_0900000001"


# --- feeds -----------------------------------------------------------------------------------


async def test_two_feeds_share_one_listing(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(), T0, feed="meeyland")])
    await repo.ingest_batch_transactional([obs(item(), T0 + DAY, feed="meeyland_rent")])

    assert await fetch(pg_pool, "SELECT count(*) AS n FROM listings") == [{"n": 1}]
    feeds = await fetch(
        pg_pool, "SELECT site_id, first_seen_at, last_seen_at FROM listing_feeds ORDER BY site_id"
    )
    assert [f["site_id"] for f in feeds] == ["meeyland", "meeyland_rent"]
    assert feeds[1]["last_seen_at"] == T0 + DAY


async def test_an_event_from_an_unregistered_feed_is_an_integrity_error_and_writes_nothing(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    """It goes to the DLQ and can be replayed once the feed is synced."""
    with pytest.raises(psycopg.errors.IntegrityError):
        await repo.ingest_batch_transactional([obs(item(), T0, feed="nowhere")])

    assert await fetch(pg_pool, "SELECT count(*) AS n FROM listings") == [{"n": 0}]


# --- batches ---------------------------------------------------------------------------------


async def test_results_follow_the_input_order_whatever_the_lock_order(
    repo: PgListingRepository,
) -> None:
    batch = [obs(item(3)), obs(item(1)), obs(item(2, price=None))]
    assert await repo.ingest_batch_transactional(batch) == [(True, False)] * 3


async def test_repeated_observations_of_one_listing_in_a_batch_apply_in_order(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    results = await repo.ingest_batch_transactional(
        [
            obs(item(price=2_000_000_000), T0),
            obs(item(price=1_500_000_000), T0 + DAY),
            obs(item(price=1_500_000_000), T0 + 2 * DAY),
        ]
    )

    assert results == [(True, False), (False, True), (False, False)]
    assert await history(pg_pool) == [("initial", 0), ("decreased", -500_000_000)]


async def test_a_batch_is_all_or_nothing(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    bad = item(2, price=-5)  # violates chk_non_negative_price
    with pytest.raises(psycopg.errors.CheckViolation):
        await repo.ingest_batch_transactional([obs(item(1)), obs(bad)])

    assert await fetch(pg_pool, "SELECT count(*) AS n FROM listings") == [{"n": 0}]
    assert await fetch(pg_pool, "SELECT count(*) AS n FROM advertisers") == [{"n": 0}]


async def test_overlapping_batches_in_opposite_orders_do_not_deadlock(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    keys = list(range(1, 9))
    await repo.ingest_batch_transactional([obs(item(n), T0) for n in keys])

    def batch(order: list[int], day: int) -> list[ListingObservation]:
        return [obs(item(n, price=2_000_000_000 + day * 1000 + n), T0 + day * DAY) for n in order]

    jobs = [
        repo.ingest_batch_transactional(batch(keys if i % 2 else keys[::-1], i + 1))
        for i in range(8)
    ]
    results = await asyncio.wait_for(asyncio.gather(*jobs), timeout=60)  # a deadlock would hang

    assert len(results) == 8
    assert (await fetch(pg_pool, "SELECT count(*) AS n FROM listings"))[0]["n"] == 8


# --- crawl run bookkeeping -------------------------------------------------------------------


async def test_a_history_row_survives_an_unknown_crawl_run(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(), T0, run="run_that_was_deleted")])

    rows = await fetch(pg_pool, "SELECT crawl_run_id FROM listing_price_history")
    assert rows == [{"crawl_run_id": None}]


async def test_single_ingest_counts_on_its_crawl_run(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    async with pg_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO crawl_runs (crawl_run_id, site_id) VALUES ('r1', 'meeyland')"
        )

    await repo.ingest_listing_transactional(item(), "r1", event_time=T0)
    await repo.ingest_listing_transactional(item(price=1_000_000_000), "r1", event_time=T0 + DAY)
    await repo.batch_update_crawl_run_metrics("r1", items_processed=0)  # ignored
    await repo.batch_update_crawl_run_metrics("", items_processed=5)  # ignored

    (run,) = await fetch(pg_pool, "SELECT * FROM crawl_runs WHERE crawl_run_id = 'r1'")
    assert (run["items_processed"], run["new_listings_count"], run["price_changes_detected"]) == (
        2,
        1,
        1,
    )
