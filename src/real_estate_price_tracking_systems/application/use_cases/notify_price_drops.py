"""Report new steep price drops to the operator, once each."""

import logging

from real_estate_price_tracking_systems.application.ports.notifier import Notifier
from real_estate_price_tracking_systems.application.ports.price_drop_repository import (
    PriceDrop,
    PriceDropRepository,
)

logger = logging.getLogger(__name__)


def _vnd(value: float) -> str:
    if value >= 1e9:
        return f"{value / 1e9:.2f}".rstrip("0").rstrip(".").replace(".", ",") + " tỷ"
    return f"{value / 1e6:.0f} triệu"


def format_drops(drops: list[PriceDrop], shown: int) -> str:
    lines = [f"Giá giảm mạnh: {len(drops)} tin"]
    for d in drops[:shown]:
        place = ", ".join(p for p in (d.district, d.city) if p)
        area = f" | {d.area_m2:g} m²" if d.area_m2 else ""
        lines.append(
            f"\n{d.percent:.1f}%  {_vnd(d.old_price_vnd)} → {_vnd(d.new_price_vnd)}{area}"
            f"\n{(d.title or '')[:80]}\n{place}\n{d.url or ''}".rstrip()
        )
    if len(drops) > shown:
        lines.append(f"\n... và {len(drops) - shown} tin khác (xem dashboard).")
    return "\n".join(lines)


class NotifyPriceDropsUseCase:
    """Sends one digest of the price drops recorded since the last digest.

    The first run only records where reporting starts, so enabling the alert does not announce
    the whole history. The position moves forward only after the message was delivered: a failed
    send is retried with the same drops on the next call.
    """

    def __init__(
        self,
        repo: PriceDropRepository,
        notifier: Notifier,
        *,
        min_percent: float = 10.0,
        shown: int = 8,
        max_drops: int = 500,
    ) -> None:
        self.repo = repo
        self.notifier = notifier
        self.min_percent = min_percent
        self.shown = shown
        self.max_drops = max_drops

    async def execute(self) -> int:
        """Number of drops reported (0 when there was nothing new)."""
        latest = await self.repo.latest_history_id()
        watermark = await self.repo.get_watermark()
        if watermark is None:
            await self.repo.set_watermark(latest)
            logger.info("Price-drop alerts start after history id %d.", latest)
            return 0
        if latest <= watermark:
            return 0
        drops = await self.repo.drops_between(watermark, latest, self.min_percent, self.max_drops)
        if drops:
            await self.notifier.send(format_drops(drops, self.shown))
        await self.repo.set_watermark(latest)
        return len(drops)
