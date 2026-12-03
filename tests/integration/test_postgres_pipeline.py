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
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.known_listings_repo import (
    PgKnownListings,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.listing_repo import (
    PgListingRepository,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.price_drop_repo import (
    PgPriceDropRepository,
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


# --- lifecycle (per feed) --------------------------------------------------------------------

SWEEP_STARTED = T0 + DAY


async def make_run(pool: AsyncConnectionPool, run_id: str, site: str, started: datetime) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO crawl_runs (crawl_run_id, site_id, run_mode, status, items_scraped, started_at) "
            "VALUES (%s, %s, 'full_sweep', 'completed', 100, %s)",
            (run_id, site, started),
        )


class AlwaysGone:
    """A verifier that confirms removal, so these tests exercise the counting rules alone."""

    async def check(self, url: str) -> Any:
        from real_estate_price_tracking_systems.application.ports import Liveness

        return Liveness.GONE


async def lifecycle(
    pool: AsyncConnectionPool, site: str = "meeyland", n: int = 0, verifier: Any = None
) -> dict[str, int]:
    from real_estate_price_tracking_systems.application.use_cases.apply_lifecycle import (
        ApplyLifecycleUseCase,
    )
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.lifecycle_repo import (
        PgLifecycleRepository,
    )

    run_id = f"sweep_{site}_{n}"
    await make_run(pool, run_id, site, SWEEP_STARTED + n * DAY)
    use_case = ApplyLifecycleUseCase(
        PgLifecycleRepository(pool), verifier=verifier or AlwaysGone(), verify_delay_sec=0
    )
    return await use_case.execute(run_id)


async def missing(pool: AsyncConnectionPool) -> dict[str, tuple[int, str]]:
    rows = await fetch(pool, "SELECT listing_key, missing_count, status FROM listings")
    return {r["listing_key"]: (r["missing_count"], r["status"]) for r in rows}


async def test_lifecycle_counts_and_expires_only_the_feeds_own_missing_listings(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional(
        [
            obs(item(1), T0, feed="meeyland"),  # re-seen after the sweep started
            obs(item(2), T0, feed="meeyland"),  # vanished from the feed
            obs(item(3), T0, feed="meeyland_rent"),  # belongs to a sibling feed
        ]
    )
    await repo.ingest_batch_transactional(
        [obs(item(1), SWEEP_STARTED + timedelta(hours=1), feed="meeyland")]
    )

    stats = await lifecycle(pg_pool)

    assert (stats["incremented"], stats["expired"]) == (1, 0)
    assert await missing(pg_pool) == {
        "meeyland_1": (0, "active"),
        "meeyland_2": (1, "active"),
        "meeyland_3": (0, "active"),  # another feed's sweep says nothing about it
    }
    (run,) = await fetch(pg_pool, "SELECT lifecycle_applied_at FROM crawl_runs")
    assert run["lifecycle_applied_at"] is not None


async def test_a_listing_expires_after_consecutive_missed_sweeps_and_a_sighting_resets_it(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional(
        [obs(item(1), T0, feed="meeyland"), obs(item(2), T0, feed="meeyland")]
    )

    for sweep in range(2):
        await lifecycle(pg_pool, n=sweep)
    assert await missing(pg_pool) == {"meeyland_1": (2, "active"), "meeyland_2": (2, "active")}

    # listing 1 flickers back before the third sweep: its count resets
    await repo.ingest_batch_transactional(
        [obs(item(1), SWEEP_STARTED + 2 * DAY + timedelta(hours=1), feed="meeyland")]
    )
    stats = await lifecycle(pg_pool, n=2)

    assert stats["expired"] == 1
    state = await missing(pg_pool)
    assert state["meeyland_2"] == (3, "expired") and state["meeyland_1"][1] == "active"
    (ended,) = await fetch(
        pg_pool, "SELECT ended_at FROM listings WHERE listing_key = 'meeyland_2'"
    )
    assert ended["ended_at"] is not None


async def test_a_listing_seen_by_a_sibling_feed_is_not_missing(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    """One ad in two feeds is one listing: either feed seeing it keeps it alive."""
    await repo.ingest_batch_transactional([obs(item(1), T0, feed="meeyland")])
    await repo.ingest_batch_transactional(
        [obs(item(1), SWEEP_STARTED + timedelta(hours=1), feed="meeyland_rent")]
    )

    assert (await lifecycle(pg_pool))["incremented"] == 0


async def test_the_gold_views_refresh_and_partitions_are_created(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.lifecycle_repo import (
        PgLifecycleRepository,
    )

    await repo.ingest_batch_transactional([obs(item(1), T0)])
    lifecycle_repo = PgLifecycleRepository(pg_pool)

    await lifecycle_repo.refresh_gold_views()
    await lifecycle_repo.refresh_gold_views()  # repeatable, and the pooled connection stays usable
    # Events older than the first partition sit in DEFAULT; their month gets a partition now.
    await lifecycle_repo.ensure_history_partitions(months_ahead=2)
    assert await lifecycle_repo.ensure_history_partitions(months_ahead=2) == 0  # idempotent
    assert await lifecycle_repo.ensure_history_partitions(months_ahead=4) == 2  # two new months


async def test_run_progress_and_details(
    pg_pool: AsyncConnectionPool, repo: PgListingRepository
) -> None:
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.lifecycle_repo import (
        PgLifecycleRepository,
    )

    await make_run(pg_pool, "r9", "meeyland", T0)
    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE crawl_runs SET items_scraped = 10, items_processed = 4")
    lifecycle_repo = PgLifecycleRepository(pg_pool)

    assert await lifecycle_repo.get_run_progress("r9") == (10, 4)
    assert await lifecycle_repo.get_run_progress("nope") is None
    details = await lifecycle_repo.get_run_details("r9")
    assert details is not None and (details["site_id"], details["run_mode"]) == (
        "meeyland",
        "full_sweep",
    )


async def test_schedule_states_cover_every_feed_even_one_that_never_ran(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.crawl_run_repo import (
        PostgresCrawlRunRepository,
    )

    await make_run(pg_pool, "r1", "meeyland", T0)
    async with pg_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO crawl_runs (crawl_run_id, site_id, run_mode, status, started_at) "
            "VALUES ('r2', 'mogi', 'incremental', 'running', %s)",
            (T0 + DAY,),
        )
        await conn.execute(
            "UPDATE crawler_configs SET last_run_at = %s WHERE site_id = 'meeyland'", (T0,)
        )

    states = await PostgresCrawlRunRepository(pg_pool).get_schedule_states()

    assert set(states) == {"meeyland", "mogi", "meeyland_rent"}
    assert (states["meeyland"].last_run_at, states["meeyland"].last_full_sweep_at) == (T0, T0)
    assert states["meeyland"].running is False
    assert states["mogi"].running is True and states["mogi"].last_full_sweep_at is None
    assert states["meeyland_rent"].last_run_at is None


# --- leader election -------------------------------------------------------------------------


async def test_one_scheduler_leads_and_a_standby_takes_over_when_it_closes(
    postgres_dsn: str,
) -> None:
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.leader_lock import (
        PgAdvisoryLeaderLock,
    )

    first, second = PgAdvisoryLeaderLock(postgres_dsn), PgAdvisoryLeaderLock(postgres_dsn)
    try:
        assert await first.ensure() is True
        assert await second.ensure() is False
        assert await first.ensure() is True and await second.ensure() is False  # stable

        await first.close()
        assert first.is_leader is False
        assert await second.ensure() is True
    finally:
        await first.close()
        await second.close()


async def test_a_crashed_leader_is_replaced_and_steps_down(postgres_dsn: str) -> None:
    """Killing the leader's session releases the lock; the old leader notices and demotes itself."""
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.leader_lock import (
        SCHEDULER_LOCK_KEY,
        PgAdvisoryLeaderLock,
    )

    leader, standby = PgAdvisoryLeaderLock(postgres_dsn), PgAdvisoryLeaderLock(postgres_dsn)
    try:
        assert await leader.ensure() is True and await standby.ensure() is False

        async with await psycopg.AsyncConnection.connect(postgres_dsn, autocommit=True) as admin:
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_locks "
                "WHERE locktype = 'advisory' AND granted AND objid = %s AND pid <> pg_backend_pid()",
                (SCHEDULER_LOCK_KEY & 0xFFFFFFFF,),
            )

        assert await standby.ensure() is True  # took over
        assert await leader.ensure() is False  # lost its connection, so it must not keep crawling
    finally:
        await leader.close()
        await standby.close()


# --- lifecycle steps (used by verified expiry) -----------------------------------------------


def lifecycle_repo(pool: AsyncConnectionPool) -> Any:
    from real_estate_price_tracking_systems.infrastructure.persistence.postgres.lifecycle_repo import (
        PgLifecycleRepository,
    )

    return PgLifecycleRepository(pool)


async def test_missing_candidates_are_the_feeds_active_listings_at_the_threshold(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional(
        [
            obs(item(1), T0, feed="meeyland"),
            obs(item(2), T0, feed="meeyland"),
            obs(item(3), T0, feed="meeyland_rent"),  # another feed's listing
        ]
    )
    steps = lifecycle_repo(pg_pool)
    for _ in range(3):
        await steps.increment_missing("meeyland", SWEEP_STARTED)
    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE listings SET missing_count = 5 WHERE listing_key = 'meeyland_2'")

    found = await steps.get_expiry_candidates("meeyland", max_missing_count=3, limit=10)

    assert [c.listing_key for c in found] == ["meeyland_2", "meeyland_1"]  # most missing first
    assert found[0].url == "https://meeyland.com/2"
    assert len(await steps.get_expiry_candidates("meeyland", 3, limit=1)) == 1  # bounded
    assert await steps.get_expiry_candidates("meeyland", 6, limit=10) == []


async def test_expiring_and_resetting_only_touch_the_given_listings(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(n), T0, feed="meeyland") for n in (1, 2, 3)])
    steps = lifecycle_repo(pg_pool)
    for _ in range(3):
        await steps.increment_missing("meeyland", SWEEP_STARTED)

    assert await steps.mark_expired(["meeyland_1"]) == 1
    assert await steps.mark_expired(["meeyland_1"]) == 0  # already expired: not counted twice
    assert await steps.reset_missing(["meeyland_2"]) == 1
    assert await steps.mark_expired([]) == 0 and await steps.reset_missing([]) == 0

    assert await missing(pg_pool) == {
        "meeyland_1": (3, "expired"),
        "meeyland_2": (0, "active"),  # verified alive: the count starts over
        "meeyland_3": (3, "active"),  # left alone: no verdict yet
    }
    (ended,) = await fetch(
        pg_pool, "SELECT ended_at FROM listings WHERE listing_key = 'meeyland_1'"
    )
    assert ended["ended_at"] is not None


async def test_recent_full_sweeps_are_the_completed_ones_before_a_date(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    async with pg_pool.connection() as conn:
        for n, (mode, status, items) in enumerate(
            [
                ("full_sweep", "completed", 900),
                ("full_sweep", "completed", 1000),
                ("full_sweep", "failed", 5),
                ("incremental", "completed", 200),
                ("full_sweep", "completed", 1100),
                ("full_sweep", "completed", 50),
            ]
        ):
            await conn.execute(
                "INSERT INTO crawl_runs (crawl_run_id, site_id, run_mode, status, items_scraped, started_at) "
                "VALUES (%s, 'meeyland', %s, %s, %s, %s)",
                (f"r{n}", mode, status, items, T0 + n * DAY),
            )

    recent = await lifecycle_repo(pg_pool).get_recent_full_sweep_items(
        "meeyland", before=T0 + 5 * DAY, limit=3
    )

    assert recent == [1100, 1000, 900]  # newest first; failed and incremental runs excluded


async def test_verified_expiry_expires_only_what_the_site_confirms_gone(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    from real_estate_price_tracking_systems.application.ports import Liveness

    class Site:
        verdicts = {
            "https://meeyland.com/1": Liveness.GONE,
            "https://meeyland.com/2": Liveness.ALIVE,
            "https://meeyland.com/3": Liveness.UNKNOWN,
        }

        async def check(self, url: str) -> Liveness:
            return self.verdicts[url]

    await repo.ingest_batch_transactional([obs(item(n), T0, feed="meeyland") for n in (1, 2, 3)])
    for sweep in range(2):  # two sweeps miss all three
        await lifecycle(pg_pool, n=sweep, verifier=Site())
    assert all(state == (2, "active") for state in (await missing(pg_pool)).values())

    stats = await lifecycle(pg_pool, n=2, verifier=Site())  # the third reaches the threshold

    assert (stats["expired"], stats["revived"], stats["unverified"]) == (1, 1, 1)
    assert await missing(pg_pool) == {
        "meeyland_1": (3, "expired"),  # the site says it is gone
        "meeyland_2": (0, "active"),  # still live: the count starts over
        "meeyland_3": (3, "active"),  # blocked: no verdict, checked again next sweep
    }


async def test_an_abnormally_small_sweep_expires_nothing(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional([obs(item(n), T0, feed="meeyland") for n in (1, 2)])
    for sweep in range(3):  # three normal sweeps of 100 items
        await lifecycle(pg_pool, n=sweep)
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE listings SET status = 'active', missing_count = 2, ended_at = NULL"
        )
        await make_run(pg_pool, "small", "meeyland", SWEEP_STARTED + 10 * DAY)
        await conn.execute("UPDATE crawl_runs SET items_scraped = 30 WHERE crawl_run_id = 'small'")

    from real_estate_price_tracking_systems.application.use_cases.apply_lifecycle import (
        ApplyLifecycleUseCase,
    )

    stats = await ApplyLifecycleUseCase(
        lifecycle_repo(pg_pool), verifier=AlwaysGone(), verify_delay_sec=0
    ).execute("small")

    assert stats["expired"] == 0 and "skipped" in stats
    assert await missing(pg_pool) == {"meeyland_1": (2, "active"), "meeyland_2": (2, "active")}


# --- known listings (skipping detail pages) --------------------------------------------------


async def test_known_listings_are_the_active_ones_with_an_unchanged_price(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional(
        [
            obs(item(1, price=2_000_000_000)),
            obs(item(2, price=None)),
            obs(item(3, price=3_000_000_000)),
        ]
    )
    async with pg_pool.connection() as conn:
        await conn.execute(
            "UPDATE listings SET status = 'expired' WHERE listing_key = 'meeyland_3'"
        )

    known = PgKnownListings(pg_pool)
    unchanged = await known.unchanged(
        {
            "meeyland_1": 2_000_000_000,  # same price
            "meeyland_2": None,  # still no price
            "meeyland_3": 3_000_000_000,  # expired: its page is worth fetching again
            "meeyland_4": 1.0,  # never seen
        }
    )

    assert unchanged == {"meeyland_1", "meeyland_2"}
    assert await known.unchanged({"meeyland_1": 1_900_000_000}) == set()  # the price moved
    assert await known.unchanged({}) == set()


# --- price-drop alerts -----------------------------------------------------------------------


async def test_price_drop_repository_reports_each_drop_once(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    drops = PgPriceDropRepository(pg_pool)
    assert await drops.latest_history_id() == 0 and await drops.get_watermark() is None

    await repo.ingest_batch_transactional([obs(item(1, price=2_000_000_000), T0)])
    await repo.ingest_batch_transactional([obs(item(1, price=1_700_000_000), T0 + DAY)])  # -15%
    await repo.ingest_batch_transactional([obs(item(2, price=2_000_000_000), T0)])
    await repo.ingest_batch_transactional([obs(item(2, price=1_950_000_000), T0 + DAY)])  # -2.5%
    latest = await drops.latest_history_id()

    found = await drops.drops_between(0, latest, 10.0, 50)
    assert [(d.listing_key, d.percent) for d in found] == [("meeyland_1", -15.0)]
    assert (found[0].old_price_vnd, found[0].new_price_vnd) == (2_000_000_000, 1_700_000_000)
    assert await drops.drops_between(latest, latest, 10.0, 50) == []  # already reported

    await drops.set_watermark(latest)
    await drops.set_watermark(latest + 1)  # upsert
    assert await drops.get_watermark() == latest + 1

    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE listings SET status = 'expired'")
    assert await drops.drops_between(0, latest, 10.0, 50) == []  # an expired listing is not news


# --- unique properties -----------------------------------------------------------------------


def located(it: ParsedListingItem, fingerprint: str) -> ParsedListingItem:
    details = it.details.model_copy(update={"city_name": "Hà Nội", "district_name": "Cầu Giấy"})
    return it.model_copy(update={"property_fingerprint": fingerprint, "details": details})


async def test_a_property_listed_on_two_portals_counts_once(
    repo: PgListingRepository, pg_pool: AsyncConnectionPool
) -> None:
    await repo.ingest_batch_transactional(
        [
            obs(located(item(1, source="meeyland"), "fp-x"), T0),
            obs(
                located(item(1, source="mogi"), "fp-x"), T0 + DAY
            ),  # seen later: the representative
            obs(located(item(2, source="meeyland"), "fp-y"), T0),
        ]
    )

    rows = await fetch(
        pg_pool,
        "SELECT listing_key, duplicate_count, portals FROM unique_listings ORDER BY listing_key",
    )
    assert [(r["listing_key"], r["duplicate_count"], r["portals"]) for r in rows] == [
        ("meeyland_2", 1, ["meeyland"]),
        ("mogi_1", 2, ["meeyland", "mogi"]),
    ]

    async with pg_pool.connection() as conn:
        await conn.execute("REFRESH MATERIALIZED VIEW mv_ward_avg_price_per_m2")
    (stat,) = await fetch(pg_pool, "SELECT total_active_listings FROM mv_ward_avg_price_per_m2")
    assert stat["total_active_listings"] == 2  # three listings, two properties

    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE listings SET status = 'expired' WHERE listing_key = 'mogi_1'")
    rows = await fetch(
        pg_pool, "SELECT listing_key, duplicate_count FROM unique_listings ORDER BY 1"
    )
    assert [(r["listing_key"], r["duplicate_count"]) for r in rows] == [
        ("meeyland_1", 1),  # the surviving copy represents the property again
        ("meeyland_2", 1),
    ]
