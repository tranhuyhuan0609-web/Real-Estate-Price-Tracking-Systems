"""Bronze repository: raw scraped payloads in MongoDB."""

import logging
from typing import Any

from pymongo import AsyncMongoClient, UpdateOne

from real_estate_price_tracking_systems.application.ports import BronzeRepository
from real_estate_price_tracking_systems.domain.entities import RawEventMessage

logger = logging.getLogger(__name__)


class MongoBronzeRepository(BronzeRepository):
    """One ``raw_listings`` document per listing, upserted by ``listing_key``."""

    def __init__(
        self, uri: str, db_name: str = "Property_data", collection_name: str = "raw_listings"
    ) -> None:
        self.client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(uri)
        self.collection = self.client[db_name][collection_name]

    async def bulk_upsert_raw_events(self, events: list[RawEventMessage]) -> int:
        """Upsert a batch and return how many documents were inserted or changed.

        The document keeps the latest payload, the first and last time it was scraped and the set
        of crawl runs that saw it. Every update is a set-union or a min/max, so applying the same
        event twice (Kafka redelivery) or events out of order leaves the document unchanged.
        """
        if not events:
            return 0
        operations = [
            UpdateOne(
                {"listing_key": event.listing_key},
                {
                    "$set": {"site_id": event.site_id, "latest_raw_payload": event.raw_payload},
                    "$max": {"last_scraped_at": event.scraped_at},
                    "$min": {"first_scraped_at": event.scraped_at},
                    "$addToSet": {"crawl_run_ids": event.crawl_run_id},
                    "$setOnInsert": {"listing_key": event.listing_key},
                },
                upsert=True,
            )
            for event in events
        ]
        try:
            result = await self.collection.bulk_write(operations, ordered=False)
        except Exception:
            logger.error("Failed to execute bulk_write on bronze MongoDB", exc_info=True)
            raise
        return (result.upserted_count or 0) + (result.modified_count or 0)

    async def close(self) -> None:
        await self.client.close()
