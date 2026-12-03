"""Real PostGIS and MongoDB in throwaway containers (testcontainers).

Everything here is marked ``integration`` and excluded from the default run: it needs Docker.
Run it with ``make test-integration``.
"""

import asyncio
import os
import socket
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import psycopg
import pytest
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from psycopg_pool import AsyncConnectionPool
from testcontainers.community.mongodb import MongoDbContainer
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer

# The reaper container is one more image to pull and a common source of hangs on Windows; the
# fixtures below stop their containers themselves.
os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

from real_estate_price_tracking_systems.infrastructure.persistence.postgres.connection import (  # noqa: E402
    create_pg_pool,
)

ROOT = Path(__file__).resolve().parents[2]
INIT_SQL = ROOT / "sql" / "init.sql"
POSTGIS_IMAGE = "postgis/postgis:16-3.4-alpine"  # same image as docker-compose
MONGO_IMAGE = "mongo:7.0"
KAFKA_IMAGE = "apache/kafka:3.7.0"  # same image as docker-compose


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Every test under tests/integration is an integration test."""
    here = Path(__file__).parent
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(pytest.mark.integration)


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> dict[str, Callable[[], asyncio.AbstractEventLoop]]:
    # psycopg's async API cannot run on Windows' default ProactorEventLoop; use the selector loop
    # everywhere so the tests behave the same on every platform.
    return {"selector": asyncio.SelectorEventLoop}


def _wait_until_accepting(dsn: str, timeout: float = 60.0) -> None:
    """The postgres image logs "ready" once for its temporary init server and again for the real
    one, so poll the published port instead of trusting the log line."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with psycopg.connect(dsn, connect_timeout=2):
                return
        except psycopg.OperationalError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


@pytest.fixture(scope="session")
def postgres_dsn() -> Iterator[str]:
    """A PostGIS database with the schema of ``sql/init.sql`` (what compose runs on a new volume)."""
    with PostgresContainer(
        POSTGIS_IMAGE, username="test", password="test", dbname="test", driver=None
    ) as container:
        dsn = (
            f"postgresql://test:test@{container.get_container_host_ip()}"
            f":{container.get_exposed_port(5432)}/test"
        )
        _wait_until_accepting(dsn)
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(INIT_SQL.read_text(encoding="utf-8"))  # type: ignore[arg-type]
        yield dsn


@pytest.fixture
async def pg_pool(postgres_dsn: str) -> AsyncIterator[AsyncConnectionPool]:
    """A pool on the shared database; the tables the tests write to start empty."""
    pool = create_pg_pool(postgres_dsn, min_size=1, max_size=4, timeout=10)
    await pool.open(wait=True)
    try:
        async with pool.connection() as conn:
            await conn.execute(
                "TRUNCATE crawl_runs, crawler_configs, listings, advertisers CASCADE"
            )
        yield pool
    finally:
        await pool.close()


@pytest.fixture(scope="session")
def mongo_uri() -> Iterator[str]:
    with MongoDbContainer(MONGO_IMAGE) as container:
        yield container.get_connection_url()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
def kafka_bootstrap() -> Iterator[str]:
    """A single-node KRaft broker (the compose image) reachable from the host.

    The broker advertises the same port it listens on, bound 1:1 on the host: it must be able
    to reach its own advertised address from inside the container, so the usual random host
    port mapping would not work.
    """
    port = _free_port()
    container = (
        DockerContainer(KAFKA_IMAGE)
        .with_bind_ports(port, port)
        .with_env("KAFKA_NODE_ID", "1")
        .with_env("KAFKA_PROCESS_ROLES", "broker,controller")
        .with_env("KAFKA_CONTROLLER_QUORUM_VOTERS", "1@127.0.0.1:9093")
        .with_env("KAFKA_CONTROLLER_LISTENER_NAMES", "CONTROLLER")
        .with_env("KAFKA_LISTENERS", f"PLAINTEXT://:{port},CONTROLLER://:9093")
        .with_env("KAFKA_ADVERTISED_LISTENERS", f"PLAINTEXT://127.0.0.1:{port}")
        .with_env(
            "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP", "PLAINTEXT:PLAINTEXT,CONTROLLER:PLAINTEXT"
        )
        .with_env("KAFKA_INTER_BROKER_LISTENER_NAME", "PLAINTEXT")
        .with_env("KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR", "1")
        .with_env("KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR", "1")
        .with_env("KAFKA_TRANSACTION_STATE_LOG_MIN_ISR", "1")
        .with_env("KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS", "0")
        .with_env("KAFKA_AUTO_CREATE_TOPICS_ENABLE", "false")
    )
    with container:
        bootstrap = f"127.0.0.1:{port}"
        asyncio.run(_wait_for_kafka(bootstrap))
        yield bootstrap


async def _wait_for_kafka(bootstrap: str, wait_sec: float = 90.0) -> None:
    deadline = time.monotonic() + wait_sec
    while True:
        admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
        try:
            await admin.start()
            await admin.close()
            return
        except Exception:
            await admin.close()
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(1.0)


async def create_topics(bootstrap: str, *topics: tuple[str, int]) -> None:
    """Create ``(name, partitions)`` topics; existing ones are left alone."""
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
    await admin.start()
    try:
        existing = set(await admin.list_topics())
        fresh = [
            NewTopic(name, num_partitions=n, replication_factor=1)
            for name, n in topics
            if name not in existing
        ]
        if fresh:
            await admin.create_topics(fresh)
    finally:
        await admin.close()
