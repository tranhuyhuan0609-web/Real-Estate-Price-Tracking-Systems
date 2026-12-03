"""Crawl one site: track the run in ``crawl_runs`` and stream its listings to Kafka."""

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from real_estate_price_tracking_systems.application.ports import (
    ConfigRepository,
    CrawlRunRepository,
    EventPublisher,
    Spider,
)
from real_estate_price_tracking_systems.domain.entities import (
    CrawlerConfig,
    CrawlRunStatus,
    RawEventMessage,
    RunMode,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 20  # events per Kafka publish
METRICS_EVERY = 50  # items between progress updates on the crawl run

Event = tuple[str, dict[str, Any]]  # (listing key, JSON-ready RawEventMessage)


class CrawlSiteUseCase:
    """Runs one crawl of one feed: opens a run, streams events to Kafka, closes the run."""

    def __init__(
        self,
        config_repo: ConfigRepository,
        crawl_run_repo: CrawlRunRepository,
        event_publisher: EventPublisher,
        kafka_topic: str = "Property_data.raw_events",
        spider_factory: Callable[[CrawlerConfig], Spider] | None = None,
    ) -> None:
        self.config_repo = config_repo
        self.crawl_run_repo = crawl_run_repo
        self.event_publisher = event_publisher
        self.kafka_topic = kafka_topic
        self.spider_factory = spider_factory

    async def execute(
        self,
        site_id: str,
        run_mode: RunMode = RunMode.INCREMENTAL,
        spider_override: Spider | None = None,
    ) -> str:
        """Crawl ``site_id`` and return the ``crawl_run_id`` ("" when the feed is disabled).

        Raises whatever the spider or Kafka raised, after marking the run ``failed``.
        """
        config = await self.config_repo.get_config(site_id)
        if not config.enabled:
            logger.info("Crawler for site '%s' is disabled. Skipping execution.", site_id)
            return ""
        run_mode = RunMode(run_mode)
        # Resolved before the run row exists, so a misconfigured call cannot leave a 'running' row.
        spider = self._spider_for(config, spider_override)

        crawl_run_id = (
            f"{site_id}_{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
        )
        stale = await self.crawl_run_repo.abort_stale_runs(site_id=site_id, max_age_minutes=60)
        if stale:
            logger.warning("Aborted %d stale running crawl sessions for site '%s'", stale, site_id)

        await self.crawl_run_repo.create_run(crawl_run_id, site_id, run_mode)
        logger.info("Started crawl run '%s' for '%s' (mode: %s)", crawl_run_id, site_id, run_mode)

        try:
            items_count = await self._stream(spider, site_id, crawl_run_id, run_mode)
            await self.crawl_run_repo.update_metrics(
                crawl_run_id, items_scraped=0, pages_crawled=spider.pages_crawled
            )
            await self._complete(crawl_run_id, site_id, spider, run_mode, items_count)
            await self._touch_last_run(site_id)
        except Exception as exc:
            logger.error("Crawl run '%s' failed: %s", crawl_run_id, exc, exc_info=True)
            await self.crawl_run_repo.complete_run(
                crawl_run_id, CrawlRunStatus.FAILED, error_message=str(exc)
            )
            raise

        logger.info("Completed crawl run '%s' with %d items.", crawl_run_id, items_count)
        return crawl_run_id

    def _spider_for(self, config: CrawlerConfig, override: Spider | None) -> Spider:
        if override is not None:
            return override
        if self.spider_factory is not None:
            return self.spider_factory(config)
        raise ValueError(f"No spider or spider_factory provided for site '{config.site_id}'.")

    async def _stream(
        self, spider: Spider, site_id: str, crawl_run_id: str, run_mode: RunMode
    ) -> int:
        """Publish the spider's items in batches; returns how many items it produced."""
        batch: list[Event] = []
        items_count = reported = 0
        async for parsed_item, raw_payload in spider.crawl(run_mode):
            event = RawEventMessage(
                listing_key=parsed_item.listing_key,
                site_id=site_id,
                crawl_run_id=crawl_run_id,
                scraped_at=datetime.now(UTC),
                parsed_data=parsed_item,
                raw_payload=raw_payload,
            )
            batch.append((parsed_item.listing_key, event.model_dump(mode="json")))
            items_count += 1

            if len(batch) >= BATCH_SIZE:
                await self._flush(batch)
            if items_count % METRICS_EVERY == 0:
                await self.crawl_run_repo.update_metrics(
                    crawl_run_id, items_scraped=items_count - reported
                )
                reported = items_count

        await self._flush(batch)
        if items_count > reported:
            await self.crawl_run_repo.update_metrics(
                crawl_run_id, items_scraped=items_count - reported
            )
        return items_count

    async def _flush(self, batch: list[Event]) -> None:
        if not batch:
            return
        if len(batch) == 1:
            key, value = batch[0]
            await self.event_publisher.publish(topic=self.kafka_topic, key=key, value=value)
        else:
            await self.event_publisher.publish_batch(topic=self.kafka_topic, events=list(batch))
        batch.clear()

    async def _complete(
        self, crawl_run_id: str, site_id: str, spider: Spider, run_mode: RunMode, items_count: int
    ) -> None:
        """Close the run, applying the health gate.

        Lifecycle expires listings that a full sweep did not see. A sweep that was blocked,
        errored half-way or stopped at the page cap has not seen everything, so it must not count
        as complete: it is marked ``failed`` and lifecycle skips it. An incremental run is never
        failed for this (it is meant to stop early), but a real problem is still recorded.
        """
        is_full_sweep = run_mode is RunMode.FULL_SWEEP
        problem: str | None = None
        if spider.aborted_reason:
            problem = f"Crawl aborted: {spider.aborted_reason}"
        elif not spider.exhausted and is_full_sweep:
            problem = "Crawl stopped at the page limit before reaching the end of listings."
        if items_count == 0:
            problem = (
                f"Warning: 0 items scraped for site '{site_id}'. "
                "Possible layout change or bot block."
            )

        if problem is None:
            await self.crawl_run_repo.complete_run(crawl_run_id, CrawlRunStatus.COMPLETED)
            return
        logger.warning("Crawl run '%s' for site '%s': %s", crawl_run_id, site_id, problem)
        status = CrawlRunStatus.FAILED if is_full_sweep else CrawlRunStatus.COMPLETED
        await self.crawl_run_repo.complete_run(crawl_run_id, status, error_message=problem)

    async def _touch_last_run(self, site_id: str) -> None:
        """Best effort: a failure here must not fail a crawl that already published its events."""
        try:
            await self.config_repo.update_last_run(site_id)
        except Exception as exc:
            logger.warning("Could not update last_run_at for site '%s': %s", site_id, exc)
