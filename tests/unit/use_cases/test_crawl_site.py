"""CrawlSiteUseCase with in-memory fakes: streaming, run bookkeeping and the health gate."""

from typing import Any

import pytest

from real_estate_price_tracking_systems.application.use_cases.crawl_site import (
    BATCH_SIZE,
    CrawlSiteUseCase,
)
from real_estate_price_tracking_systems.domain.entities import RawEventMessage, RunMode
from tests.fakes import FakeConfigRepo, FakePublisher, FakeRunRepo, FakeSpider, make_item
from tests.unit.spiders.test_generic_api_spider import make_config

TOPIC = "Property_data.raw_events"


def items(n: int) -> list[tuple[Any, dict[str, Any]]]:
    return [(make_item(i), {"id": i}) for i in range(1, n + 1)]


class Setup:
    def __init__(self, enabled: bool = True) -> None:
        config = make_config().model_copy(update={"enabled": enabled})
        self.config_repo = FakeConfigRepo(config)
        self.runs = FakeRunRepo()
        self.publisher = FakePublisher()
        self.use_case = CrawlSiteUseCase(self.config_repo, self.runs, self.publisher, TOPIC)

    async def run(self, spider: FakeSpider, mode: RunMode = RunMode.INCREMENTAL) -> str:
        return await self.use_case.execute("demo", run_mode=mode, spider_override=spider)


@pytest.fixture
def s() -> Setup:
    return Setup()


# --- streaming -------------------------------------------------------------------------------


async def test_events_are_published_keyed_by_listing(s: Setup) -> None:
    await s.run(FakeSpider(items(3)))

    assert s.publisher.keys == ["meeyland_1", "meeyland_2", "meeyland_3"]
    ((topic, events),) = s.publisher.batches
    assert topic == TOPIC
    event = RawEventMessage.model_validate(events[0][1])
    assert (event.listing_key, event.site_id) == ("meeyland_1", "demo")
    assert event.raw_payload == {"id": 1} and event.parsed_data.details.title == "Nhà 1"


async def test_a_single_item_uses_publish_not_publish_batch(s: Setup) -> None:
    await s.run(FakeSpider(items(1)))
    assert len(s.publisher.singles) == 1 and not s.publisher.batches


async def test_items_are_flushed_in_batches(s: Setup) -> None:
    await s.run(FakeSpider(items(BATCH_SIZE * 2 + 3)))

    assert [len(events) for _, events in s.publisher.batches] == [BATCH_SIZE, BATCH_SIZE, 3]
    assert len(s.publisher.keys) == BATCH_SIZE * 2 + 3


async def test_events_carry_the_run_id(s: Setup) -> None:
    run_id = await s.run(FakeSpider(items(2)))

    assert run_id.startswith("demo_")
    ids = {
        RawEventMessage.model_validate(v).crawl_run_id
        for _, evs in s.publisher.batches
        for _, v in evs
    }
    assert ids == {run_id}


async def test_the_run_mode_reaches_the_spider(s: Setup) -> None:
    spider = FakeSpider(items(1))
    await s.run(spider, RunMode.FULL_SWEEP)
    assert spider.modes == [RunMode.FULL_SWEEP] and s.runs.only["run_mode"] == "full_sweep"


# --- run bookkeeping -------------------------------------------------------------------------


async def test_a_clean_crawl_completes_the_run(s: Setup) -> None:
    await s.run(FakeSpider(items(120), pages_crawled=6))

    run = s.runs.only
    assert (run["status"], run["error_message"]) == ("completed", None)
    assert (run["items_scraped"], run["pages_crawled"]) == (120, 6)
    assert s.config_repo.last_run_touched == ["demo"]


@pytest.mark.parametrize("count", [1, 49, 50, 51, 100, 137])
async def test_item_counter_is_exact_whatever_the_progress_granularity(
    s: Setup, count: int
) -> None:
    await s.run(FakeSpider(items(count)))
    assert s.runs.only["items_scraped"] == count


async def test_a_disabled_feed_is_not_crawled() -> None:
    s = Setup(enabled=False)
    spider = FakeSpider(items(1))

    assert await s.run(spider) == ""
    assert not s.runs.runs and not spider.modes and not s.publisher.keys


