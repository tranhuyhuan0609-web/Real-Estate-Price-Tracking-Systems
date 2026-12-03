"""TelegramClient against httpx's MockTransport, and the CLI helpers that use it."""

import json
from typing import Any

import httpx
import pytest

from real_estate_price_tracking_systems.entrypoints import cli
from real_estate_price_tracking_systems.infrastructure.config import load_settings
from real_estate_price_tracking_systems.infrastructure.notifications.telegram import (
    TelegramClient,
    TelegramError,
)

TOKEN = "123456:SECRET-TOKEN"


def client(handler: Any) -> TelegramClient:
    return TelegramClient(TOKEN, transport=httpx.MockTransport(handler))


async def test_send_message_posts_to_the_bot_api() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {}})

    await client(handler).send_message("42", "hello")

    (request,) = seen
    assert request.url.path == f"/bot{TOKEN}/sendMessage"
    assert json.loads(request.content) == {
        "chat_id": "42",
        "text": "hello",
        "disable_web_page_preview": True,
    }


async def test_an_api_error_is_reported_without_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "chat not found"})

    with pytest.raises(TelegramError, match="chat not found") as err:
        await client(handler).send_message("42", "x")
    assert TOKEN not in str(err.value)


async def test_a_network_error_never_leaks_the_token_in_the_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(TelegramError) as err:
        await client(handler).send_message("42", "x")
    assert TOKEN not in str(err.value) and "ConnectError" in str(err.value)
    assert TOKEN not in repr(err.value.__cause__)  # raised `from None`: no chained URL either


async def test_a_non_json_response_is_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>bad gateway</html>")

    with pytest.raises(TelegramError, match="HTTP 502"):
        await client(handler).send_message("42", "x")


def test_an_empty_token_is_rejected_up_front() -> None:
    with pytest.raises(TelegramError, match="TELEGRAM_BOT_TOKEN is empty"):
        TelegramClient("")


async def test_recent_chats_are_deduplicated_newest_first_with_readable_names() -> None:
    updates = [
        {
            "message": {
                "chat": {"id": 1, "type": "private", "first_name": "An", "last_name": "Nguyễn"}
            }
        },
        {"channel_post": {"chat": {"id": 2, "type": "channel", "title": "Alerts"}}},
        {
            "message": {
                "chat": {"id": 1, "type": "private", "first_name": "An", "last_name": "Nguyễn"}
            }
        },
        {"my_chat_member": {"chat": {"id": 3, "type": "group", "username": "ops"}}},
        {"edited_message": {"text": "no chat key here"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": updates})

    chats = await client(handler).recent_chats()

    assert chats == [
        {"id": 3, "type": "group", "name": "ops"},
        {"id": 1, "type": "private", "name": "An Nguyễn"},
        {"id": 2, "type": "channel", "name": "Alerts"},
    ]


# --- CLI -------------------------------------------------------------------------------------


@pytest.fixture
def telegram_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")  # beats a real value in .env
    load_settings.cache_clear()


async def test_telegram_test_needs_a_chat_id(
    telegram_env: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.run_telegram_test("hi") == 1
    assert "TELEGRAM_CHAT_ID is empty" in capsys.readouterr().out


def test_the_cli_exposes_the_telegram_commands() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["telegram-chat-id"]).command == "telegram-chat-id"
    assert parser.parse_args(["telegram-test", "--message", "x"]).message == "x"
