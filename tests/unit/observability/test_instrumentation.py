"""The consumers, scheduler and spiders really emit the metrics the alert rules are written on."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiokafka import TopicPartition
from parsel import Selector

from real_estate_price_tracking_systems.domain.entities import RunMode
from real_estate_price_tracking_systems.entrypoints.scheduler import CrawlerSchedulerService
from real_estate_price_tracking_systems.infrastructure.crawler.spiders import GenericHtmlSpider
from real_estate_price_tracking_systems.infrastructure.observability.metrics import (
    CONSUMER_LAG,
    CONSUMER_MESSAGES,
    CRAWL_LAST_ITEMS,
    CRAWL_RUNS,
    LIFECYCLE_EXPIRED,
    PARSE_ERRORS,
    Heartbeat,
    heartbeat_age,
)
from tests.fakes import FakePublisher
from tests.unit.consumers.test_consumers import FakeKafka, ListConsumer, msg
from tests.unit.spiders.test_generic_html_spider import make_config


def value(counter: Any, *labels: str) -> float:
    return float(counter.labels(*labels)._value.get())


# --- consumers -------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    from real_estate_price_tracking_systems.infrastructure.messaging import base_consumer

    async def instant(_: float) -> None: ...

    monkeypatch.setattr(base_consumer.asyncio, "sleep", instant)


async def test_consumer_outcomes_are_counted() -> None:
    before = {o: value(CONSUMER_MESSAGES, "test", o) for o in ("stored", "dlq", "retry")}
    kafka = FakeKafka([msg(0), msg(1, {"garbage": True}), msg(2), msg(3)])
    consumer = ListConsumer(kafka, FakePublisher())
    consumer.fail = {3: ConnectionError("db down")}  # a transient error: retried, not parked

    await consumer.run()

    assert value(CONSUMER_MESSAGES, "test", "stored") - before["stored"] == 2  # offsets 0 and 2
    assert value(CONSUMER_MESSAGES, "test", "dlq") - before["dlq"] == 1
    assert value(CONSUMER_MESSAGES, "test", "retry") - before["retry"] == 1


async def test_consumer_lag_is_exported_per_partition() -> None:
    class LaggingKafka(FakeKafka):
        def assignment(self) -> list[TopicPartition]:
            return [TopicPartition("raw", 0), TopicPartition("raw", 1)]

        def highwater(self, tp: TopicPartition) -> int | None:
            return 100 if tp.partition == 0 else None  # an unknown high watermark is skipped

        async def position(self, tp: TopicPartition) -> int:
            return 40

    consumer = ListConsumer(LaggingKafka(), FakePublisher())
    await consumer._record_lag(consumer._consumer_factory())

    assert CONSUMER_LAG.labels("test", "raw", "0")._value.get() == 60


async def test_a_lag_error_never_stops_the_consumer() -> None:
    class Broken(FakeKafka):
        def assignment(self) -> list[Any]:
            raise RuntimeError("no coordinator")

    kafka = Broken([msg(0)])
    consumer = ListConsumer(kafka, FakePublisher())

    await consumer.run()

    assert kafka.commits == 1


async def test_a_consumer_beats_even_when_idle(tmp_path: Path) -> None:
    consumer = ListConsumer(
        FakeKafka(), FakePublisher(), heartbeat=Heartbeat("c", str(tmp_path), 0)
    )
    await consumer.run()
    assert heartbeat_age("c", str(tmp_path)) is not None


# --- scheduler -------------------------------------------------------------------------------


class FakeLifecycle:
    def __init__(self, status: str = "completed", items: int = 7, expired: int = 2) -> None:
        self.status, self.items, self.expired = status, items, expired
        self.waited: list[str] = []

    async def get_run_details(self, run_id: str) -> dict[str, Any] | None:
        return {"status": self.status, "items_scraped": self.items}

    async def wait_for_ingestion(self, run_id: str) -> bool:
        self.waited.append(run_id)
        return True

    async def execute(self, run_id: str) -> dict[str, int]:
        return {"incremented": 0, "expired": self.expired}

    async def refresh_gold_views(self) -> None: ...


def scheduler(lifecycle: FakeLifecycle, crawl: Any) -> CrawlerSchedulerService:
    container = SimpleNamespace(
        crawl_site_uc=SimpleNamespace(execute=crawl),
        lifecycle_repo=lifecycle,
        apply_lifecycle_uc=lifecycle,
    )
    return CrawlerSchedulerService(container)  # type: ignore[arg-type]


async def test_a_completed_run_is_counted_ok_and_its_items_exported() -> None:
    async def crawl(site_id: str, run_mode: RunMode) -> str:
        return "run1"

    before = value(CRAWL_RUNS, "metrics_a", "incremental", "ok")
    await scheduler(FakeLifecycle(items=7), crawl)._execute_crawl("metrics_a", RunMode.INCREMENTAL)

    assert value(CRAWL_RUNS, "metrics_a", "incremental", "ok") - before == 1
    assert CRAWL_LAST_ITEMS.labels("metrics_a", "incremental")._value.get() == 7


async def test_a_failed_run_is_counted_failed() -> None:
    async def crawl(site_id: str, run_mode: RunMode) -> str:
        return "run1"

    before = value(CRAWL_RUNS, "metrics_b", "full_sweep", "failed")
    lifecycle = FakeLifecycle(status="failed", items=0)

    await scheduler(lifecycle, crawl)._execute_crawl("metrics_b", RunMode.FULL_SWEEP)

    assert value(CRAWL_RUNS, "metrics_b", "full_sweep", "failed") - before == 1
    assert CRAWL_LAST_ITEMS.labels("metrics_b", "full_sweep")._value.get() == 0


async def test_an_exception_is_counted_as_an_error_and_does_not_escape() -> None:
    async def crawl(site_id: str, run_mode: RunMode) -> str:
        raise RuntimeError("boom")

    before = value(CRAWL_RUNS, "metrics_c", "incremental", "error")
    svc = scheduler(FakeLifecycle(), crawl)

    await svc._execute_crawl("metrics_c", RunMode.INCREMENTAL)

    assert value(CRAWL_RUNS, "metrics_c", "incremental", "error") - before == 1
    assert "metrics_c" not in svc.active_crawls


async def test_expired_listings_are_counted_after_a_full_sweep() -> None:
    async def crawl(site_id: str, run_mode: RunMode) -> str:
        return "run1"

    before = value(LIFECYCLE_EXPIRED, "metrics_d")
    await scheduler(FakeLifecycle(expired=5), crawl)._execute_crawl("metrics_d", RunMode.FULL_SWEEP)

    assert value(LIFECYCLE_EXPIRED, "metrics_d") - before == 5


async def test_a_disabled_feed_is_not_reported_as_a_failure() -> None:
    async def crawl(site_id: str, run_mode: RunMode) -> str:
        return ""  # the use case returns "" for a disabled feed

    before = value(CRAWL_RUNS, "metrics_e", "incremental", "ok")
    await scheduler(FakeLifecycle(), crawl)._execute_crawl("metrics_e", RunMode.INCREMENTAL)
    assert value(CRAWL_RUNS, "metrics_e", "incremental", "ok") - before == 1


# --- spiders ---------------------------------------------------------------------------------


def test_selector_failures_are_exported() -> None:
    spider = GenericHtmlSpider(make_config())
    before = value(PARSE_ERRORS, "mogi", "selector")

    spider._extract_single_selector(Selector(text="<p>x</p>"), "//p[")  # invalid XPath

    assert value(PARSE_ERRORS, "mogi", "selector") - before == 1
