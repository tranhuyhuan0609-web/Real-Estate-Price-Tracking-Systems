from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class ExpiryCandidate:
    """An active listing that reached the missing threshold and may be gone."""

    listing_key: str
    url: str


class LifecycleRepository(Protocol):
    """Run progress, listing expiry and the Gold views."""

    async def get_run_progress(self, crawl_run_id: str) -> tuple[int, int] | None:
        """``(items_scraped, items_processed)``, or None for an unknown run."""
        ...

    async def get_run_details(self, crawl_run_id: str) -> dict[str, Any] | None: ...

    async def apply_lifecycle_transaction(
        self,
        site_id: str,
        started_at: datetime,
        crawl_run_id: str,
        max_missing_count: int = 3,
    ) -> dict[str, int]:
        """Expire listings of this feed that a complete sweep no longer saw."""
        ...

    async def get_recent_full_sweep_items(
        self, site_id: str, before: datetime, limit: int = 3
    ) -> list[int]:
        """``items_scraped`` of the feed's latest completed full sweeps started before ``before``."""
        ...

    async def increment_missing(self, site_id: str, started_at: datetime) -> int:
        """Add 1 to ``missing_count`` of this feed's active listings nothing has seen since
        ``started_at``; returns how many."""
        ...

    async def get_expiry_candidates(
        self, site_id: str, max_missing_count: int, limit: int
    ) -> list[ExpiryCandidate]:
        """This feed's active listings with ``missing_count >= max_missing_count``, most missing
        first, at most ``limit``."""
        ...

    async def mark_expired(self, listing_keys: list[str]) -> int:
        """Expire these listings; returns how many were active."""
        ...

    async def reset_missing(self, listing_keys: list[str]) -> int:
        """Set ``missing_count`` back to 0 (the listing was verified to be alive)."""
        ...

    async def mark_lifecycle_applied(self, crawl_run_id: str) -> None: ...

    async def refresh_gold_views(self) -> None: ...

    async def ensure_history_partitions(self, months_ahead: int = 2) -> int:
        """Create upcoming monthly price-history partitions; returns how many were created."""
        ...
