"""SyncSiteConfigsUseCase and ApplyLifecycleUseCase with in-memory fakes."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from real_estate_price_tracking_systems.application.ports import ExpiryCandidate, Liveness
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
    """In-memory lifecycle steps. ``candidates`` are what the threshold query would return."""

    def __init__(self, run: dict[str, Any] | None = None) -> None:
        self.run = run
        self.progress: list[tuple[int, int] | None] = []
        self.recent_sweeps: list[int] = []
        self.candidates: list[ExpiryCandidate] = []
        self.incremented = 5
        self.calls: list[tuple[str, Any]] = []
        self.refreshed = 0

    async def get_run_progress(self, crawl_run_id: str) -> tuple[int, int] | None:
        return self.progress.pop(0) if len(self.progress) > 1 else self.progress[0]

    async def get_run_details(self, crawl_run_id: str) -> dict[str, Any] | None:
        return self.run

    async def get_recent_full_sweep_items(
        self, site_id: str, before: datetime, limit: int = 3
    ) -> list[int]:
        self.calls.append(("recent", (site_id, limit)))
        return self.recent_sweeps[:limit]

    async def increment_missing(self, site_id: str, started_at: datetime) -> int:
        self.calls.append(("increment", (site_id, started_at)))
        return self.incremented

    async def get_expiry_candidates(
        self, site_id: str, max_missing_count: int, limit: int
    ) -> list[ExpiryCandidate]:
        self.calls.append(("candidates", (site_id, max_missing_count, limit)))
        return self.candidates[:limit]

    async def mark_expired(self, listing_keys: list[str]) -> int:
        self.calls.append(("expired", listing_keys))
        return len(listing_keys)

    async def reset_missing(self, listing_keys: list[str]) -> int:
        self.calls.append(("reset", listing_keys))
        return len(listing_keys)

    async def mark_lifecycle_applied(self, crawl_run_id: str) -> None:
        self.calls.append(("applied", crawl_run_id))

    async def refresh_gold_views(self) -> None:
        self.refreshed += 1

    async def ensure_history_partitions(self, months_ahead: int = 2) -> int:
        return 0

    def called(self, name: str) -> list[Any]:
        return [args for call, args in self.calls if call == name]


class FakeVerifier:
    def __init__(self, verdicts: dict[str, Liveness]) -> None:
        self.verdicts = verdicts
        self.checked: list[str] = []

    async def check(self, url: str) -> Liveness:
        self.checked.append(url)
        return self.verdicts.get(url, Liveness.UNKNOWN)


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


def candidate(n: int) -> ExpiryCandidate:
    return ExpiryCandidate(f"mogi_{n}", f"https://mogi.vn/d/{n}")


def use_case(repo: FakeLifecycleRepo, verifier: FakeVerifier | None = None, **kwargs: Any) -> Any:
    return ApplyLifecycleUseCase(repo, verifier=verifier, verify_delay_sec=0, **kwargs)


async def test_without_a_verifier_the_threshold_alone_expires() -> None:
    repo = FakeLifecycleRepo(run())
    repo.candidates = [candidate(1), candidate(2)]

    stats = await use_case(repo).execute("r1")

    assert stats == {"incremented": 5, "expired": 2, "revived": 0, "unverified": 0}
    assert repo.called("expired") == [["mogi_1", "mogi_2"]]
    assert repo.called("applied") == ["r1"]
    assert repo.called("increment") == [("mogi", STARTED)]


async def test_the_missing_threshold_can_be_overridden() -> None:
    repo = FakeLifecycleRepo(run())
    await use_case(repo, default_max_missing_count=5).execute("r1")
    await use_case(repo).execute("r1", max_missing_count=2)
    assert [args[1] for args in repo.called("candidates")] == [5, 2]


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

    stats = await use_case(repo).execute("r1")

    assert stats == {"incremented": 0, "expired": 0, "revived": 0, "unverified": 0}
    assert not repo.calls  # nothing was counted, listed, expired or marked


async def test_an_unknown_run_is_skipped() -> None:
    repo = FakeLifecycleRepo(None)
    assert (await use_case(repo).execute("nope"))["expired"] == 0
    assert not repo.calls


async def test_refreshing_the_gold_views_is_delegated() -> None:
    repo = FakeLifecycleRepo()
    await use_case(repo).refresh_gold_views()
    assert repo.refreshed == 1


# --- verified expiry -------------------------------------------------------------------------


async def test_only_listings_proven_gone_expire_and_live_ones_start_over() -> None:
    repo = FakeLifecycleRepo(run())
    repo.candidates = [candidate(1), candidate(2), candidate(3), candidate(4)]
    verifier = FakeVerifier(
        {
            "https://mogi.vn/d/1": Liveness.GONE,
            "https://mogi.vn/d/2": Liveness.ALIVE,
            "https://mogi.vn/d/3": Liveness.UNKNOWN,  # a block: no verdict
            "https://mogi.vn/d/4": Liveness.GONE,
        }
    )

    stats = await use_case(repo, verifier).execute("r1")

    assert stats == {"incremented": 5, "expired": 2, "revived": 1, "unverified": 1}
    assert repo.called("expired") == [["mogi_1", "mogi_4"]]
    assert repo.called("reset") == [["mogi_2"]]  # mogi_3 is left for the next sweep


async def test_a_site_that_blocks_every_check_expires_nothing() -> None:
    repo = FakeLifecycleRepo(run())
    repo.candidates = [candidate(n) for n in range(1, 6)]

    stats = await use_case(repo, FakeVerifier({})).execute("r1")  # every answer is UNKNOWN

    assert (stats["expired"], stats["revived"], stats["unverified"]) == (0, 0, 5)
    assert repo.called("expired") == [[]]


async def test_the_number_of_checks_per_run_is_bounded() -> None:
    repo = FakeLifecycleRepo(run())
    repo.candidates = [candidate(n) for n in range(1, 50)]
    verifier = FakeVerifier({})

    await use_case(repo, verifier, max_verifications=10).execute("r1")

    assert len(verifier.checked) == 10
    assert repo.called("candidates")[0][2] == 10  # the limit is pushed into the query


async def test_checks_are_made_in_parallel_but_capped() -> None:
    running = peak = 0

    class Slow:
        async def check(self, url: str) -> Liveness:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return Liveness.GONE

    repo = FakeLifecycleRepo(run())
    repo.candidates = [candidate(n) for n in range(12)]

    await ApplyLifecycleUseCase(
        repo, verifier=Slow(), verify_concurrency=3, verify_delay_sec=0
    ).execute("r1")

    assert 1 < peak <= 3


# --- abnormally small sweeps -----------------------------------------------------------------


async def test_a_sweep_far_below_the_recent_median_is_skipped() -> None:
    repo = FakeLifecycleRepo(run(items_scraped=400))  # a blocked half-crawl
    repo.recent_sweeps = [1000, 1100, 950]
    repo.candidates = [candidate(1)]

    stats = await use_case(repo, FakeVerifier({"https://mogi.vn/d/1": Liveness.GONE})).execute("r1")

    assert stats["expired"] == 0 and "below 85%" in str(stats["skipped"])
    assert not repo.called("increment") and not repo.called("expired")  # not even counted
    assert not repo.called("applied")


@pytest.mark.parametrize("items", [850, 1000, 1500])
async def test_a_normal_sized_sweep_proceeds(items: int) -> None:
    repo = FakeLifecycleRepo(run(items_scraped=items))
    repo.recent_sweeps = [1000, 1000, 1000]

    stats = await use_case(repo).execute("r1")

    assert "skipped" not in stats and repo.called("increment")


async def test_with_too_little_history_nothing_is_called_abnormal() -> None:
    repo = FakeLifecycleRepo(run(items_scraped=10))
    repo.recent_sweeps = [1000]  # one earlier sweep is not a baseline

    assert "skipped" not in await use_case(repo).execute("r1")


async def test_the_ratio_and_history_window_are_configurable() -> None:
    repo = FakeLifecycleRepo(run(items_scraped=600))
    repo.recent_sweeps = [1000, 1000]

    assert "skipped" in await use_case(repo, min_sweep_ratio=0.9).execute("r1")
    assert "skipped" not in await use_case(repo, min_sweep_ratio=0.5).execute("r1")
    assert repo.called("recent")[0] == ("mogi", 3)
    await use_case(repo, history_sweeps=5).execute("r1")
    assert repo.called("recent")[-1] == ("mogi", 5)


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
