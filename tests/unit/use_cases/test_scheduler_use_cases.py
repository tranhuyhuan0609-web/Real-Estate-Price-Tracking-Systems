"""SyncSiteConfigsUseCase and ApplyLifecycleUseCase with in-memory fakes."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from real_estate_price_tracking_systems.application.use_cases import apply_lifecycle
from real_estate_price_tracking_systems.application.use_cases.apply_lifecycle import (
    ApplyLifecycleUseCase,
)
from real_estate_price_tracking_systems.application.use_cases.sync_site_configs import (
    SyncSiteConfigsUseCase,
)
from tests.fakes import FakeConfigRepo
from tests.unit.spiders.test_generic_api_spider import make_config

# --- sync ------------------------------------------------------------------------------------


async def test_sync_creates_updates_and_leaves_the_rest() -> None:
    kept = make_config(site_id="kept")
    changed_old = make_config(site_id="changed")
    gone = make_config(site_id="gone")
    repo = FakeConfigRepo(kept, changed_old, gone)

    changed_new = changed_old.model_copy(update={"name": "Renamed"})
    fresh = make_config(site_id="fresh")
    report = await SyncSiteConfigsUseCase(repo).execute([kept, changed_new, fresh])

    assert (report.created, report.updated, report.unchanged) == (["fresh"], ["changed"], ["kept"])
    assert report.changed
    assert repo.configs["changed"].name == "Renamed" and "fresh" in repo.configs
    assert "gone" in repo.configs  # a feed missing from the files is never deleted


async def test_sync_dry_run_reports_but_writes_nothing() -> None:
    repo = FakeConfigRepo(make_config(site_id="a"))
    renamed = make_config(site_id="a").model_copy(update={"name": "New"})

    report = await SyncSiteConfigsUseCase(repo).execute(
        [renamed, make_config(site_id="b")], dry_run=True
    )

    assert (report.created, report.updated) == (["b"], ["a"])
    assert repo.configs["a"].name == "Demo" and "b" not in repo.configs


async def test_sync_of_identical_configs_changes_nothing() -> None:
    cfg = make_config(site_id="a")
    report = await SyncSiteConfigsUseCase(FakeConfigRepo(cfg)).execute([cfg])
    assert not report.changed and report.unchanged == ["a"]


# --- lifecycle -------------------------------------------------------------------------------

STARTED = datetime(2026, 11, 4, tzinfo=UTC)


class FakeLifecycleRepo:
    def __init__(self, run: dict[str, Any] | None = None) -> None:
        self.run = run
        self.applied: list[dict[str, Any]] = []
        self.progress: list[tuple[int, int] | None] = []
        self.refreshed = 0

    async def get_run_progress(self, crawl_run_id: str) -> tuple[int, int] | None:
        return self.progress.pop(0) if len(self.progress) > 1 else self.progress[0]

    async def get_run_details(self, crawl_run_id: str) -> dict[str, Any] | None:
        return self.run

    async def apply_lifecycle_transaction(
        self, site_id: str, started_at: datetime, crawl_run_id: str, max_missing_count: int = 3
    ) -> dict[str, int]:
        self.applied.append(
            {"site": site_id, "started": started_at, "run": crawl_run_id, "max": max_missing_count}
        )
        return {"incremented": 5, "expired": 2}

    async def refresh_gold_views(self) -> None:
        self.refreshed += 1

    async def ensure_history_partitions(self, months_ahead: int = 2) -> int:
        return 0


def run(**overrides: Any) -> dict[str, Any]:
    return {
        "crawl_run_id": "r1",
        "site_id": "mogi",
        "run_mode": "full_sweep",
        "status": "completed",
        "started_at": STARTED,
        "items_scraped": 120,
        **overrides,
    }


async def test_a_completed_full_sweep_expires_listings() -> None:
    repo = FakeLifecycleRepo(run())

    stats = await ApplyLifecycleUseCase(repo).execute("r1")

    assert stats == {"incremented": 5, "expired": 2}
    assert repo.applied == [{"site": "mogi", "started": STARTED, "run": "r1", "max": 3}]


async def test_the_missing_threshold_can_be_overridden() -> None:
    repo = FakeLifecycleRepo(run())
    await ApplyLifecycleUseCase(repo, default_max_missing_count=5).execute("r1")
    await ApplyLifecycleUseCase(repo).execute("r1", max_missing_count=2)
    assert [a["max"] for a in repo.applied] == [5, 2]


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "failed"},  # the health gate marked it untrustworthy
        {"status": "running"},
        {"run_mode": "incremental"},  # sees only the newest pages
        {"items_scraped": 0},  # saw nothing: expiring everything would be absurd
    ],
)
async def test_runs_that_must_not_expire_listings_are_skipped(overrides: dict[str, Any]) -> None:
    repo = FakeLifecycleRepo(run(**overrides))

    stats = await ApplyLifecycleUseCase(repo).execute("r1")

    assert stats == {"incremented": 0, "expired": 0} and not repo.applied


async def test_an_unknown_run_is_skipped() -> None:
    repo = FakeLifecycleRepo(None)
    assert await ApplyLifecycleUseCase(repo).execute("nope") == {"incremented": 0, "expired": 0}
    assert not repo.applied


async def test_refreshing_the_gold_views_is_delegated() -> None:
    repo = FakeLifecycleRepo()
    await ApplyLifecycleUseCase(repo).refresh_gold_views()
    assert repo.refreshed == 1


# --- waiting for ingestion -------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def tiny(_: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(apply_lifecycle.asyncio, "sleep", tiny)


async def wait(progress: list[tuple[int, int] | None], **kwargs: Any) -> bool:
    repo = FakeLifecycleRepo()
    repo.progress = progress
    return await ApplyLifecycleUseCase(repo).wait_for_ingestion(
        "r1", poll_sec=0, **{"timeout_sec": 5.0, "idle_sec": 5.0, **kwargs}
    )


async def test_waiting_ends_when_ingestion_caught_up() -> None:
    assert await wait([(100, 10), (100, 60), (100, 100)]) is True


async def test_waiting_accepts_the_minimum_ratio() -> None:
    assert await wait([(100, 95)], min_ratio=0.95) is True
    assert await wait([(100, 94)], min_ratio=0.95, timeout_sec=0.05, idle_sec=0.02) is False


async def test_a_run_that_scraped_nothing_needs_no_waiting() -> None:
    assert await wait([(0, 0)]) is True


async def test_an_unknown_run_does_not_wait() -> None:
    assert await wait([None]) is False


async def test_a_stalled_ingestion_gives_up() -> None:
    assert await wait([(100, 10)], idle_sec=0.05, timeout_sec=5.0) is False


async def test_a_never_finishing_ingestion_times_out() -> None:
    state = {"n": 0}

    class Creeping(FakeLifecycleRepo):
        async def get_run_progress(self, crawl_run_id: str) -> tuple[int, int] | None:
            state["n"] += 1
            return (1_000_000, state["n"])  # always progressing, never done

    result = await ApplyLifecycleUseCase(Creeping()).wait_for_ingestion(
        "r1", timeout_sec=0.05, idle_sec=5.0, poll_sec=0
    )
    assert result is False
