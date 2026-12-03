"""`crawl --refetch-details`: the container hands the spider no known-listings lookup."""

from pathlib import Path

from real_estate_price_tracking_systems.bootstrap import AppContainer
from real_estate_price_tracking_systems.entrypoints import cli
from real_estate_price_tracking_systems.infrastructure.config import load_site_config
from real_estate_price_tracking_systems.infrastructure.config.settings import Settings
from real_estate_price_tracking_systems.infrastructure.crawler.spiders import GenericHtmlSpider

MOGI = Path(__file__).resolve().parents[2] / "configs" / "sites" / "mogi.yaml"


def test_the_flag_reaches_the_container_and_the_spider() -> None:
    config = load_site_config(MOGI)
    assert config.detail_page.skip_known

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        POSTGRES_USER="u",
        POSTGRES_PASSWORD="p",
        POSTGRES_DB="d",
        MONGO_PASSWORD="m",
    )
    normal, forced = AppContainer(settings), AppContainer(settings, refetch_details=True)
    normal_spider = normal._create_spider(config)
    forced_spider = forced._create_spider(config)

    assert isinstance(normal_spider, GenericHtmlSpider) and normal_spider.known_listings is not None
    assert isinstance(forced_spider, GenericHtmlSpider) and forced_spider.known_listings is None


def test_the_cli_accepts_the_flag() -> None:
    parser = cli.build_parser()
    assert parser.parse_args(["crawl", "--site", "mogi", "--refetch-details"]).refetch_details
    assert not parser.parse_args(["crawl", "--site", "mogi"]).refetch_details
