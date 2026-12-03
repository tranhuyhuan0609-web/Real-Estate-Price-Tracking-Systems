"""cafeland_project: the cards carry no location, the detail page does."""

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from real_estate_price_tracking_systems.infrastructure.config import load_site_config
from real_estate_price_tracking_systems.infrastructure.crawler.spiders import GenericHtmlSpider
from tests.unit.spiders.conftest import Handler

SITE = Path(__file__).resolve().parents[3] / "configs" / "sites" / "cafeland_project.yaml"

CARD = """<div class="row-item"><div class="images-reales"><img data-src="https://x/t.jpg"></div>
<div class="reales-title"><a href="https://nhadat.cafeland.vn/lo-120-m2-royal-an-nam-3197503.html">Lô 120 m² Royal An Nam</a></div>
<span class="reales-price">4,05 tỷ</span><span class="reales-area">120 m²</span>
<div class="info-location float-start"> <span class="fa fa-map-marker"></span>   </div></div>"""


def detail(location_html: str) -> str:
    return f"""<html><body><div class="breadcrumb">Trang chủ</div>
<div class="infor">Vị trí: {location_html} <div class="bookmarkReal"><i></i> Lưu tin </div></div>
<div class="infor"><i>Ngày đăng: 03/11/2026</i></div></body></html>"""


def serve_project(serve: Callable[[Handler], None], detail_html: str) -> None:
    def handler(request: httpx.Request, proxy: str | None) -> httpx.Response:
        if request.url.path.startswith("/du-an-dang-ban/page-"):
            page = CARD if request.url.path.endswith("page-1/") else "<html></html>"
            return httpx.Response(200, text=page)
        return httpx.Response(200, text=detail_html)

    serve(handler)


@pytest.mark.parametrize(
    ("location_html", "city", "district"),
    [
        ("Hội An Tây, Đà Nẵng", "Thành phố Đà Nẵng", "Hội An Tây"),
        ('<a href="/a">Cái Răng</a>, <a href="/b">Cần Thơ</a>', "Thành phố Cần Thơ", "Cái Răng"),
    ],
)
async def test_location_comes_from_the_detail_page(
    serve: Callable[[Handler], None], location_html: str, city: str, district: str
) -> None:
    serve_project(serve, detail(location_html))
    config = load_site_config(SITE)
    limits = config.rate_limit.model_copy(update={"download_delay_sec": 0.001})
    spider = GenericHtmlSpider(
        config.model_copy(update={"rate_limit": limits}), retry_backoff_sec=0.001
    )

    (item, _raw) = await anext(spider.crawl())

    assert item.details.city_name == city
    assert item.details.district_name == district  # "X, City": the cafeland feed does the same
    assert spider.selector_errors == 0
