"""HttpListingVerifier: only evidence of removal says GONE; a block or an error says UNKNOWN."""

import httpx
import pytest

from real_estate_price_tracking_systems.application.ports import Liveness
from real_estate_price_tracking_systems.infrastructure.crawler.listing_verifier import (
    HttpListingVerifier,
)

URL = "https://example.vn/ban-nha-quan-1/nha-dep-id22563576"
LIVE_PAGE = "<html><h1>Nhà đẹp mặt tiền</h1><p>Giá 5 tỷ, liên hệ chủ nhà.</p></html>"


def verifier(handler: httpx.MockTransport | object) -> HttpListingVerifier:
    return HttpListingVerifier(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


async def check(response: httpx.Response, url: str = URL) -> Liveness:
    return await verifier(lambda request: response).check(url)


async def test_a_live_page_is_alive() -> None:
    assert await check(httpx.Response(200, text=LIVE_PAGE)) is Liveness.ALIVE


@pytest.mark.parametrize("status", [404, 410])
async def test_not_found_and_gone_statuses_mean_gone(status: int) -> None:
    assert await check(httpx.Response(status)) is Liveness.GONE


@pytest.mark.parametrize("status", [401, 403, 429, 451, 500, 502, 503, 418])
async def test_a_block_or_a_server_error_is_unknown_never_gone(status: int) -> None:
    """When a site defends itself it must not look like every listing was removed."""
    assert await check(httpx.Response(status, text="Access denied")) is Liveness.UNKNOWN


@pytest.mark.parametrize(
    "text",
    [
        "<p>Tin rao này đã hết hạn.</p>",
        "<h2>Tin đăng không còn tồn tại</h2>",
        "<p>Không tìm thấy trang bạn yêu cầu</p>",
        "<p>Trang bạn tìm kiếm không tồn tại</p>",
        "<h1>Page not found</h1>",
        "<p>This listing is no longer available</p>",
    ],
)
async def test_an_apology_page_served_with_200_means_gone(text: str) -> None:
    assert await check(httpx.Response(200, text=f"<html>{text}</html>")) is Liveness.GONE


async def test_a_redirect_to_the_listing_index_means_gone() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("id22563576"):
            return httpx.Response(301, headers={"location": "https://example.vn/ban-nha-quan-1"})
        return httpx.Response(200, text="<html>Danh sách nhà bán</html>")

    assert await verifier(handler).check(URL) is Liveness.GONE


async def test_a_redirect_to_the_canonical_url_of_the_same_listing_is_alive() -> None:
    """Sites redirect to the canonical slug; the id is still in the final URL."""
    short = "https://example.vn/tin/22563576"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tin/22563576":
            return httpx.Response(
                301, headers={"location": "https://example.vn/ban-nha/nha-dep-id22563576"}
            )
        return httpx.Response(200, text=LIVE_PAGE)

    assert await verifier(handler).check(short) is Liveness.ALIVE


async def test_http_to_https_redirect_is_alive() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "http":
            return httpx.Response(
                301, headers={"location": str(request.url).replace("http:", "https:")}
            )
        return httpx.Response(200, text=LIVE_PAGE)

    assert await verifier(handler).check(URL.replace("https:", "http:")) is Liveness.ALIVE


async def test_a_notice_far_down_the_page_is_ignored() -> None:
    """A footer or a related-ads widget can mention expired ads; only the top of the page counts."""
    page = "<html>" + "<p>Nhà đẹp</p>" * 8000 + "<p>Tin rao này đã hết hạn.</p></html>"
    assert await check(httpx.Response(200, text=page)) is Liveness.ALIVE


@pytest.mark.parametrize(
    "error", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError]
)
async def test_network_errors_are_unknown_and_never_raise(error: type[httpx.HTTPError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("boom", request=request)

    assert await verifier(handler).check(URL) is Liveness.UNKNOWN


async def test_a_url_without_an_id_falls_back_to_its_slug() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, text="<html>Trang chủ</html>")
        return httpx.Response(301, headers={"location": "https://example.vn/"})

    assert await verifier(handler).check("https://example.vn/ban-nha-dep") is Liveness.GONE


async def test_close_releases_the_client() -> None:
    v = verifier(lambda request: httpx.Response(200))
    await v.close()
    assert v._client.is_closed
