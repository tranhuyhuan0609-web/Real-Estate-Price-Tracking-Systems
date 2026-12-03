"""Process-wide settings: logging and alert delivery."""

from typing import Literal

from pydantic import Field, SecretStr

from real_estate_price_tracking_systems.infrastructure.config.base import BaseSubSettings


class AppSettings(BaseSubSettings):
    CRAWLER_LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Prometheus /metrics port of each process; 0 disables the endpoint.
    METRICS_PORT: int = Field(default=0, ge=0, le=65535)
    # Directory of the liveness heartbeat files read by the healthcheck entrypoint.
    HEARTBEAT_DIR: str = "/tmp"
    # Where the backup services write dumps; the scheduler exports their age. "" = off.
    BACKUP_DIR: str = ""

    # Telegram alerts. Empty means alerts are not delivered. The token is a secret: it grants
    # full control of the bot.
    TELEGRAM_BOT_TOKEN: SecretStr = SecretStr("")
    TELEGRAM_CHAT_ID: str = ""
