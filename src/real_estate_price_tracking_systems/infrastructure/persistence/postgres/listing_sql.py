"""SQL used by PgListingRepository. Every statement uses named parameters."""

LOCK_LISTINGS = """
    SELECT listing_key, current_price_vnd, current_price_per_m2, price_status, status,
           advertiser_id, first_seen_at, last_seen_at
    FROM listings
    WHERE listing_key = ANY(%(keys)s)
    ORDER BY listing_key
    FOR UPDATE
"""

UPSERT_ADVERTISER = """
    INSERT INTO advertisers (advertiser_id, phone, name, email, kind, is_verified, updated_at)
    VALUES (%(id)s, %(phone)s, %(name)s, %(email)s, %(kind)s, %(verified)s, NOW())
    ON CONFLICT (advertiser_id) DO UPDATE SET
        phone = COALESCE(EXCLUDED.phone, advertisers.phone),
        name = COALESCE(EXCLUDED.name, advertisers.name),
        email = COALESCE(EXCLUDED.email, advertisers.email),
        kind = CASE WHEN EXCLUDED.kind != 'unknown' THEN EXCLUDED.kind ELSE advertisers.kind END,
        is_verified = advertisers.is_verified OR EXCLUDED.is_verified,
        updated_at = NOW()
"""

INSERT_LISTING = """
    INSERT INTO listings (
        listing_key, property_fingerprint, source, external_id,
        advertiser_id, status, missing_count, first_seen_at, last_seen_at, published_at,
        category, property_type, area_m2, facade_m, depth_m,
        current_price_vnd, current_price_per_m2, price_status, price_changed_at
    ) VALUES (
        %(key)s, %(fingerprint)s, %(source)s, %(external_id)s,
        %(advertiser_id)s, 'active', 0, COALESCE(%(t)s, NOW()), COALESCE(%(t)s, NOW()), %(published_at)s,
        %(category)s, %(property_type)s, %(area)s, %(facade)s, %(depth)s,
        %(price)s, %(price_m2)s, %(price_status)s, COALESCE(%(t)s, NOW())
    )
"""

# Re-seen listing: reactivate, refresh attributes, and move the price only when it changed.
UPDATE_LISTING = """
    UPDATE listings SET
        first_seen_at = LEAST(first_seen_at, COALESCE(%(t)s, first_seen_at)),
        last_seen_at = GREATEST(last_seen_at, COALESCE(%(t)s, NOW())),
        ended_at = NULL,
        missing_count = 0,
        status = 'active',
        advertiser_id = COALESCE(%(advertiser_id)s, advertiser_id),
        published_at = COALESCE(%(published_at)s, published_at),
        property_fingerprint = %(fingerprint)s,
        property_type = %(property_type)s,
        category = %(category)s,
        area_m2 = COALESCE(%(area)s, area_m2),
        facade_m = COALESCE(%(facade)s, facade_m),
        depth_m = COALESCE(%(depth)s, depth_m),
        current_price_vnd = CASE WHEN %(update_price)s THEN %(price)s ELSE current_price_vnd END,
        current_price_per_m2 = CASE WHEN %(update_price)s THEN %(price_m2)s ELSE current_price_per_m2 END,
        price_status = CASE WHEN %(update_price)s THEN %(price_status)s ELSE price_status END,
        price_changed_at = CASE WHEN %(update_price)s THEN COALESCE(%(t)s, NOW()) ELSE price_changed_at END
    WHERE listing_key = %(key)s
"""

# Out-of-order event: may only widen the observed window and fill a missing published_at.
WIDEN_STALE_LISTING = """
    UPDATE listings SET
        first_seen_at = LEAST(first_seen_at, %(t)s),
        published_at = COALESCE(published_at, %(published_at)s)
    WHERE listing_key = %(key)s
      AND (first_seen_at > %(t)s OR (published_at IS NULL AND %(published_at)s::timestamptz IS NOT NULL))
"""

INSERT_DETAILS = """
    INSERT INTO listing_details (
        listing_key, url, title, description, city_name, district_name, ward_name,
        lng, lat, geom, legal_status, thumbnail_url, media_list
    ) VALUES (
        %(key)s, %(url)s, %(title)s, %(description)s, %(city)s, %(district)s, %(ward)s,
        %(lng)s, %(lat)s, ST_GeomFromEWKT(%(geom)s), %(legal)s, %(thumb)s, %(media)s::jsonb
    )
"""

# Only write when something visible changed (avoids MVCC bloat on every re-crawl). NULL incoming
# values keep the stored value, so they never count as a change.
UPDATE_DETAILS = """
    UPDATE listing_details SET
        url = %(url)s,
        title = %(title)s,
        description = COALESCE(%(description)s, description),
        city_name = COALESCE(%(city)s, city_name),
        district_name = COALESCE(%(district)s, district_name),
        ward_name = COALESCE(%(ward)s, ward_name),
        lng = COALESCE(%(lng)s, lng),
        lat = COALESCE(%(lat)s, lat),
        geom = COALESCE(ST_GeomFromEWKT(%(geom)s), geom),
        legal_status = COALESCE(%(legal)s, legal_status),
        thumbnail_url = COALESCE(%(thumb)s, thumbnail_url),
        media_list = COALESCE(%(media)s::jsonb, media_list),
        updated_at = NOW()
    WHERE listing_key = %(key)s
      AND (
          url, title, description, city_name, district_name, ward_name,
          lng, lat, legal_status, thumbnail_url, media_list
      ) IS DISTINCT FROM (
          %(url)s, %(title)s,
          COALESCE(%(description)s, description), COALESCE(%(city)s, city_name),
          COALESCE(%(district)s, district_name), COALESCE(%(ward)s, ward_name),
          COALESCE(%(lng)s, lng), COALESCE(%(lat)s, lat),
          COALESCE(%(legal)s, legal_status), COALESCE(%(thumb)s, thumbnail_url),
          COALESCE(%(media)s::jsonb, media_list)
      )
"""

# The run id is looked up, so a blank or unknown id (a replayed event whose run row is gone)
# stores NULL instead of violating the foreign key and sending the event to the DLQ for good.
INSERT_PRICE_HISTORY = """
    INSERT INTO listing_price_history (
        listing_key, crawl_run_id, price_vnd, price_per_m2,
        price_diff_vnd, price_diff_percent, price_status, recorded_at
    ) VALUES (
        %(key)s, (SELECT crawl_run_id FROM crawl_runs WHERE crawl_run_id = %(run)s),
        %(price)s, %(price_m2)s,
        %(diff)s, %(diff_pct)s, %(status)s, COALESCE(%(t)s, NOW())
    )
"""

# Which feeds have seen a listing: lifecycle runs per feed while several feeds of one portal
# share a listing.
UPSERT_FEED = """
    INSERT INTO listing_feeds (listing_key, site_id, first_seen_at, last_seen_at)
    VALUES (%(key)s, %(feed)s, COALESCE(%(t)s, NOW()), COALESCE(%(t)s, NOW()))
    ON CONFLICT (listing_key, site_id) DO UPDATE SET
        first_seen_at = LEAST(listing_feeds.first_seen_at, EXCLUDED.first_seen_at),
        last_seen_at = GREATEST(listing_feeds.last_seen_at, EXCLUDED.last_seen_at)
"""

ADD_RUN_METRICS = """
    UPDATE crawl_runs SET
        items_processed = items_processed + %(items)s,
        new_listings_count = new_listings_count + %(new)s,
        price_changes_detected = price_changes_detected + %(changed)s
    WHERE crawl_run_id = %(run)s
"""
