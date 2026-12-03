"""Port: deliver a short text message to the operator."""

from typing import Protocol


class Notifier(Protocol):
    async def send(self, text: str) -> None:
        """Deliver ``text``. Raises when it could not be delivered, so the caller can retry."""
        ...
