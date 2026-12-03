"""MongoDB index setup for the Bronze and DLQ collections."""

import logging

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.errors import PyMongoError

logger = logging.getLogger(__name__)

RAW_COLLECTION = "raw_listings"
DLQ_COLLECTION = "dlq_events"


def _ensure_indexes(
    mongo_uri: str, db_name: str, collection: str, indexes: list[tuple[str, int, bool, str]]
) -> None:
    """Create ``(field, direction, unique, name)`` indexes; idempotent, so safe at every start."""
    client: MongoClient[dict[str, object]] = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
    try:
        target = client[db_name][collection]
        for field, direction, unique, name in indexes:
            target.create_index([(field, direction)], unique=unique, name=name)
        logger.info("MongoDB indexes ensured on '%s.%s'", db_name, collection)
    except PyMongoError as exc:
        logger.error("Failed to create MongoDB indexes on '%s': %s", collection, exc)
        raise
    finally:
        client.close()


def init_mongo_indexes(mongo_uri: str, db_name: str) -> None:
    """Indexes of ``raw_listings``: unique listing_key (the upsert filter), run ids, recency."""
    _ensure_indexes(
        mongo_uri,
        db_name,
        RAW_COLLECTION,
        [
            ("listing_key", ASCENDING, True, "idx_raw_listing_key"),
            ("crawl_run_ids", ASCENDING, False, "idx_raw_crawl_run_ids"),
            ("last_scraped_at", DESCENDING, False, "idx_raw_last_scraped_at"),
        ],
    )


def init_dlq_mongo_indexes(mongo_uri: str, db_name: str) -> None:
    """Indexes of ``dlq_events``: newest failures first, and by failing consumer group."""
    _ensure_indexes(
        mongo_uri,
        db_name,
        DLQ_COLLECTION,
        [
            ("failed_at", DESCENDING, False, "idx_dlq_failed_at"),
            ("consumer_group", ASCENDING, False, "idx_dlq_consumer_group"),
        ],
    )
