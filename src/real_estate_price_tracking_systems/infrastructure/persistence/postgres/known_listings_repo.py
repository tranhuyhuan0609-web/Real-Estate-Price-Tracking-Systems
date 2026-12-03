"""PostgreSQL implementation of :class:`KnownListings`."""

from psycopg_pool import AsyncConnectionPool

from real_estate_price_tracking_systems.application.ports import KnownListings

# `IS NOT DISTINCT FROM` so a listing stored without a price ("negotiable") still counts as
# unchanged when it is listed without one again.
_UNCHANGED = """
    SELECT l.listing_key
    FROM unnest(%(keys)s::text[], %(prices)s::bigint[]) AS t(listing_key, price)
    JOIN listings l ON l.listing_key = t.listing_key
    WHERE l.status = 'active' AND l.current_price_vnd IS NOT DISTINCT FROM t.price
"""


class PgKnownListings(KnownListings):
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def unchanged(self, prices: dict[str, float | None]) -> set[str]:
        if not prices:
            return set()
        params = {
            "keys": list(prices),
            "prices": [None if p is None else round(p) for p in prices.values()],
        }
        async with self.pool.connection() as conn:
            cur = await conn.execute(_UNCHANGED, params)
            return {row[0] for row in await cur.fetchall()}
