from typing import Protocol

from real_estate_price_tracking_systems.domain.entities import RawEventMessage


class BronzeRepository(Protocol):
    """Bronze storage: the untouched portal payloads, one document per listing."""

    async def bulk_upsert_raw_events(self, events: list[RawEventMessage]) -> int:
        """Upsert a batch. Redelivered events must not create duplicates (idempotent)."""
        ...
