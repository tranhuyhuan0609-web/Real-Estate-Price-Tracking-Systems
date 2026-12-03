"""decide_run: when is a crawl due, and which kind? Pure, so every case is a plain test."""

from datetime import UTC, datetime, timedelta

from real_estate_price_tracking_systems.domain.entities import CrawlerConfig, RunMode
from real_estate_price_tracking_systems.domain.services import SiteRunState, decide_run
from tests.unit.spiders.test_generic_api_spider import make_config

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


def config(**overrides: object) -> CrawlerConfig:
    return make_config(**overrides)


def mode(cfg: CrawlerConfig, state: SiteRunState, now: datetime) -> RunMode | None:
    decision = decide_run(cfg, state, now)
    return decision.mode if decision else None


# --- interval feeds --------------------------------------------------------------------------


def test_an_interval_feed_runs_when_the_interval_has_elapsed() -> None:
    cfg = config(schedule_times=[], interval_seconds=300)

    assert mode(cfg, SiteRunState(), NOW) is RunMode.INCREMENTAL  # never ran
    assert mode(cfg, SiteRunState(last_run_at=NOW - timedelta(seconds=50)), NOW) is None
    assert (
        mode(cfg, SiteRunState(last_run_at=NOW - timedelta(seconds=300)), NOW)
        is RunMode.INCREMENTAL
    )
    assert (
        mode(cfg, SiteRunState(last_run_at=NOW - timedelta(seconds=400)), NOW)
        is RunMode.INCREMENTAL
    )


def test_nothing_runs_while_a_run_is_in_progress() -> None:
    cfg = config(schedule_times=[], interval_seconds=300)
    assert decide_run(cfg, SiteRunState(running=True), NOW) is None


def test_a_disabled_feed_never_runs() -> None:
    cfg = config(schedule_times=[], interval_seconds=300).model_copy(update={"enabled": False})
    assert decide_run(cfg, SiteRunState(), NOW) is None


# --- full sweeps -----------------------------------------------------------------------------


def test_a_full_sweep_is_due_within_the_grace_window_once_per_slot() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=None)
    slot = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)

    decision = decide_run(cfg, SiteRunState(), slot + timedelta(minutes=3))
    assert decision is not None and decision.mode is RunMode.FULL_SWEEP and decision.slot == slot

    swept = SiteRunState(last_full_sweep_at=slot + timedelta(minutes=1))
    assert decide_run(cfg, swept, slot + timedelta(minutes=3)) is None  # already served
    assert decide_run(cfg, SiteRunState(), slot + timedelta(minutes=20)) is None  # grace passed


def test_the_slot_itself_and_the_end_of_grace_are_inclusive() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=None)
    slot = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)
    assert mode(cfg, SiteRunState(), slot) is RunMode.FULL_SWEEP
    assert mode(cfg, SiteRunState(), slot + timedelta(minutes=15)) is RunMode.FULL_SWEEP
    assert mode(cfg, SiteRunState(), slot - timedelta(seconds=1)) is None


def test_a_sweep_before_the_slot_does_not_serve_it() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=None)
    slot = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)
    early = SiteRunState(last_full_sweep_at=slot - timedelta(hours=3))
    assert mode(cfg, early, slot + timedelta(minutes=2)) is RunMode.FULL_SWEEP


def test_each_daily_slot_is_served_separately() -> None:
    cfg = config(schedule_times=["05:00", "17:00"], interval_seconds=None)
    morning = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)
    state = SiteRunState(last_full_sweep_at=morning + timedelta(minutes=1))

    assert decide_run(cfg, state, morning + timedelta(minutes=5)) is None
    evening = decide_run(cfg, state, datetime(2026, 11, 4, 17, 4, tzinfo=UTC))
    assert evening is not None and evening.slot == datetime(2026, 11, 4, 17, 0, tzinfo=UTC)


def test_schedule_times_are_read_in_the_source_timezone() -> None:
    """05:00 in Asia/Ho_Chi_Minh is 22:00 UTC the day before, not 05:00 UTC."""
    cfg = config(schedule_times=["05:00"], interval_seconds=None).model_copy(
        update={"source_timezone": "Asia/Ho_Chi_Minh"}
    )

    local_slot = datetime(2026, 11, 3, 22, 2, tzinfo=UTC)
    decision = decide_run(cfg, SiteRunState(), local_slot)
    assert decision is not None and decision.slot == datetime(2026, 11, 3, 22, 0, tzinfo=UTC)
    assert decide_run(cfg, SiteRunState(), datetime(2026, 11, 4, 5, 2, tzinfo=UTC)) is None


def test_a_scheduler_restart_inside_the_grace_window_still_serves_the_slot() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=None)
    slot = datetime(2026, 11, 4, 5, 0, tzinfo=UTC)
    # the scheduler was down at 05:00 and comes back at 05:10; the last sweep was yesterday's
    state = SiteRunState(last_full_sweep_at=slot - timedelta(days=1))
    assert mode(cfg, state, slot + timedelta(minutes=10)) is RunMode.FULL_SWEEP


def test_the_grace_window_is_configurable() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=None)
    now = datetime(2026, 11, 4, 5, 40, tzinfo=UTC)
    assert decide_run(cfg, SiteRunState(), now) is None
    assert decide_run(cfg, SiteRunState(), now, grace=timedelta(hours=1)) is not None


def test_a_full_sweep_wins_over_a_due_incremental() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=300)
    now = datetime(2026, 11, 4, 5, 1, tzinfo=UTC)
    state = SiteRunState(last_run_at=now - timedelta(hours=1))
    assert mode(cfg, state, now) is RunMode.FULL_SWEEP


def test_a_feed_with_both_falls_back_to_incremental_between_slots() -> None:
    cfg = config(schedule_times=["05:00"], interval_seconds=300)
    state = SiteRunState(last_run_at=NOW - timedelta(minutes=10))
    assert mode(cfg, state, NOW) is RunMode.INCREMENTAL
