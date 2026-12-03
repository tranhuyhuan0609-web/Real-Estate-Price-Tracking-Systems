"""The price-drop digest: once per drop, no flood on first run, retry after a failed send."""

import pytest

from real_estate_price_tracking_systems.application.ports import PriceDrop
from real_estate_price_tracking_systems.application.use_cases.notify_price_drops import (
    NotifyPriceDropsUseCase,
    format_drops,
)


def drop(key: str = "a", percent: float = -12.0, new: float = 4_400_000_000) -> PriceDrop:
    return PriceDrop(
        key, f"Nhà {key}", f"https://x/{key}", "Quận 1", "TP.HCM", 100.0, 5e9, new, percent
    )


class FakeRepo:
    def __init__(self, latest: int = 10, watermark: int | None = None) -> None:
        self.latest, self.watermark = latest, watermark
        self.drops: list[PriceDrop] = []
        self.queried: list[tuple[int, int, float]] = []

    async def get_watermark(self) -> int | None:
        return self.watermark

    async def set_watermark(self, history_id: int) -> None:
        self.watermark = history_id

    async def latest_history_id(self) -> int:
        return self.latest

    async def drops_between(
        self, after_id: int, up_to_id: int, min_percent: float, limit: int
    ) -> list[PriceDrop]:
        self.queried.append((after_id, up_to_id, min_percent))
        return self.drops


class FakeNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.fail = fail

    async def send(self, text: str) -> None:
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append(text)


async def test_the_first_run_only_records_where_reporting_starts() -> None:
    repo, notifier = FakeRepo(latest=500), FakeNotifier()
    repo.drops = [drop()]

    assert await NotifyPriceDropsUseCase(repo, notifier).execute() == 0

    assert repo.watermark == 500 and not notifier.sent and not repo.queried


async def test_new_drops_are_sent_once_and_the_position_moves() -> None:
    repo, notifier = FakeRepo(latest=20, watermark=10), FakeNotifier()
    repo.drops = [drop("a"), drop("b", -30.0)]
    uc = NotifyPriceDropsUseCase(repo, notifier, min_percent=15)

    assert await uc.execute() == 2
    assert await uc.execute() == 0  # nothing new since

    assert repo.queried == [(10, 20, 15)] and repo.watermark == 20
    assert len(notifier.sent) == 1 and "2 tin" in notifier.sent[0]


async def test_a_failed_send_is_retried_with_the_same_drops() -> None:
    repo, notifier = FakeRepo(latest=20, watermark=10), FakeNotifier(fail=True)
    repo.drops = [drop()]
    uc = NotifyPriceDropsUseCase(repo, notifier)

    with pytest.raises(RuntimeError):
        await uc.execute()
    assert repo.watermark == 10  # not advanced

    notifier.fail = False
    assert await uc.execute() == 1 and repo.watermark == 20


async def test_a_window_without_drops_sends_nothing_but_moves_on() -> None:
    repo, notifier = FakeRepo(latest=20, watermark=10), FakeNotifier()

    assert await NotifyPriceDropsUseCase(repo, notifier).execute() == 0

    assert not notifier.sent and repo.watermark == 20


def test_the_digest_lists_the_steepest_and_counts_the_rest() -> None:
    drops = [drop(str(i), -10.0 - i) for i in range(12)]

    text = format_drops(drops, shown=3)

    assert text.startswith("Giá giảm mạnh: 12 tin")
    assert text.count("https://x/") == 3 and "và 9 tin khác" in text
    assert "5 tỷ → 4,4 tỷ" in text and "100 m²" in text and "Quận 1, TP.HCM" in text
