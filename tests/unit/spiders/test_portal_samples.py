"""nhatot (public JSON gateway) and muaban (JSON embedded in the page): production YAML, real samples."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from real_estate_price_tracking_systems.infrastructure.config import load_site_config
from real_estate_price_tracking_systems.infrastructure.crawler.spiders import (
    GenericApiSpider,
    GenericHtmlSpider,
)
from tests.unit.spiders.conftest import Handler

ROOT = Path(__file__).resolve().parents[3]
SITES = ROOT / "configs" / "sites"
FIXTURES = ROOT / "tests" / "fixtures"


def fast(site_id: str) -> Any:
    """The production config with the politeness delay shortened so the test does not sleep."""
    config = load_site_config(SITES / f"{site_id}.yaml")
    limits = config.rate_limit.model_copy(update={"download_delay_sec": 0.001})
    return config.model_copy(update={"rate_limit": limits})


# --- nhatot ----------------------------------------------------------------------------------


def nhatot_pages() -> Handler:
    sample = json.loads((FIXTURES / "api" / "nhatot_ads.json").read_text(encoding="utf-8"))
    served: list[int] = []

    def handler(request: httpx.Request, proxy: str | None) -> httpx.Response:
        offset = int(request.url.params["o"])
        served.append(offset)
        return httpx.Response(200, json=sample if offset == 0 else {"ads": []})

    return handler


async def test_nhatot_listings_carry_ward_and_coordinates(
    serve: Callable[[Handler], None],
) -> None:
    serve(nhatot_pages())
    spider = GenericApiSpider(fast("nhatot"), retry_backoff_sec=0.001)

    items = [item async for item, _ in spider.crawl()]

    assert len(items) == 3 and spider.exhausted and spider.aborted_reason is None
    first = items[0]
    assert first.listing_key == "nhatot_135996699"  # the portal's id space
    assert (first.current_price_vnd, first.area_m2) == (31_500_000_000, 121.0)
    assert first.details.url == "https://www.nhatot.com/135996699.htm"  # from url_template
    d = first.details
    assert (d.city_name, d.district_name, d.ward_name) == (
        "Thành phố Hồ Chí Minh",
        "Quận 10",
        "Phường 12",
    )
    assert (d.lat, d.lng) == (10.772219, 106.67239)  # the API gives real coordinates
    assert first.advertiser is not None and first.advertiser.name == "Nguyễn Văn A"


async def test_nhatot_paginates_by_offset(serve: Callable[[Handler], None]) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request, proxy: str | None) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ads": []})

    serve(handler)
    await anext(GenericApiSpider(fast("nhatot")).crawl(), None)

    params = dict(seen[0].url.params)
    assert (params["o"], params["limit"], params["region_v2"], params["cg"]) == (
        "0",
        "20",
        "13000",
        "1000",
    )


def test_the_hanoi_feed_shares_the_nhatot_listing_ids() -> None:
    hanoi = load_site_config(SITES / "nhatot_hn.yaml")
    assert (hanoi.site_id, hanoi.portal_id) == ("nhatot_hn", "nhatot")


# --- muaban ----------------------------------------------------------------------------------


async def test_muaban_cards_are_read_from_the_embedded_json(
    serve: Callable[[Handler], None],
) -> None:
    page = (FIXTURES / "html" / "muaban_list.html").read_text(encoding="utf-8")
    empty = "<html><body></body></html>"

    def handler(request: httpx.Request, proxy: str | None) -> httpx.Response:
        if request.url.path == "/bat-dong-san/ban-nha-dat-chung-cu":
            return httpx.Response(200, text=page if request.url.params["page"] == "1" else empty)
        return httpx.Response(404)  # detail pages: the list data must be enough

    serve(handler)
    spider = GenericHtmlSpider(fast("muaban"), retry_backoff_sec=0.001)

    items = [item async for item, _ in spider.crawl()]

    assert len(items) == 3 and spider.exhausted and spider.aborted_reason is None
    first = items[0]
    assert first.listing_key == "muaban_71404272"
    assert (first.current_price_vnd, first.area_m2) == (44_500_000_000, 345.3)
    assert first.published_at is not None and first.published_at.isoformat().startswith(
        "2026-12-03T07:10:36"
    )
    assert first.details.url.startswith("https://muaban.net/bat-dong-san/")
    assert (
        first.details.district_name
    )  # parsed from "Phường Hiệp Phú, TP. Thủ Đức - Quận 9, TP.HCM"
    assert spider.detail_errors == 3  # each detail page 404s, and the cards survive it


@pytest.mark.parametrize("fixture", ["api/nhatot_ads.json", "html/muaban_list.html"])
def test_fixtures_hold_no_seller_identifiers(fixture: str) -> None:
    text = (FIXTURES / fixture).read_text(encoding="utf-8")
    assert "phone_enc" not in text and "phone_display" not in text  # muaban's encrypted phone
    assert '"account_oid": "' not in text or '"account_oid": "' + "0" * 32 in text  # nhatot's id
    assert "@" not in text  # no e-mail addresses
