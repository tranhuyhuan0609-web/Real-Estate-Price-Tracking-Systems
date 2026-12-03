from typing import Any, Protocol


class EventPublisher(Protocol):
    """Publishes events to a message bus (Kafka)."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def publish(self, topic: str, key: str, value: dict[str, Any]) -> None:
        """Send one event and wait until the broker has acknowledged it."""
        ...

    async def publish_batch(self, topic: str, events: list[tuple[str, dict[str, Any]]]) -> None:
        """Send ``(key, value)`` events and wait until every one is acknowledged.

        If any delivery fails the call raises, so the caller never believes lost events were sent.
        """
        ...
