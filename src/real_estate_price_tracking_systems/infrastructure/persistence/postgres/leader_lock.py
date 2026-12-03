"""Single active scheduler via a PostgreSQL session-level advisory lock.

The lock lives on a dedicated connection (not the pool): Postgres releases it automatically when
that connection ends, so a crashed leader is replaced by a standby on its next poll, with no lease
to expire and no heartbeat to forget.
"""

import logging

import psycopg

logger = logging.getLogger(__name__)

# Arbitrary, fixed 64-bit key shared by every scheduler of this application ("PROPSCHD").
SCHEDULER_LOCK_KEY = 0x5052_4F50_5343_4844


class PgAdvisoryLeaderLock:
    """``ensure()`` is called on every scheduler tick: it takes or confirms the lock."""

    def __init__(self, dsn: str, key: int = SCHEDULER_LOCK_KEY) -> None:
        self._dsn = dsn
        self._key = key
        self._conn: psycopg.AsyncConnection[tuple[object, ...]] | None = None
        self.is_leader = False

    async def ensure(self) -> bool:
        """Hold or try to take the lock; returns whether this process is the leader now.

        Any database error demotes this process to standby and drops the connection, which also
        drops the lock: a leader that cannot reach Postgres must not keep crawling, because
        another instance may already have taken over.
        """
        try:
            if self._conn is None or self._conn.closed:
                self.is_leader = False
                self._conn = await psycopg.AsyncConnection.connect(self._dsn, autocommit=True)
            if self.is_leader:
                await self._conn.execute("SELECT 1")  # still connected -> still holding the lock
                return True
            cur = await self._conn.execute("SELECT pg_try_advisory_lock(%s)", (self._key,))
            row = await cur.fetchone()
            self.is_leader = bool(row and row[0])
        except psycopg.Error as exc:
            logger.warning("Leader lock check failed (%s); acting as standby.", exc)
            await self.close()
        return self.is_leader

    async def close(self) -> None:
        self.is_leader = False
        if self._conn is not None and not self._conn.closed:
            await self._conn.close()  # ending the session releases the lock
        self._conn = None
