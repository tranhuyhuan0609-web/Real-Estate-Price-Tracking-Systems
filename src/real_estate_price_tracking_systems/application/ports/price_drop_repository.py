"""Port: price drops not yet reported, and how far reporting got."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class PriceDrop:
    listing_key: str
    title: str | None
    url: str | None
    district: str | None
    city: str | None
    area_m2: float | None
    old_price_vnd: float
    new_price_vnd: float
    percent: float  # negative


class PriceDropRepository(Protocol):
    async def get_watermark(self) -> int | None:
        """The last price-history id already reported; None before the first run."""
        ...

    async def set_watermark(self, history_id: int) -> None: ...

    async def latest_history_id(self) -> int:
        """The newest price-history id (0 when there is none)."""
        ...

    async def drops_between(
        self, after_id: int, up_to_id: int, min_percent: float, limit: int
    ) -> list[PriceDrop]:
        """Drops of at least ``min_percent`` with ``after_id < history_id <= up_to_id``, on listings
        that are still active, steepest first."""
        ...
