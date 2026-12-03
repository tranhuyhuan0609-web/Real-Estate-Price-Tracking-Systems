"""Sale vs rent: real titles from the first crawl, including the ones that were misclassified."""

from typing import Any

import pytest

from real_estate_price_tracking_systems.domain.entities import Category
from real_estate_price_tracking_systems.infrastructure.crawler.parsing.listing_parser import (
    ListingParser,
    infer_category,
)
from real_estate_price_tracking_systems.infrastructure.persistence.postgres.config_mapping import (
    row_to_config,
)


@pytest.mark.parametrize(
    "title",
    [
        "Bán building Lê Quang Định, hầm 7 tầng, 183,8m², đang cho thuê 170 tr/th",
        "Bán CHDV 6 Tầng Đường 475 Phước Long B, Đang Cho Thuê 75Tr/Tháng",
        "Bán nhà chính chủ hẻm xe tải, đang cho thuê, (4.05 x 14.15) ~ 57,3 m2",
        "Celestine Westlake — Dualkey 138m² 3PN+1, vừa ở vừa cho thuê, view Hồ Tây",
        "Căn hộ Bcons Aria với Cam kết thuê lại 12tr/th lợi nhuận đến 288tr",
        "Chuyển nhượng 20.000m² đất KCN, đang cho thuê nhà xưởng",
        "Bán nhà mặt phố, thuê lại cho chủ cũ 2 năm",
        "ban nha hem xe hoi, dang cho thue 20tr",  # unaccented
    ],
)
def test_a_sale_that_mentions_a_tenancy_is_still_a_sale(title: str) -> None:
    assert infer_category(title) is Category.SALE


@pytest.mark.parametrize(
    "title",
    [
        "CHO THUÊ NHÀ XƯỞNG 12.000M² KCN VÂN TRUNG",
        "Cho thuê đất tại Cụm công nghiệp Gia Thuận 1",
        "Cho thue can ho Sunrise Riverside 2PN",
        "Căn hộ 2PN cần thuê gấp quận 7",
        "Cho thuê căn 92m2 3pn2wc full nt, ban công thoáng, 16,5-18tr",  # "ban công" is a balcony
        "Cho thuê văn phòng, liên hệ ban quản lý tòa nhà",
    ],
)
def test_an_offer_to_rent_is_a_rental(title: str) -> None:
    assert infer_category(title) is Category.RENT


def test_a_rental_url_slug_wins_over_the_title() -> None:
    assert infer_category("Bán gấp nhà đẹp /cho-thue-nha-pho/ id123") is Category.RENT


def test_projects_and_plain_sales() -> None:
    assert infer_category("Dự án Izumi Gardenia nhận booking") is Category.PROJECT
    assert infer_category("Nhà phố 4 tầng Quận 7 sổ hồng") is Category.SALE
    assert infer_category("") is Category.SALE


# --- through the parser: a monthly price is a rent -------------------------------------------


def parse(seed_row: dict[str, Any], **item: Any) -> Any:
    parser = ListingParser(row_to_config(seed_row))  # type: ignore[arg-type]
    raw = {"code": "1", "url": "/detail/1", "title": "Căn hộ Dreamhome Gò Vấp 90m2 3PN", **item}
    return parser.parse_item(raw)


def test_a_monthly_price_makes_a_sale_section_listing_a_rental(seed_row: dict[str, Any]) -> None:
    mogi = dict(seed_row)
    fields = {**seed_row["config_json"]["response_mapping"]["fields"]}
    mogi["config_json"] = {
        **seed_row["config_json"],
        "response_mapping": {
            **seed_row["config_json"]["response_mapping"],
            "fields": {**fields, "price_vnd": "price_text", "category": "none_here"},
        },
    }
    for price, expected in [
        ("9,5Tr/tháng", Category.RENT),
        ("12 triệu/tháng", Category.RENT),
        ("120 triệu / năm", Category.RENT),
        ("3 tỷ 500 triệu", Category.SALE),
        ("45 tr/m2", Category.SALE),  # per m2 is a unit price, not a rent
    ]:
        item = parse(mogi, price_text=price)
        assert item.category is expected, price


def test_invisible_direction_marks_are_removed_from_advertiser_names() -> None:
    from real_estate_price_tracking_systems.infrastructure.crawler.parsing.listing_parser import (
        dedupe_repeated_name,
    )

    assert dedupe_repeated_name("‎Nguyễn Văn A‏") == "Nguyễn Văn A"
    assert dedupe_repeated_name("‎ ‏") is None
    assert dedupe_repeated_name("An An") == "An"  # the repeated-name rule still applies


# --- implausible prices ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "area", "kept"),
    [
        ("4600000000000", 80, False),  # 4,600 billion for 80 m2: a typo with an extra "000"
        ("120 tỷ", 20, False),  # 6 billion per m2
        ("5 tỷ", 80, True),
        ("150 tỷ", 100, True),  # 1.5 billion per m2 is a real city-centre figure
        ("5 tỷ", None, True),  # without an area nothing can be judged
    ],
)
def test_a_price_per_m2_beyond_any_real_plot_is_dropped(
    seed_row: dict[str, Any], price: str, area: float | None, kept: bool
) -> None:
    config_row = dict(seed_row)
    fields = seed_row["config_json"]["response_mapping"]["fields"]
    config_row["config_json"] = {
        **seed_row["config_json"],
        "response_mapping": {
            **seed_row["config_json"]["response_mapping"],
            "fields": {**fields, "price_vnd": "price_text", "area_m2": "area_text"},
        },
    }
    item = ListingParser(row_to_config(config_row)).parse_item(  # type: ignore[arg-type]
        {"code": "1", "url": "/d/1", "title": "Bán đất", "price_text": price, "area_text": area}
    )
    assert (item.current_price_vnd is not None) is kept
    assert (item.current_price_per_m2 is not None) is (kept and area is not None)