async def test_unknown_site_raises() -> None:
    s = Setup()
    with pytest.raises(Exception, match="nope"):
        await s.use_case.execute("nope", spider_override=FakeSpider([]))


async def test_no_spider_means_no_run_row(s: Setup) -> None:
    with pytest.raises(ValueError, match="No spider"):
        await s.use_case.execute("demo")
    assert not s.runs.runs  # a 'running' row would block the feed


async def test_spider_factory_is_used_when_no_override(s: Setup) -> None:
    spider = FakeSpider(items(2))
    uc = CrawlSiteUseCase(
        s.config_repo, s.runs, s.publisher, TOPIC, spider_factory=lambda c: spider
    )

    await uc.execute("demo")
    assert spider.modes == [RunMode.INCREMENTAL] and len(s.publisher.keys) == 2


async def test_stale_runs_are_aborted_before_a_new_one_starts(s: Setup) -> None:
    s.runs.stale_aborted = 2
    await s.run(FakeSpider(items(1)))
    assert s.runs.only["status"] == "completed"


async def test_failure_to_touch_last_run_does_not_fail_the_crawl(s: Setup) -> None:
    s.config_repo.fail_touch = True
    await s.run(FakeSpider(items(2)))
    assert s.runs.only["status"] == "completed"


# --- failures --------------------------------------------------------------------------------


async def test_a_spider_error_fails_the_run_and_propagates(s: Setup) -> None:
    spider = FakeSpider(items(2), raises=RuntimeError("selector exploded"))

    with pytest.raises(RuntimeError, match="selector exploded"):
        await s.run(spider)

    run = s.runs.only
    assert run["status"] == "failed" and "selector exploded" in run["error_message"]


async def test_a_kafka_failure_fails_the_run_instead_of_completing_it(s: Setup) -> None:
    s.publisher.fail_after_batches = 1
    with pytest.raises(ConnectionError):
        await s.run(FakeSpider(items(BATCH_SIZE * 2)))

    run = s.runs.only
    assert run["status"] == "failed" and "broker unreachable" in run["error_message"]
    assert not s.config_repo.last_run_touched  # a failed crawl is not a successful run


# --- the health gate -------------------------------------------------------------------------


async def test_aborted_full_sweep_is_marked_failed(s: Setup) -> None:
    await s.run(FakeSpider(items(3), aborted_reason="blocked", exhausted=False), RunMode.FULL_SWEEP)

    run = s.runs.only
    assert run["status"] == "failed" and "blocked" in run["error_message"]


async def test_page_capped_full_sweep_is_marked_failed(s: Setup) -> None:
    await s.run(FakeSpider(items(3), exhausted=False), RunMode.FULL_SWEEP)

    run = s.runs.only
    assert run["status"] == "failed" and "page limit" in run["error_message"]


async def test_empty_full_sweep_is_marked_failed(s: Setup) -> None:
    await s.run(FakeSpider([], exhausted=True), RunMode.FULL_SWEEP)

    run = s.runs.only
    assert run["status"] == "failed" and "0 items" in run["error_message"]


async def test_complete_full_sweep_is_completed(s: Setup) -> None:
    await s.run(FakeSpider(items(3), exhausted=True), RunMode.FULL_SWEEP)

    assert (s.runs.only["status"], s.runs.only["error_message"]) == ("completed", None)


async def test_incremental_stopping_at_its_budget_is_normal(s: Setup) -> None:
    """An incremental run is meant to stop early; it must not be recorded as a problem."""
    await s.run(FakeSpider(items(3), exhausted=False), RunMode.INCREMENTAL)

    assert (s.runs.only["status"], s.runs.only["error_message"]) == ("completed", None)


async def test_incremental_abort_is_completed_but_noted(s: Setup) -> None:
    await s.run(FakeSpider(items(3), aborted_reason="blocked", exhausted=False))

    run = s.runs.only
    assert run["status"] == "completed" and "blocked" in run["error_message"]


async def test_empty_incremental_is_completed_with_a_warning(s: Setup) -> None:
    await s.run(FakeSpider([], exhausted=True))

    run = s.runs.only
    assert run["status"] == "completed" and "0 items" in run["error_message"]
