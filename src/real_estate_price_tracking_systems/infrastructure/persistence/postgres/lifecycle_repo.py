"""PostgreSQL implementation of :class:`LifecycleRepository`."""

import logging
from datetime import datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from real_estate_price_tracking_systems.application.ports import (
    ExpiryCandidate,
    LifecycleRepository,
)

logger = logging.getLogger(__name__)

# A listing is missing when this feed has seen it before and nothing has seen it since the sweep
# started (listings.last_seen_at is written by every feed of the portal, ADR 0002). Joining on
# listing_feeds keeps a mogi_apartment sweep from counting houses that only the mogi feed lists.
_INCREMENT_MISSING = """
    UPDATE listings l
    SET missing_count = l.missing_count + 1
    FROM listing_feeds f
    WHERE f.listing_key = l.listing_key
      AND f.site_id = %(feed)s
      AND l.status = 'active'
      AND l.last_seen_at < %(started)s
"""
_EXPIRE = """
    UPDATE listings l
    SET status = 'expired', ended_at = NOW()
    FROM listing_feeds f
    WHERE f.listing_key = l.listing_key
      AND f.site_id = %(feed)s
      AND l.status = 'active'
      AND l.missing_count >= %(max)s
"""
_RECENT_SWEEPS = """
    SELECT items_scraped FROM crawl_runs
    WHERE site_id = %(feed)s AND run_mode = 'full_sweep' AND status = 'completed'
      AND started_at < %(before)s
    ORDER BY started_at DESC LIMIT %(limit)s
"""
_CANDIDATES = """
    SELECT l.listing_key, d.url
    FROM listings l
    JOIN listing_details d ON d.listing_key = l.listing_key
    JOIN listing_feeds f ON f.listing_key = l.listing_key
    WHERE f.site_id = %(feed)s AND l.status = 'active' AND l.missing_count >= %(max)s
    ORDER BY l.missing_count DESC, l.last_seen_at
    LIMIT %(limit)s
"""
_EXPIRE_KEYS = """
    UPDATE listings SET status = 'expired', ended_at = NOW()
    WHERE listing_key = ANY(%(keys)s) AND status = 'active'
"""
_RESET_KEYS = "UPDATE listings SET missing_count = 0 WHERE listing_key = ANY(%(keys)s)"
_MARK_APPLIED = "UPDATE crawl_runs SET lifecycle_applied_at = NOW() WHERE crawl_run_id = %s"


class PgLifecycleRepository(LifecycleRepository):
    """Crawl-run progress, listing expiry and the materialized Gold views."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def get_run_progress(self, crawl_run_id: str) -> tuple[int, int] | None:
        """``(items_scraped, items_processed)`` of a run, or None if it does not exist."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT items_scraped, items_processed FROM crawl_runs WHERE crawl_run_id = %s",
                (crawl_run_id,),
            )
            row = await cur.fetchone()
        return (int(row[0] or 0), int(row[1] or 0)) if row else None

    async def get_run_details(self, crawl_run_id: str) -> dict[str, Any] | None:
        async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT crawl_run_id, site_id, run_mode, status, started_at, lifecycle_applied_at, "
                "items_scraped FROM crawl_runs WHERE crawl_run_id = %s",
                (crawl_run_id,),
            )
            return await cur.fetchone()

    async def get_recent_full_sweep_items(
        self, site_id: str, before: datetime, limit: int = 3
    ) -> list[int]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                _RECENT_SWEEPS, {"feed": site_id, "before": before, "limit": limit}
            )
            return [int(row[0] or 0) for row in await cur.fetchall()]

    async def increment_missing(self, site_id: str, started_at: datetime) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(_INCREMENT_MISSING, {"feed": site_id, "started": started_at})
            return cur.rowcount

    async def get_expiry_candidates(
        self, site_id: str, max_missing_count: int, limit: int
    ) -> list[ExpiryCandidate]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                _CANDIDATES, {"feed": site_id, "max": max_missing_count, "limit": limit}
            )
            return [ExpiryCandidate(row[0], row[1]) for row in await cur.fetchall()]

    async def mark_expired(self, listing_keys: list[str]) -> int:
        if not listing_keys:
            return 0
        async with self.pool.connection() as conn:
            return (await conn.execute(_EXPIRE_KEYS, {"keys": listing_keys})).rowcount

    async def reset_missing(self, listing_keys: list[str]) -> int:
        if not listing_keys:
            return 0
        async with self.pool.connection() as conn:
            return (await conn.execute(_RESET_KEYS, {"keys": listing_keys})).rowcount

    async def mark_lifecycle_applied(self, crawl_run_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(_MARK_APPLIED, (crawl_run_id,))

    async def apply_lifecycle_transaction(
        self,
        site_id: str,
        started_at: datetime,
        crawl_run_id: str,
        max_missing_count: int = 3,
    ) -> dict[str, int]:
        """Count missing listings, expire those at the threshold and mark the run, atomically."""
        async with self.pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(_INCREMENT_MISSING, {"feed": site_id, "started": started_at})
            incremented = cur.rowcount
            await cur.execute(_EXPIRE, {"feed": site_id, "max": max_missing_count})
            expired = cur.rowcount
            await cur.execute(_MARK_APPLIED, (crawl_run_id,))
        return {"incremented": incremented, "expired": expired}

    async def ensure_history_partitions(self, months_ahead: int = 2) -> int:
        """Create the monthly ``listing_price_history`` partitions up to ``months_ahead``."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT ensure_price_history_partitions(%s)", (months_ahead,))
            row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def refresh_gold_views(self) -> None:
        """Refresh the Gold materialized views without blocking readers."""
        async with self.pool.connection() as conn:
            await conn.set_autocommit(True)  # REFRESH ... CONCURRENTLY cannot run in a transaction
            try:
                await conn.execute(
                    "REFRESH MATERIALIZED VIEW CONCURRENTLY mv_ward_avg_price_per_m2"
                )
                await conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY mv_steep_price_drops_7d")
            except Exception:
                logger.error("Failed to refresh the Gold materialized views", exc_info=True)
                raise
            finally:
                await conn.set_autocommit(False)  # the connection goes back to the shared pool
            logger.info("Refreshed the Gold materialized views.")
