"""Count a property once when several listings describe it.

``unique_listings`` keeps one active listing per ``property_fingerprint`` (the most recently seen,
ties by key) and says how many listings share it and on which portals. The fingerprint is the
normalised title, area and location (``domain.services.fingerprint``), so it finds the same ad
cross-posted on several portals or re-posted on one, not the same property under different
wording: it under-merges rather than over-merges.

``mv_ward_avg_price_per_m2`` is rebuilt over that view, so a cross-posted property no longer
counts twice in the averages and medians.

Revision ID: 003_unique_listings
Revises: 002_notification_state
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "003_unique_listings"
down_revision: str | None = "002_notification_state"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNIQUE_LISTINGS = """
CREATE VIEW unique_listings AS
SELECT DISTINCT ON (l.property_fingerprint)
    l.listing_key, l.property_fingerprint, l.source, l.category, l.property_type,
    l.area_m2, l.current_price_vnd, l.current_price_per_m2, l.last_seen_at,
    g.duplicate_count, g.portals
FROM listings l
JOIN (
    SELECT property_fingerprint,
           COUNT(*) AS duplicate_count,
           ARRAY_AGG(DISTINCT source ORDER BY source) AS portals
    FROM listings
    WHERE status = 'active' AND property_fingerprint IS NOT NULL
    GROUP BY property_fingerprint
) g ON g.property_fingerprint = l.property_fingerprint
WHERE l.status = 'active'
ORDER BY l.property_fingerprint, l.last_seen_at DESC, l.listing_key;
"""

WARD_VIEW = """
CREATE MATERIALIZED VIEW mv_ward_avg_price_per_m2 AS
SELECT
    d.city_name,
    d.district_name,
    COALESCE(d.ward_name, '') AS ward_name,
    l.category,
    l.property_type,
    COUNT(l.listing_key) AS total_active_listings,
    ROUND(AVG(l.current_price_per_m2), 0) AS avg_price_per_m2_vnd,
    ROUND(percentile_cont(0.5) WITHIN GROUP (ORDER BY l.current_price_per_m2)::NUMERIC, 0) AS median_price_per_m2_vnd,
    ROUND(MIN(l.current_price_per_m2), 0) AS min_price_per_m2_vnd,
    ROUND(MAX(l.current_price_per_m2), 0) AS max_price_per_m2_vnd,
    NOW() AS refreshed_at
FROM {source} l
JOIN listing_details d ON l.listing_key = d.listing_key
WHERE true
  {active}
  -- Drop obvious data-entry errors (a price per m2 outside 1M..2B VND) so they cannot skew averages.
  AND l.current_price_per_m2 BETWEEN 1000000 AND 2000000000
  AND d.city_name IS NOT NULL
GROUP BY d.city_name, d.district_name, COALESCE(d.ward_name, ''), l.category, l.property_type;
CREATE UNIQUE INDEX uq_mv_ward_avg_price
    ON mv_ward_avg_price_per_m2(city_name, district_name, ward_name, category, property_type);
"""


def upgrade() -> None:
    op.execute(UNIQUE_LISTINGS)
    op.execute("DROP MATERIALIZED VIEW mv_ward_avg_price_per_m2;")
    op.execute(WARD_VIEW.format(source="unique_listings", active=""))


def downgrade() -> None:
    op.execute("DROP MATERIALIZED VIEW mv_ward_avg_price_per_m2;")
    op.execute(WARD_VIEW.format(source="listings", active="AND l.status = 'active'"))
    op.execute("DROP VIEW unique_listings;")
