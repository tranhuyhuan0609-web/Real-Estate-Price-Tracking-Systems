"""PostgreSQL repository for the Silver (listings, details, advertisers) and Gold (price history)
layers.

A batch is written in one transaction:

1. one ``SELECT ... FOR UPDATE`` locks every listing of the batch, in ``listing_key`` order, so two
   workers whose batches overlap take their locks in the same order and cannot deadlock;
2. for each observation, :func:`plan_write` (pure, no I/O) decides what to write from the locked
   row: insert, update (maybe with a price change) or a stale event that must not roll state back;
3. all writes go through psycopg's pipeline mode, without a network round trip per statement.

Several observations of the same listing in one batch are applied in order: the in-memory row is
advanced after each one (:func:`advance_row`), exactly as the database row would be.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from psycopg import AsyncCursor
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from real_estate_price_tracking_systems.application.ports import (
    ListingObservation,
    ListingRepository,
)
from real_estate_price_tracking_systems.domain.entities import AdvertiserData, ParsedListingItem
from real_estate_price_tracking_systems.domain.services import evaluate_price_change
from real_estate_price_tracking_systems.domain.value_objects import PriceStatus
from real_estate_price_tracking_systems.infrastructure.persistence.postgres import listing_sql as q

logger = logging.getLogger(__name__)

Row = dict[str, Any]  # locked listings row, as selected by LOCK_LISTINGS


@dataclass
class WritePlan:
    """What one observation does to its listing."""

    stale: bool = False  # an older event than what is stored: must not roll anything back
    is_new: bool = False
    price_changed: bool = False
    update_price: bool = False
    price: float | None = None
    price_m2: float | None = None
    price_status: str | None = None
    advertiser_id: str | None = None
    history: dict[str, Any] | None = field(default=None)  # price-history row to insert


def plan_write(
    row: Row | None,
    item: ParsedListingItem,
    event_time: datetime | None,
    advertiser_id: str | None,
) -> WritePlan:
    """Decide the writes for one observation from the current (locked) row. No I/O."""
    has_price = bool(item.current_price_vnd and item.current_price_vnd > 0)
    if row is None:
        return WritePlan(
            is_new=True,
            update_price=True,
            price=item.current_price_vnd,
            price_m2=item.current_price_per_m2,
            price_status="initial" if has_price else "contact",
            advertiser_id=advertiser_id,
            history=_history(item, PriceStatus.INITIAL.value, 0, 0) if has_price else None,
        )

    last_seen = row.get("last_seen_at")
    if event_time is not None and last_seen is not None and event_time < last_seen:
        # DLQ replay or backlog: the newest observation already won. Never roll state back.
        return WritePlan(stale=True)

    plan = WritePlan(advertiser_id=advertiser_id)
    # Keep the known advertiser when this crawl only saw a masked or missing phone.
    if row.get("advertiser_id") and (not item.advertiser or not item.advertiser.phone):
        plan.advertiser_id = row["advertiser_id"]

    old_price = row.get("current_price_vnd")
    change = evaluate_price_change(old_price, item.current_price_vnd)
    moved = change.price_status in (
        PriceStatus.INCREASED,
        PriceStatus.DECREASED,
        PriceStatus.INITIAL,
    )
    if moved and has_price:
        plan.update_price = plan.price_changed = True
        plan.price, plan.price_m2 = item.current_price_vnd, item.current_price_per_m2
        plan.price_status = change.price_status.value
        plan.history = _history(
            item, change.price_status.value, change.price_diff_vnd, change.price_diff_percent
        )
    elif change.price_status == PriceStatus.CONTACT and old_price is not None:
        plan.update_price = plan.price_changed = True  # price withdrawn ("liên hệ")
        plan.price_status = "contact"
    return plan


def advance_row(row: Row | None, plan: WritePlan, t: datetime | None) -> Row:
    """The row as it is after ``plan`` was applied (for the next observation of the same key)."""
    seen = t or datetime.now(UTC)
    if row is None:
        return {
            "current_price_vnd": plan.price,
            "current_price_per_m2": plan.price_m2,
            "price_status": plan.price_status,
            "status": "active",
            "advertiser_id": plan.advertiser_id,
            "first_seen_at": seen,
            "last_seen_at": seen,
        }
    new = dict(row)
    if t is not None and (new.get("first_seen_at") is None or t < new["first_seen_at"]):
        new["first_seen_at"] = t
    if plan.stale:
        return new
    new["last_seen_at"] = max(filter(None, (new.get("last_seen_at"), seen)))
    new["status"] = "active"
    new["advertiser_id"] = plan.advertiser_id or new.get("advertiser_id")
    if plan.update_price:
        new.update(
            current_price_vnd=plan.price,
            current_price_per_m2=plan.price_m2,
            price_status=plan.price_status,
        )
    return new


def _history(item: ParsedListingItem, status: str, diff: Any, diff_pct: Any) -> dict[str, Any]:
    return {
        "price": item.current_price_vnd,
        "price_m2": item.current_price_per_m2,
        "status": status,
        "diff": diff,
        "diff_pct": diff_pct,
    }


def _advertiser_params(adv: AdvertiserData | None) -> dict[str, Any] | None:
    if not adv or not adv.advertiser_id:
        return None
    return {
        "id": adv.advertiser_id,
        "phone": adv.phone,
        "name": adv.name,
        "email": adv.email,
        "kind": adv.kind.value,
        "verified": adv.is_verified,
    }


def _listing_params(item: ParsedListingItem, plan: WritePlan, t: datetime | None) -> dict[str, Any]:
    return {
        "key": item.listing_key,
        "fingerprint": item.property_fingerprint,
        "source": item.source,
        "external_id": item.external_id,
        "advertiser_id": plan.advertiser_id,
        "t": t,
        "published_at": item.published_at,
        "category": item.category.value,
        "property_type": item.property_type.value,
        "area": item.area_m2,
        "facade": item.facade_m,
        "depth": item.depth_m,
        "update_price": plan.update_price,
        "price": plan.price,
        "price_m2": plan.price_m2,
        "price_status": plan.price_status,
    }


def _details_params(item: ParsedListingItem) -> dict[str, Any]:
    d = item.details
    has_point = d.lng is not None and d.lat is not None
    return {
        "key": item.listing_key,
        "url": d.url,
        "title": d.title,
        "description": d.description,
        "city": d.city_name,
        "district": d.district_name,
        "ward": d.ward_name,
        "lng": d.lng,
        "lat": d.lat,
        "geom": f"SRID=4326;POINT({d.lng} {d.lat})" if has_point else None,
        "legal": d.legal_status,
        "thumb": d.thumbnail_url,
        "media": json.dumps(d.media_list) if d.media_list is not None else None,
    }


class PgListingRepository(ListingRepository):
    """Transactional ingestion of Silver and Gold data."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def ingest_listing_transactional(
        self,
        item: ParsedListingItem,
        crawl_run_id: str,
        update_crawl_run: bool = True,
        event_time: datetime | None = None,
        feed: str | None = None,
    ) -> tuple[bool, bool]:
        """Ingest one listing; optionally count it on its crawl run (outside the listing
        transaction, to keep the hot crawl_runs row out of the lock set)."""
        [(is_new, changed)] = await self.ingest_batch_transactional(
            [ListingObservation(item, crawl_run_id, event_time, feed)]
        )
        if update_crawl_run and crawl_run_id:
            await self.batch_update_crawl_run_metrics(
                crawl_run_id,
                items_processed=1,
                new_listings_count=int(is_new),
                price_changes_detected=int(changed),
            )
        return is_new, changed

    async def ingest_batch_transactional(
        self, batch: Sequence[ListingObservation]
    ) -> list[tuple[bool, bool]]:
        """Ingest a batch in one transaction; results follow the input order."""
        if not batch:
            return []
        # sorted() is stable: observations of one listing keep their input order.
        ordered = sorted(enumerate(batch), key=lambda pair: pair[1].item.listing_key)
        results: list[tuple[bool, bool]] = [(False, False)] * len(batch)
        keys = sorted({obs.item.listing_key for obs in batch})
        async with (
            self.pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(q.LOCK_LISTINGS, {"keys": keys})
            rows: dict[str, Row] = {r["listing_key"]: r for r in await cur.fetchall()}
            async with conn.pipeline():
                for index, obs in ordered:
                    results[index] = await self._apply(cur, rows, obs)
        return results

    async def _apply(
        self, cur: AsyncCursor[Any], rows: dict[str, Row], obs: ListingObservation
    ) -> tuple[bool, bool]:
        item, t = obs.item, obs.event_time
        row = rows.get(item.listing_key)

        adv = _advertiser_params(item.advertiser)
        plan = plan_write(row, item, t, adv["id"] if adv else None)
        if plan.stale:
            # Older data must not touch the advertiser either: the upsert lets incoming values win.
            logger.info("Ignoring stale event for '%s' (event_time=%s).", item.listing_key, t)
            await cur.execute(
                q.WIDEN_STALE_LISTING,
                {"key": item.listing_key, "t": t, "published_at": item.published_at},
            )
            await self._record_feed(cur, obs)
            rows[item.listing_key] = advance_row(row, plan, t)
            return False, False

        if adv is not None:
            await cur.execute(q.UPSERT_ADVERTISER, adv)
        if row is None:
            await cur.execute(q.INSERT_LISTING, _listing_params(item, plan, t))
            await cur.execute(q.INSERT_DETAILS, _details_params(item))
        else:
            await cur.execute(q.UPDATE_LISTING, _listing_params(item, plan, t))
            await cur.execute(q.UPDATE_DETAILS, _details_params(item))
        if plan.history is not None:
            await cur.execute(
                q.INSERT_PRICE_HISTORY,
                {**plan.history, "key": item.listing_key, "run": obs.crawl_run_id, "t": t},
            )
        await self._record_feed(cur, obs)
        rows[item.listing_key] = advance_row(row, plan, t)
        return plan.is_new, plan.price_changed

    @staticmethod
    async def _record_feed(cur: AsyncCursor[Any], obs: ListingObservation) -> None:
        """Mark the feed that saw the listing (default: the portal the item came from)."""
        await cur.execute(
            q.UPSERT_FEED,
            {"key": obs.item.listing_key, "feed": obs.feed or obs.item.source, "t": obs.event_time},
        )

    async def batch_update_crawl_run_metrics(
        self,
        crawl_run_id: str,
        *,
        items_processed: int,
        new_listings_count: int = 0,
        price_changes_detected: int = 0,
    ) -> None:
        if not crawl_run_id or items_processed <= 0:
            return
        async with self.pool.connection() as conn:
            await conn.execute(
                q.ADD_RUN_METRICS,
                {
                    "items": items_processed,
                    "new": new_listings_count,
                    "changed": price_changes_detected,
                    "run": crawl_run_id,
                },
            )
