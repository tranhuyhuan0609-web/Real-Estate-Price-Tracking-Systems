"""detail_page.skip_known: a stored listing with an unchanged price keeps its detail page unfetched."""

import zlib
from collections.abc import Callable
from datetime import date

import httpx

from real_estate_price_tracking_systems.domain.entities import CrawlerConfig
from real_estate_price_tracking_systems.infrastructure.crawler.spiders import GenericHtmlSpider
from tests.unit.spiders.conftest import Handler
from tests.unit.spiders.test_generic_html_spider import (
    DETAIL_PAGES,
    crawl,
    make_config,
    site,
)


class Known:
    """A KnownListings fake: the given keys are stored with an unchanged price."""

    def __init__(self, keys: set[str], fail: bool = False) -> None:
        self.keys, self.fail = keys, fail
        self.asked: dict[str, float | None] = {}

    async def unchanged(self, prices: dict[str, float | None]) -> set[str]:
        if self.fail:
            raise RuntimeError("database down")
        self.asked = prices
        return self.keys & set(prices)


def spy(serve: Callable[[Handler], None]) -> list[str]:
    fetched: list[str] = []
    inner = site(DETAIL_PAGES)

    def handler(request: httpx.Request, proxy: str | None) -> httpx.Response:
        fetched.append(request.url.path)
        return inner(request, proxy)

    serve(handler)
    return fetched


def detail_paths(fetched: list[str]) -> list[str]:
    return [p for p in fetched if p in DETAIL_PAGES]


def config(refresh_every: int = 1_000_000) -> CrawlerConfig:
    return make_config(
        detail_page={"skip_known": True, "refresh_every": refresh_every},
    )


async def test_a_known_unchanged_listing_does_not_fetch_its_detail_page(
    serve: Callable[[Handler], None],
) -> None:
    fetched = spy(serve)
    known = Known({"mogi_101"})
    spider = GenericHtmlSpider(config(), retry_backoff_sec=0.001, known_listings=known)

    items = await crawl(spider)

    assert detail_paths(fetched) == ["/quan-2/ban-dat/dat-nen-id102"]
    assert known.asked == {"mogi_101": 5_200_000_000, "mogi_102": 3_600_000_000}
    skipped, fetched_item = items
    assert skipped.listing_key == "mogi_101" and skipped.details.description is None
    assert fetched_item.details.description  # the new listing still gets its detail page


async def test_a_skipped_listing_keeps_its_list_data(serve: Callable[[Handler], None]) -> None:
    spy(serve)
    spider = GenericHtmlSpider(
        config(), retry_backoff_sec=0.001, known_listings=Known({"mogi_101", "mogi_102"})
    )

    items = await crawl(spider)

    assert [i.current_price_vnd for i in items] == [5_200_000_000, 3_600_000_000]
    assert items[0].details.title == "Nhà đẹp mặt tiền Quận 1"


async def test_known_listings_are_still_refreshed_one_in_n(
    serve: Callable[[Handler], None],
) -> None:
    fetched = spy(serve)
    today = date.today().toordinal()
    due = [k for k in ("mogi_101", "mogi_102") if (zlib.crc32(k.encode()) + today) % 2 == 0]
    spider = GenericHtmlSpider(
        config(refresh_every=2),
        retry_backoff_sec=0.001,
        known_listings=Known({"mogi_101", "mogi_102"}),
    )

    await crawl(spider)

    assert len(detail_paths(fetched)) == len(due)


async def test_a_failing_lookup_fetches_every_page(serve: Callable[[Handler], None]) -> None:
    fetched = spy(serve)
    spider = GenericHtmlSpider(
        config(), retry_backoff_sec=0.001, known_listings=Known(set(), fail=True)
    )

    await crawl(spider)

    assert len(detail_paths(fetched)) == 2


async def test_without_the_option_every_page_is_fetched(serve: Callable[[Handler], None]) -> None:
    fetched = spy(serve)
    spider = GenericHtmlSpider(
        make_config(), retry_backoff_sec=0.001, known_listings=Known({"mogi_101", "mogi_102"})
    )

    await crawl(spider)

    assert len(detail_paths(fetched)) == 2
