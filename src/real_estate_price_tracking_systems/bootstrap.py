"""Composition root: the one place that turns Settings into real connections and use cases.

Everything is built lazily, so a process opens only what it touches: ``sync-configs`` needs
PostgreSQL only, ``replay-dlq --source mongo`` needs MongoDB and Kafka, and so on. Nothing else
imports infrastructure adapters into application code; entrypoints get what they need from here.

    async with AppContainer() as c:
        await c.open_pg()
        await c.start_publisher()
        await c.crawl_site_uc.execute("meeyland")
"""

import json
import logging
from functools import cached_property
from types import TracebackType
from typing import Any, Self

from aiokafka import AIOKafkaConsumer
from psycopg_pool import AsyncConnectionPool
from pymongo import AsyncMongoClient

from real_estate_price_tracking_systems.application.ports import Spider
from real_estate_price_tracking_systems.application.use_cases.apply_lifecycle import (
    ApplyLifecycleUseCase,
)
from real_estate_price_tracking_systems.application.use_cases.crawl_site import CrawlSiteUseCase
from real_estate_price_tracking_systems.application.use_cases.ingest_silver_gold import (
    ProcessSilverGoldUseCase,
)
from real_estate_price_tracking_systems.application.use_cases.notify_price_drops import (
    NotifyPriceDropsUseCase,
)
from real_estate_price_tracking_systems.application.use_cases.store_bronze import (
    StoreBronzeUseCase,
)
from real_estate_price_tracking_systems.application.use_cases.sync_site_configs import (
    SyncSiteConfigsUseCase,
)
from real_estate_price_tracking_systems.domain.entities import CrawlerConfig
from real_estate_price_tracking_systems.infrastructure.config import Settings, load_settings
from real_estate_price_tracking_systems.infrastructure.crawler.listing_verifier import (
    HttpListingVerifier,
)
from real_estate_price_tracking_systems.infrastructure.crawler.spiders import create_spider
from real_estate_price_tracking_systems.infrastructure.messaging.clean_consumer import (
    CleanEventProcessorService,
)
from real_estate_price_tracking_systems.infrastructure.messaging.dlq_consumer import (
    DLQEventConsumerService,
)
from real_estate_price_tracking_systems.infrastructure.messaging.producer import (
    AioKafkaEventPublisher,
)
from real_estate_price_tracking_systems.infrastructure.messaging.raw_consumer import (
    RawEventConsumerService,
)
from real_estate_price_tracking_systems.infrastructure.notifications.telegram import TelegramClient
from real_estate_price_tracking_systems.infrastructure.notifications.telegram_notifier import (
    TelegramNotifier,
)
from real_estate_price_tracking_systems.infrastructure.observability.metrics import Heartbeat
from real_estate_price_tracking_systems.infrastructure.persistence.mongo import (
    MongoBronzeRepository,
    init_dlq_mongo_indexes,
    init_mongo_indexes,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.config_repo import (
    PostgresConfigRepository,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.connection import (
    create_pg_pool,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.crawl_run_repo import (
    PostgresCrawlRunRepository,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.known_listings_repo import (
    PgKnownListings,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.leader_lock import (
    PgAdvisoryLeaderLock,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.lifecycle_repo import (
    PgLifecycleRepository,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.listing_repo import (
    PgListingRepository,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.price_drop_repo import (
    PgPriceDropRepository,
)

logger = logging.getLogger(__name__)


class AppContainer:
    """Lazy dependency container. Use as ``async with`` so connections are closed on exit."""

    def __init__(self, settings: Settings | None = None, *, refetch_details: bool = False) -> None:
        self.settings = settings or load_settings()
        # True: every detail page is fetched, whatever detail_page.skip_known says (backfills).
        self.refetch_details = refetch_details
        self._pg_opened = False
        self._publisher_started = False

    # ------------------------------------------------------------- lifecycle
    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def open_pg(self) -> AsyncConnectionPool:
        if not self._pg_opened:
            await self.pg_pool.open(wait=True)
            self._pg_opened = True
        return self.pg_pool

    async def start_publisher(self) -> AioKafkaEventPublisher:
        if not self._publisher_started:
            await self.publisher.start()
            self._publisher_started = True
        return self.publisher

    async def close(self) -> None:
        """Close only what was opened, in reverse order of dependence."""
        if self._publisher_started:
            await self.publisher.stop()
        if self._pg_opened:
            await self.pg_pool.close()
        if "bronze_repo" in self.__dict__:
            await self.bronze_repo.close()
        if "listing_verifier" in self.__dict__:
            await self.listing_verifier.close()
        if "leader_lock" in self.__dict__:
            await self.leader_lock.close()
        if "mongo_client" in self.__dict__:
            await self.mongo_client.close()
        logger.debug("AppContainer closed.")

    # ------------------------------------------------------------- connections
    @cached_property
    def pg_pool(self) -> AsyncConnectionPool:
        return create_pg_pool(self.settings.postgres_dsn)

    @cached_property
    def publisher(self) -> AioKafkaEventPublisher:
        return AioKafkaEventPublisher(
            self.settings.KAFKA_BOOTSTRAP_SERVERS, security=self.settings.kafka_client_kwargs()
        )

    @cached_property
    def leader_lock(self) -> PgAdvisoryLeaderLock:
        """Scheduler leadership (a dedicated connection, outside the pool)."""
        return PgAdvisoryLeaderLock(self.settings.postgres_dsn)

    @cached_property
    def mongo_client(self) -> AsyncMongoClient[dict[str, Any]]:
        return AsyncMongoClient(self.settings.mongo_uri)

    def kafka_consumer(self, topic: str, group_id: str) -> AIOKafkaConsumer:
        """A new, not yet started consumer: manual commits, JSON values."""
        return AIOKafkaConsumer(
            topic,
            **self.settings.kafka_client_kwargs(),
            group_id=group_id,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
            value_deserializer=lambda m: json.loads(m.decode("utf-8")),
        )

    # ------------------------------------------------------------- repositories
    @cached_property
    def config_repo(self) -> PostgresConfigRepository:
        return PostgresConfigRepository(self.pg_pool)

    @cached_property
    def crawl_run_repo(self) -> PostgresCrawlRunRepository:
        return PostgresCrawlRunRepository(self.pg_pool)

    @cached_property
    def listing_repo(self) -> PgListingRepository:
        return PgListingRepository(self.pg_pool)

    @cached_property
    def lifecycle_repo(self) -> PgLifecycleRepository:
        return PgLifecycleRepository(self.pg_pool)

    @cached_property
    def price_drop_uc(self) -> NotifyPriceDropsUseCase | None:
        """The price-drop digest; None while Telegram is not configured or the alert is off."""
        s = self.settings
        token = s.TELEGRAM_BOT_TOKEN.get_secret_value()
        if not (token and s.TELEGRAM_CHAT_ID and s.PRICE_DROP_ALERT_INTERVAL_SEC > 0):
            return None
        return NotifyPriceDropsUseCase(
            PgPriceDropRepository(self.pg_pool),
            TelegramNotifier(TelegramClient(token), s.TELEGRAM_CHAT_ID),
            min_percent=s.PRICE_DROP_ALERT_MIN_PERCENT,
        )

    def _create_spider(self, config: CrawlerConfig) -> Spider:
        known = None if self.refetch_details else self.known_listings
        return create_spider(config, known)

    @cached_property
    def known_listings(self) -> PgKnownListings:
        return PgKnownListings(self.pg_pool)

    @cached_property
    def bronze_repo(self) -> MongoBronzeRepository:
        return MongoBronzeRepository(self.settings.mongo_uri, db_name=self.settings.MONGO_DB)

    # ------------------------------------------------------------- use cases
    @cached_property
    def crawl_site_uc(self) -> CrawlSiteUseCase:
        return CrawlSiteUseCase(
            config_repo=self.config_repo,
            crawl_run_repo=self.crawl_run_repo,
            event_publisher=self.publisher,
            kafka_topic=self.settings.KAFKA_RAW_TOPIC,
            spider_factory=self._create_spider,
        )

    @cached_property
    def ingest_silver_gold_uc(self) -> ProcessSilverGoldUseCase:
        return ProcessSilverGoldUseCase(pg_repo=self.listing_repo)

    @cached_property
    def store_bronze_uc(self) -> StoreBronzeUseCase:
        return StoreBronzeUseCase(bronze_repo=self.bronze_repo)

    @cached_property
    def listing_verifier(self) -> HttpListingVerifier:
        return HttpListingVerifier()

    @cached_property
    def apply_lifecycle_uc(self) -> ApplyLifecycleUseCase:
        return ApplyLifecycleUseCase(repo=self.lifecycle_repo, verifier=self.listing_verifier)

    @cached_property
    def sync_site_configs_uc(self) -> SyncSiteConfigsUseCase:
        return SyncSiteConfigsUseCase(self.config_repo)

    # ------------------------------------------------------------- workers
    def bronze_worker(
        self, *, batch_size: int = 50, run_once: bool = False
    ) -> RawEventConsumerService:
        st = self.settings
        return RawEventConsumerService(
            use_case=self.store_bronze_uc,
            consumer_factory=lambda: self.kafka_consumer(st.KAFKA_RAW_TOPIC, st.KAFKA_GROUP_BRONZE),
            dlq_publisher=self.publisher,
            dlq_topic=st.KAFKA_DLQ_TOPIC,
            group_id=st.KAFKA_GROUP_BRONZE,
            init_indexes=lambda: init_mongo_indexes(st.mongo_uri, st.MONGO_DB),
            batch_size=batch_size,
            run_once=run_once,
            heartbeat=Heartbeat("bronze", st.HEARTBEAT_DIR),
        )

    def silver_gold_worker(
        self, *, batch_size: int = 20, run_once: bool = False
    ) -> CleanEventProcessorService:
        st = self.settings
        return CleanEventProcessorService(
            use_case=self.ingest_silver_gold_uc,
            listing_repo=self.listing_repo,
            consumer_factory=lambda: self.kafka_consumer(
                st.KAFKA_RAW_TOPIC, st.KAFKA_GROUP_SILVER_GOLD
            ),
            dlq_publisher=self.publisher,
            dlq_topic=st.KAFKA_DLQ_TOPIC,
            group_id=st.KAFKA_GROUP_SILVER_GOLD,
            batch_size=batch_size,
            run_once=run_once,
            heartbeat=Heartbeat("silver_gold", st.HEARTBEAT_DIR),
        )

    def dlq_worker(
        self, *, batch_size: int = 50, run_once: bool = False
    ) -> DLQEventConsumerService:
        st = self.settings
        return DLQEventConsumerService(
            collection=self.mongo_client[st.MONGO_DB]["dlq_events"],
            consumer_factory=lambda: self.kafka_consumer(
                st.KAFKA_DLQ_TOPIC, st.KAFKA_GROUP_DLQ_WRITER
            ),
            group_id=st.KAFKA_GROUP_DLQ_WRITER,
            init_indexes=lambda: init_dlq_mongo_indexes(st.mongo_uri, st.MONGO_DB),
            batch_size=batch_size,
            run_once=run_once,
            heartbeat=Heartbeat("dlq", st.HEARTBEAT_DIR),
        )
