"""Store raw crawler events in the Bronze layer."""

import logging

from real_estate_price_tracking_systems.application.ports import BronzeRepository
from real_estate_price_tracking_systems.domain.entities import RawEventMessage

logger = logging.getLogger(__name__)


class StoreBronzeUseCase:
    """Writes batches of raw events into Bronze."""

    def __init__(self, bronze_repo: BronzeRepository) -> None:
        self.bronze_repo = bronze_repo

    async def process_batch(self, events: list[RawEventMessage]) -> int:
        if not events:
            return 0
        count = await self.bronze_repo.bulk_upsert_raw_events(events)
        logger.info("Bronze layer processed batch of %d events.", len(events))
        return count

    async def process_event(self, event: RawEventMessage) -> None:
        await self.bronze_repo.bulk_upsert_raw_events([event])
