import pytest
from pydantic import ValidationError

from real_estate_price_tracking_systems.infrastructure.config.settings import Settings


def settings(**overrides: object) -> Settings:
    base = {"POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d"}
    return Settings(**{**base, **overrides})  # type: ignore[arg-type]


def test_plaintext_is_the_local_default() -> None:
    kwargs = settings().kafka_client_kwargs()
    assert kwargs["security_protocol"] == "PLAINTEXT"
    assert "sasl_plain_password" not in kwargs and "ssl_context" not in kwargs


def test_ssl_adds_a_verifying_context() -> None:
    kwargs = settings(KAFKA_SECURITY_PROTOCOL="SSL").kafka_client_kwargs()
    assert kwargs["ssl_context"] is not None and "sasl_mechanism" not in kwargs


def test_sasl_ssl_passes_the_mechanism_and_credentials() -> None:
    kwargs = settings(
        KAFKA_SECURITY_PROTOCOL="SASL_SSL",
        KAFKA_SASL_MECHANISM="PLAIN",
        KAFKA_SASL_USERNAME="svc",
        KAFKA_SASL_PASSWORD="s3cret",
    ).kafka_client_kwargs()
    assert (kwargs["sasl_mechanism"], kwargs["sasl_plain_username"]) == ("PLAIN", "svc")
    assert kwargs["sasl_plain_password"] == "s3cret" and kwargs["ssl_context"] is not None


def test_sasl_plaintext_has_no_tls_context() -> None:
    kwargs = settings(
        KAFKA_SECURITY_PROTOCOL="SASL_PLAINTEXT", KAFKA_SASL_USERNAME="a", KAFKA_SASL_PASSWORD="b"
    ).kafka_client_kwargs()
    assert "ssl_context" not in kwargs and kwargs["sasl_mechanism"] == "SCRAM-SHA-512"


@pytest.mark.parametrize("protocol", ["SASL_SSL", "SASL_PLAINTEXT"])
def test_sasl_without_credentials_is_rejected(protocol: str) -> None:
    with pytest.raises(ValidationError, match="required for SASL"):
        settings(KAFKA_SECURITY_PROTOCOL=protocol)


def test_the_password_is_not_shown_in_the_settings_repr() -> None:
    s = settings(
        KAFKA_SECURITY_PROTOCOL="SASL_SSL", KAFKA_SASL_USERNAME="svc", KAFKA_SASL_PASSWORD="s3cret"
    )
    assert "s3cret" not in repr(s) and "s3cret" not in str(s.model_dump())


def test_an_unknown_protocol_is_rejected() -> None:
    with pytest.raises(ValidationError):
        settings(KAFKA_SECURITY_PROTOCOL="TELNET")
