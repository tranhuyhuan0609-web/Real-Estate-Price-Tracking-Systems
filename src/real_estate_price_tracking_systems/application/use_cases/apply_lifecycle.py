"""Listing lifecycle after a crawl: count missing listings and expire the long-gone ones."""

import asyncio
import logging
from typing import Any

from real_estate_price_tracking_systems.application.ports import LifecycleRepository
from real_estate_price_tracking_systems.domain.entities import CrawlRunStatus, RunMode

logger = logging.getLogger(__name__)

DEFAULT_MAX_MISSING_COUNT = 3
SKIPPED: dict[str, int] = {"incremented": 0, "expired": 0}


class ApplyLifecycleUseCase:
    """Applies the lifecycle state transitions once a crawl run has completed."""

    def __init__(
        self,
        repo: LifecycleRepository,
        *,
        default_max_missing_count: int = DEFAULT_MAX_MISSING_COUNT,
    ) -> None:
        self.repo = repo
        self.default_max_missing_count = default_max_missing_count

    async def wait_for_ingestion(
        self,
        crawl_run_id: str,
        *,
        timeout_sec: float = 600.0,
        idle_sec: float = 60.0,
        poll_sec: float = 5.0,
        min_ratio: float = 0.95,
    ) -> bool:
        """Wait until the Silver/Gold consumers have processed (almost) every item of a run.

        Lifecycle compares each listing's ``last_seen_at`` with the sweep's start, so running it
        while events are still in Kafka would count listings that were seen as missing.
        Returns False when the run is unknown, ingestion stalls (no progress for ``idle_sec``
        below ``min_ratio``) or ``timeout_sec`` passes.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_sec
        last_progress_at = loop.time()
        last_processed = -1

        while loop.time() < deadline:
            progress = await self.repo.get_run_progress(crawl_run_id)
            if not progress:
                logger.warning("Run '%s' not found while waiting for ingestion.", crawl_run_id)
                return False

            scraped, processed = progress
            if scraped == 0 or processed >= scraped or processed / scraped >= min_ratio:
                logger.info(
                    "Ingestion gate reached for '%s': %d/%d processed.",
                    crawl_run_id,
                    processed,
                    scraped,
                )
                return True

            now = loop.time()
            if processed > last_processed:
                last_processed, last_progress_at = processed, now
            elif now - last_progress_at >= idle_sec:
                logger.warning(
                    "Ingestion stalled for %.1fs on run '%s' at %d/%d items (min_ratio %.2f).",
                    now - last_progress_at,
                    crawl_run_id,
                    processed,
                    scraped,
                    min_ratio,
                )
                return False
            await asyncio.sleep(poll_sec)

        logger.error(
            "Timed out waiting for ingestion on run '%s' after %.1fs", crawl_run_id, timeout_sec
        )
        return False

    async def execute(
        self, crawl_run_id: str, *, max_missing_count: int | None = None
    ) -> dict[str, Any]:
        """Apply lifecycle for a run; returns ``{"incremented": n, "expired": n}``.

        Only a *completed full sweep that scraped something* may expire listings: an incremental
        run sees only the newest pages, and a failed or empty sweep has not seen the listings it
        did not find.
        """
        run = await self.repo.get_run_details(crawl_run_id)
        if not run:
            logger.warning("Crawl run '%s' not found. Lifecycle skipped.", crawl_run_id)
            return dict(SKIPPED)

        if run.get("status") != CrawlRunStatus.COMPLETED.value:
            logger.warning(
                "Run '%s' has status '%s' (not completed). Lifecycle skipped.",
                crawl_run_id,
                run.get("status"),
            )
            return dict(SKIPPED)
        if run.get("run_mode") != RunMode.FULL_SWEEP.value:
            logger.info("Run '%s' is not a full sweep. Lifecycle skipped.", crawl_run_id)
            return dict(SKIPPED)
        items_scraped = run.get("items_scraped")
        if items_scraped is not None and items_scraped <= 0:
            logger.warning("Run '%s' scraped 0 items. Lifecycle skipped.", crawl_run_id)
            return dict(SKIPPED)

        limit = (
            max_missing_count if max_missing_count is not None else self.default_max_missing_count
        )
        stats = await self.repo.apply_lifecycle_transaction(
            site_id=run["site_id"],
            started_at=run["started_at"],
            crawl_run_id=crawl_run_id,
            max_missing_count=limit,
        )
        logger.info(
            "Lifecycle applied for '%s': %d listings counted missing, %d expired.",
            crawl_run_id,
            stats["incremented"],
            stats["expired"],
        )
        return stats

    async def refresh_gold_views(self) -> None:
        """Refresh the analytical materialized views."""
        await self.repo.refresh_gold_views()
