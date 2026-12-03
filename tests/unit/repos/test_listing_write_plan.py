"""plan_write / advance_row: what one observation does to a listing, with no database."""

from datetime import UTC, datetime, timedelta
from typing import Any

from real_estate_price_tracking_systems.domain.entities import AdvertiserData, ParsedListingItem
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.listing_repo import (
    advance_row,
    plan_write,
)
from tests.fakes import make_item

T0 = datetime(2026, 11, 1, tzinfo=UTC)
DAY = timedelta(days=1)


def item(
    price: float | None = 3_000_000_000.0, phone: str | None = "0901234567"
) -> ParsedListingItem:
    return make_item(1, "mogi").model_copy(
        update={
            "current_price_vnd": price,
            "current_price_per_m2": price / 50 if price else None,
            "advertiser": AdvertiserData(advertiser_id="adv_new", phone=phone),
        }
    )


def row(
    price: float | None = 2_500_000_000.0, last: datetime = T0, advertiser: str | None = "adv_old"
) -> dict[str, Any]:
    return {
        "current_price_vnd": price,
        "current_price_per_m2": None,
        "price_status": "initial",
        "status": "active",
        "advertiser_id": advertiser,
        "first_seen_at": T0,
        "last_seen_at": last,
    }


def test_new_listing_with_a_price_records_initial_history() -> None:
    plan = plan_write(None, item(), T0, "adv_new")
    assert (plan.is_new, plan.stale, plan.price_status) == (True, False, "initial")
    assert plan.history is not None and plan.history["status"] == "initial"


def test_new_listing_without_a_price_is_contact_without_history() -> None:
    plan = plan_write(None, item(price=None), T0, "adv_new")
    assert plan.price_status == "contact" and plan.history is None


def test_price_drop_updates_the_price_and_writes_history() -> None:
    plan = plan_write(row(price=3_200_000_000.0), item(), T0 + DAY, "adv_new")
    assert plan.price_changed and plan.update_price and plan.price_status == "decreased"
    assert plan.history is not None and plan.history["diff"] < 0


def test_an_unchanged_price_writes_nothing() -> None:
    plan = plan_write(row(price=3_000_000_000.0), item(), T0 + DAY, "adv_new")
    assert not plan.price_changed and not plan.update_price and plan.history is None


def test_a_withdrawn_price_becomes_contact_without_history() -> None:
    plan = plan_write(row(), item(price=None), T0 + DAY, None)
    assert plan.price_changed and plan.price_status == "contact" and plan.price is None
    assert plan.history is None


def test_a_listing_that_never_had_a_price_gets_its_first_one_as_initial() -> None:
    plan = plan_write(row(price=None), item(), T0 + DAY, "adv_new")
    assert plan.price_changed and plan.price_status == "initial"


def test_an_older_event_is_stale_and_changes_nothing() -> None:
    plan = plan_write(row(last=T0 + 5 * DAY), item(), T0 + DAY, "adv_new")
    assert plan.stale and not plan.update_price and plan.history is None


def test_an_event_at_exactly_last_seen_is_not_stale() -> None:
    assert not plan_write(row(last=T0), item(), T0, "adv_new").stale


def test_an_event_without_a_time_is_never_stale() -> None:
    assert not plan_write(row(last=T0 + 5 * DAY), item(), None, "adv_new").stale


def test_the_known_advertiser_is_kept_when_the_phone_is_missing() -> None:
    assert plan_write(row(), item(phone=None), T0 + DAY, "adv_new").advertiser_id == "adv_old"
    assert plan_write(row(), item(), T0 + DAY, "adv_new").advertiser_id == "adv_new"
    assert (
        plan_write(row(advertiser=None), item(phone=None), T0 + DAY, "adv_new").advertiser_id
        == "adv_new"
    )


# --- advance_row -----------------------------------------------------------------------------


def test_advance_after_insert_describes_the_new_row() -> None:
    plan = plan_write(None, item(), T0, "adv_new")
    new = advance_row(None, plan, T0)
    assert new["current_price_vnd"] == 3_000_000_000.0 and new["price_status"] == "initial"
    assert (new["first_seen_at"], new["last_seen_at"], new["status"]) == (T0, T0, "active")


def test_advance_after_a_price_change_carries_the_new_price() -> None:
    old = row(price=3_200_000_000.0)
    plan = plan_write(old, item(), T0 + DAY, "adv_new")
    new = advance_row(old, plan, T0 + DAY)
    assert (new["current_price_vnd"], new["price_status"]) == (3_000_000_000.0, "decreased")
    assert new["last_seen_at"] == T0 + DAY


def test_a_second_observation_in_a_batch_sees_the_first_ones_price() -> None:
    first = plan_write(None, item(price=2_000_000_000.0), T0, "adv_new")
    after_first = advance_row(None, first, T0)
    second = plan_write(after_first, item(price=2_000_000_000.0), T0 + DAY, "adv_new")
    assert not second.price_changed  # the same price again is not a change


def test_advance_after_a_stale_event_only_widens_first_seen() -> None:
    current = row(last=T0 + 5 * DAY)
    plan = plan_write(current, item(), T0 - DAY, "adv_new")
    new = advance_row(current, plan, T0 - DAY)
    assert new["first_seen_at"] == T0 - DAY
    assert new["last_seen_at"] == T0 + 5 * DAY and new["current_price_vnd"] == 2_500_000_000.0


def test_advance_never_moves_last_seen_backwards() -> None:
    current = row(last=T0 + 5 * DAY)
    plan = plan_write(current, item(), None, "adv_new")
    assert advance_row(current, plan, T0 + DAY)["last_seen_at"] >= T0 + 5 * DAY
