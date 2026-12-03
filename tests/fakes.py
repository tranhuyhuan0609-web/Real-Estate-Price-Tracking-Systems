"""In-memory fakes of the application ports, shared by the use-case tests."""

from collections.abc import AsyncIterator, Sequence
from typing import Any

from real_estate_price_tracking_systems.domain.entities import (
    Category,
    CrawlerConfig,
    CrawlRunStatus,
    ListingDetailsData,
    ParsedListingItem,
    PropertyType,
    RunMode,
)
from real_estate_price_tracking_systems.domain.exceptions import ConfigNotFoundError
from real_estate_price_tracking_systems.domain.services import SiteRunState


def make_item(n: int = 1, source: str = "meeyland") -> ParsedListingItem:
    return ParsedListingItem(
        listing_key=f"{source}_{n}",
        source=source,
        external_code=n,
        category=Category.SALE,
        property_type=PropertyType.HOUSE,
        current_price_vnd=1_000_000_000 + n,
        details=ListingDetailsData(url=f"https://{source}.com/{n}", title=f"Nhà {n}"),
    )


class FakeConfigRepo:
    def __init__(self, *configs: CrawlerConfig) -> None:
        self.configs = {c.site_id: c for c in configs}
        self.last_run_touched: list[str] = []
        self.fail_touch = False

    async def get_config(self, site_id: str) -> CrawlerConfig:
        if site_id not in self.configs:
            raise ConfigNotFoundError(site_id)
        return self.configs[site_id]

    async def get_enabled_configs(self) -> list[CrawlerConfig]:
        return [c for c in self.configs.values() if c.enabled]

    async def create_config(self, config: CrawlerConfig) -> None:
        self.configs[config.site_id] = config

    async def update_config(self, site_id: str, config: CrawlerConfig) -> None:
        self.configs[site_id] = config

    async def delete_config(self, site_id: str) -> None:
        del self.configs[site_id]

    async def update_last_run(self, site_id: str) -> None:
        if self.fail_touch:
            raise RuntimeError("db down")
        self.last_run_touched.append(site_id)


class FakeRunRepo:
    """Records the life of crawl runs the way the Postgres repository would store it."""

    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.stale_aborted = 0
        self.states: dict[str, SiteRunState] = {}

    async def create_run(
        self, crawl_run_id: str, site_id: str, run_mode: RunMode = RunMode.INCREMENTAL
    ) -> dict[str, Any]:
        self.runs[crawl_run_id] = {
            "site_id": site_id,
            "run_mode": RunMode(run_mode).value,
            "status": "running",
            "items_scraped": 0,
            "pages_crawled": 0,
            "error_message": None,
        }
        return self.runs[crawl_run_id]

    async def update_metrics(
        self, crawl_run_id: str, *, items_scraped: int = 0, pages_crawled: int = 0
    ) -> None:
        run = self.runs[crawl_run_id]
        run["items_scraped"] += items_scraped
        run["pages_crawled"] = max(run["pages_crawled"], pages_crawled)

    async def complete_run(
        self,
        crawl_run_id: str,
        status: CrawlRunStatus = CrawlRunStatus.COMPLETED,
        error_message: str | None = None,
    ) -> None:
        self.runs[crawl_run_id].update(
            status=CrawlRunStatus(status).value, error_message=error_message
        )

    async def abort_stale_runs(self, site_id: str, max_age_minutes: int = 60) -> int:
        return self.stale_aborted

    async def fail_interrupted_runs(self, max_age_minutes: int = 60) -> int:
        return 0

    async def get_schedule_states(self) -> dict[str, SiteRunState]:
        return dict(self.states)

    @property
    def only(self) -> dict[str, Any]:
        (run,) = self.runs.values()
        return run


class FakePublisher:
    def __init__(self) -> None:
        self.singles: list[tuple[str, str, dict[str, Any]]] = []
        self.batches: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = []
        self.fail_after_batches: int | None = None

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
        self.singles.append((topic, key, value))

    async def publish_batch(self, topic: str, events: list[tuple[str, dict[str, Any]]]) -> None:
        if self.fail_after_batches is not None and len(self.batches) >= self.fail_after_batches:
            raise ConnectionError("broker unreachable")
        self.batches.append((topic, events))

    @property
    def keys(self) -> list[str]:
        return [k for _, k, _ in self.singles] + [k for _, evs in self.batches for k, _ in evs]


class FakeSpider:
    """A spider that yields ``items`` and then reports how it ended."""

    def __init__(
        self,
        items: Sequence[tuple[Any, dict[str, Any]]],
        *,
        aborted_reason: str | None = None,
        exhausted: bool = True,
        pages_crawled: int = 1,
        raises: Exception | None = None,
    ) -> None:
        self._items = list(items)
        self.aborted_reason = aborted_reason
        self.exhausted = exhausted
        self.pages_crawled = pages_crawled
        self._raises = raises
        self.modes: list[RunMode] = []

    async def crawl(self, run_mode: RunMode = RunMode.INCREMENTAL) -> AsyncIterator[Any]:
        self.modes.append(run_mode)
        for pair in self._items:
            yield pair
        if self._raises is not None:
            raise self._raises
