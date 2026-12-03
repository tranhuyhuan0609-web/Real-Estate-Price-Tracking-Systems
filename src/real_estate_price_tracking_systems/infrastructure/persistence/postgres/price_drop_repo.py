"""PostgreSQL implementation of :class:`PriceDropRepository`."""

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from real_estate_price_tracking_systems.application.ports.price_drop_repository import (
    PriceDrop,
    PriceDropRepository,
)

STREAM = "price_drop_alert"

_DROPS = """
    SELECT h.listing_key, d.title, d.url, d.district_name, d.city_name, l.area_m2,
           h.price_vnd - h.price_diff_vnd AS old_price, h.price_vnd AS new_price,
           h.price_diff_percent AS pct
    FROM listing_price_history h
    JOIN listings l ON l.listing_key = h.listing_key AND l.status = 'active'
    JOIN listing_details d ON d.listing_key = h.listing_key
    WHERE h.history_id > %(after)s AND h.history_id <= %(upto)s
      AND h.price_status = 'decreased' AND h.price_diff_percent <= %(threshold)s
    ORDER BY h.price_diff_percent ASC
    LIMIT %(limit)s
"""


class PgPriceDropRepository(PriceDropRepository):
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def get_watermark(self) -> int | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT value FROM notification_state WHERE name = %s", (STREAM,)
            )
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def set_watermark(self, history_id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO notification_state (name, value) VALUES (%s, %s) "
                "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
                (STREAM, history_id),
            )

    async def latest_history_id(self) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT COALESCE(MAX(history_id), 0) FROM listing_price_history"
            )
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def drops_between(
        self, after_id: int, up_to_id: int, min_percent: float, limit: int
    ) -> list[PriceDrop]:
        params = {
            "after": after_id,
            "upto": up_to_id,
            "threshold": -abs(min_percent),
            "limit": limit,
        }
        async with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_DROPS, params)
            return [
                PriceDrop(
                    listing_key=r["listing_key"],
                    title=r["title"],
                    url=r["url"],
                    district=r["district_name"],
                    city=r["city_name"],
                    area_m2=float(r["area_m2"]) if r["area_m2"] is not None else None,
                    old_price_vnd=float(r["old_price"]),
                    new_price_vnd=float(r["new_price"]),
                    percent=float(r["pct"]),
                )
                for r in await cur.fetchall()
            ]
