"""Listing lifecycle after a crawl: count missing listings and expire the long-gone ones."""

import asyncio
import logging
import statistics
from datetime import datetime
from typing import Any

from real_estate_price_tracking_systems.application.ports import (
    ExpiryCandidate,
    LifecycleRepository,
    ListingVerifier,
    Liveness,
)
from real_estate_price_tracking_systems.domain.entities import CrawlRunStatus, RunMode

logger = logging.getLogger(__name__)

DEFAULT_MAX_MISSING_COUNT = 3
SKIPPED: dict[str, int] = {"incremented": 0, "expired": 0, "revived": 0, "unverified": 0}


class ApplyLifecycleUseCase:
    """Applies the lifecycle state transitions once a crawl run has completed."""

    def __init__(
        self,
        repo: LifecycleRepository,
        *,
        default_max_missing_count: int = DEFAULT_MAX_MISSING_COUNT,
        verifier: ListingVerifier | None = None,
        min_sweep_ratio: float = 0.85,
        history_sweeps: int = 3,
        min_history_sweeps: int = 2,
        max_verifications: int = 500,
        verify_concurrency: int = 3,
        verify_delay_sec: float = 0.3,
    ) -> None:
        self.repo = repo
        self.default_max_missing_count = default_max_missing_count
        # Without a verifier a listing at the threshold is expired on the count alone.
        self.verifier = verifier
        self.min_sweep_ratio = min_sweep_ratio
        self.history_sweeps = history_sweeps
        self.min_history_sweeps = min_history_sweeps
        self.max_verifications = max_verifications
        self.verify_concurrency = verify_concurrency
        self.verify_delay_sec = verify_delay_sec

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
        """Apply lifecycle for a run.

        Returns ``{"incremented", "expired", "revived", "unverified"}`` (plus ``"skipped"`` with the
        reason when nothing was done).

        Only a *completed full sweep that scraped something* may do anything: an incremental run
        sees only the newest pages, and a failed or empty sweep has not seen what it did not find.
        Two further guards stop a crawl that did not cover the site from expiring listings:

        * a sweep far smaller than the feed's recent complete sweeps is skipped (a partial crawl);
        * a listing that reached the missing threshold is checked against its own site first.
          Only evidence of removal expires it; a live page resets its count, and a block or an
          error leaves it for the next sweep.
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

        site_id, started_at = run["site_id"], run["started_at"]
        small = await self._abnormally_small(site_id, started_at, items_scraped)
        if small:
            logger.warning("Run '%s': lifecycle skipped, %s", crawl_run_id, small)
            return {**SKIPPED, "skipped": small}

        limit = (
            max_missing_count if max_missing_count is not None else self.default_max_missing_count
        )
        incremented = await self.repo.increment_missing(site_id, started_at)
        candidates = await self.repo.get_expiry_candidates(site_id, limit, self.max_verifications)
        gone, alive, unknown = await self._verify(candidates)
        expired = await self.repo.mark_expired(gone)
        revived = await self.repo.reset_missing(alive)
        await self.repo.mark_lifecycle_applied(crawl_run_id)

        stats = {
            "incremented": incremented,
            "expired": expired,
            "revived": revived,
            "unverified": len(unknown),
        }
        logger.info("Lifecycle applied for '%s': %s", crawl_run_id, stats)
        return stats

    async def _abnormally_small(
        self, site_id: str, started_at: datetime, items_scraped: int | None
    ) -> str | None:
        """A reason to skip when this sweep scraped much less than the feed's recent sweeps."""
        if items_scraped is None:
            return None
        previous = await self.repo.get_recent_full_sweep_items(
            site_id, started_at, self.history_sweeps
        )
        if len(previous) < self.min_history_sweeps:
            return None  # not enough history to call anything abnormal
        typical = statistics.median(previous)
        if typical > 0 and items_scraped < self.min_sweep_ratio * typical:
            return (
                f"{items_scraped} items is below {self.min_sweep_ratio:.0%} of the recent "
                f"median ({typical:.0f}); the crawl probably did not cover the site"
            )
        return None

    async def _verify(
        self, candidates: list[ExpiryCandidate]
    ) -> tuple[list[str], list[str], list[str]]:
        """Split candidates into ``(gone, alive, unknown)`` listing keys."""
        if self.verifier is None:
            return [c.listing_key for c in candidates], [], []
        gate = asyncio.Semaphore(self.verify_concurrency)

        async def check(candidate: ExpiryCandidate) -> tuple[str, Liveness]:
            async with gate:
                verdict = await self.verifier.check(candidate.url)  # type: ignore[union-attr]
                if self.verify_delay_sec > 0:
                    await asyncio.sleep(self.verify_delay_sec)  # stay polite to the site
            return candidate.listing_key, verdict

        results = await asyncio.gather(*(check(c) for c in candidates))
        by: dict[Liveness, list[str]] = {
            Liveness.GONE: [],
            Liveness.ALIVE: [],
            Liveness.UNKNOWN: [],
        }
        for key, verdict in results:
            by[verdict].append(key)
        return by[Liveness.GONE], by[Liveness.ALIVE], by[Liveness.UNKNOWN]

    async def refresh_gold_views(self) -> None:
        """Refresh the analytical materialized views."""
        await self.repo.refresh_gold_views()
