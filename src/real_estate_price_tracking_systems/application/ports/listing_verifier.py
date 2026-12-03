from enum import StrEnum
from typing import Protocol


class Liveness(StrEnum):
    ALIVE = "alive"  # the listing page is still there
    GONE = "gone"  # the site says it was removed, sold or expired
    UNKNOWN = "unknown"  # blocked, rate limited or unreachable: no evidence either way


class ListingVerifier(Protocol):
    """Asks the source site whether a listing still exists."""

    async def check(self, url: str) -> Liveness:
        """Never raises: a failure to find out is ``UNKNOWN``, which must not expire anything."""
        ...
