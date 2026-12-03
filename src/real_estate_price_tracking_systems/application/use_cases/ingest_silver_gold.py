"""Turn raw listing events into Silver (listings, advertisers) and Gold (price history)."""

import logging

from real_estate_price_tracking_systems.application.ports import (
    ListingObservation,
    ListingRepository,
)
from real_estate_price_tracking_systems.domain.entities import RawEventMessage

logger = logging.getLogger(__name__)


class ProcessSilverGoldUseCase:
    """Writes raw events into the relational layers through the listing repository."""

    def __init__(self, pg_repo: ListingRepository) -> None:
        self.pg_repo = pg_repo

    async def execute(
        self, event: RawEventMessage, update_crawl_run: bool = True
    ) -> tuple[bool, bool]:
        """Write one event; returns ``(is_new, price_changed)``."""
        is_new, price_changed = await self.pg_repo.ingest_listing_transactional(
            item=event.parsed_data,
            crawl_run_id=event.crawl_run_id,
            update_crawl_run=update_crawl_run,
            event_time=event.scraped_at,
            feed=event.site_id,
        )
        logger.debug(
            "Processed Silver/Gold for '%s' (is_new=%s, price_changed=%s)",
            event.listing_key,
            is_new,
            price_changed,
        )
        return is_new, price_changed

    async def execute_batch(
        self, events: list[RawEventMessage]
    ) -> list[tuple[RawEventMessage, bool, bool]]:
        """Write a batch in one transaction; results follow the input order."""
        if not events:
            return []
        batch = [
            ListingObservation(e.parsed_data, e.crawl_run_id, e.scraped_at, feed=e.site_id)
            for e in events
        ]
        results = await self.pg_repo.ingest_batch_transactional(batch)
        return [
            (event, is_new, changed)
            for event, (is_new, changed) in zip(events, results, strict=True)
        ]
