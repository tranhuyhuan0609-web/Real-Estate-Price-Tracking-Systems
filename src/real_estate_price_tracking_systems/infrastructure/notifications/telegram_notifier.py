"""A :class:`Notifier` that sends to one Telegram chat."""

from real_estate_price_tracking_systems.application.ports.notifier import Notifier
from real_estate_price_tracking_systems.infrastructure.notifications.telegram import (
    TelegramClient,
)


class TelegramNotifier(Notifier):
    def __init__(self, client: TelegramClient, chat_id: str) -> None:
        self.client = client
        self.chat_id = chat_id

    async def send(self, text: str) -> None:
        await self.client.send_message(self.chat_id, text)
