"""Kafka connection, topic and consumer-group settings."""

from typing import Any, Literal, Self

from pydantic import Field, SecretStr, model_validator

from real_estate_price_tracking_systems.infrastructure.config.base import BaseSubSettings


class KafkaSettings(BaseSubSettings):
    """Defaults match docker compose and docs/naming.md.

    One consumer group per pipeline stage: each stage must receive every event, so two stages
    sharing a group would split the topic between them (validated in Settings).
    """

    KAFKA_BOOTSTRAP_SERVERS: str = Field(default="127.0.0.1:17100", min_length=1)
    KAFKA_RAW_TOPIC: str = Field(default="Property_data.raw_events", min_length=1)
    KAFKA_DLQ_TOPIC: str = Field(default="Property_data.dlq_events", min_length=1)

    KAFKA_GROUP_BRONZE: str = Field(default="bds_bronze_mongo_groups", min_length=1)
    KAFKA_GROUP_SILVER_GOLD: str = Field(default="bds_silver_gold_pg_groups", min_length=1)
    KAFKA_GROUP_DLQ_WRITER: str = Field(default="bds_dlq_writer_groups", min_length=1)

    # Transport security. PLAINTEXT is only acceptable on a private network (local compose).
    KAFKA_SECURITY_PROTOCOL: Literal["PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"] = "PLAINTEXT"
    KAFKA_SASL_MECHANISM: Literal["PLAIN", "SCRAM-SHA-256", "SCRAM-SHA-512"] = "SCRAM-SHA-512"
    KAFKA_SASL_USERNAME: str = ""
    KAFKA_SASL_PASSWORD: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def _sasl_needs_credentials(self) -> Self:
        if self.KAFKA_SECURITY_PROTOCOL.startswith("SASL") and not (
            self.KAFKA_SASL_USERNAME and self.KAFKA_SASL_PASSWORD.get_secret_value()
        ):
            raise ValueError("KAFKA_SASL_USERNAME and KAFKA_SASL_PASSWORD are required for SASL.")
        return self

    def kafka_client_kwargs(self) -> dict[str, Any]:
        """Connection kwargs shared by every aiokafka producer, consumer and admin client."""
        kwargs: dict[str, Any] = {
            "bootstrap_servers": self.KAFKA_BOOTSTRAP_SERVERS,
            "security_protocol": self.KAFKA_SECURITY_PROTOCOL,
        }
        if self.KAFKA_SECURITY_PROTOCOL in ("SSL", "SASL_SSL"):
            from aiokafka.helpers import create_ssl_context

            kwargs["ssl_context"] = create_ssl_context()  # verifies the broker with system CAs
        if self.KAFKA_SECURITY_PROTOCOL.startswith("SASL"):
            kwargs.update(
                sasl_mechanism=self.KAFKA_SASL_MECHANISM,
                sasl_plain_username=self.KAFKA_SASL_USERNAME,
                sasl_plain_password=self.KAFKA_SASL_PASSWORD.get_secret_value(),
            )
        return kwargs
