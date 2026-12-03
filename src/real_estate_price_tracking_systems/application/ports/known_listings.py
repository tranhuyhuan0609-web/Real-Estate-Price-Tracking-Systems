"""Port: which listings are already stored, so a crawl can skip re-fetching their pages."""

from typing import Protocol


class KnownListings(Protocol):
    """Looks up stored listings by key."""

    async def unchanged(self, prices: dict[str, float | None]) -> set[str]:
        """Keys of the given ``{listing_key: price_vnd}`` that are stored active with that price."""
        ...
