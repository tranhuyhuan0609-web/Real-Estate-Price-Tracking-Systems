"""The whole pipeline through real Kafka, PostGIS and MongoDB.

A local HTTP server plays the portal; everything after that is the production code wired by the
production composition root: spider -> crawl use case -> Kafka -> Bronze worker (MongoDB) and
Silver/Gold worker (PostgreSQL) -> lifecycle, plus the DLQ path.
"""

import json
import threading
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import AsyncConnectionPool
from pydantic import SecretStr
from pymongo.uri_parser import parse_uri

from real_estate_price_tracking_systems.application.ports import Liveness
from real_estate_price_tracking_systems.application.use_cases.apply_lifecycle import (
    ApplyLifecycleUseCase,
)
from real_estate_price_tracking_systems.bootstrap import AppContainer
from real_estate_price_tracking_systems.domain.entities import RunMode
from real_estate_price_tracking_systems.infrastructure.config import Settings
from tests.integration.conftest import create_topics
from tests.unit.spiders.test_generic_api_spider import make_config

RAW_TOPIC = "e2e.raw_events"
DLQ_TOPIC = "e2e.dlq_events"


# --- the fake portal -------------------------------------------------------------------------


class Portal:
    """Serves ``catalog`` page by page over HTTP, like a REST listing API."""

    def __init__(self) -> None:
        self.catalog: list[dict[str, Any]] = []
        portal = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                page, size = body["page"], body["limit"]
                chunk = portal.catalog[(page - 1) * size : page * size]
                payload = json.dumps({"data": chunk}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/search"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def set_catalog(self, *items: dict[str, Any]) -> None:
        self.catalog = list(items)

    def close(self) -> None:
        self.server.shutdown()


def listing(n: int, price: str = "2 tỷ") -> dict[str, Any]:
    return {
        "code": n,
        "title": f"Bán nhà số {n} quận 1",
        "link": f"http://127.0.0.1/d/{n}",
        "price": price,
        "area": 100,
    }


@pytest.fixture
def portal() -> Iterator[Portal]:
    portal = Portal()
    yield portal
    portal.close()


class ConfirmsRemoval:
    async def check(self, url: str) -> Liveness:
        return Liveness.GONE


def portal_config(url: str, **pagination: Any) -> Any:
    """A POST/JSON feed on the fake portal, two items per page."""
    return make_config(
        site_id="e2e",
        request={"url": url, "method": "POST", "body_template": {}},
        pagination={
            "param_location": "body",
            "page_size": 2,
            "max_pages_incremental": 5,
            "max_pages_full_sweep": 5,
            "stop_when_empty_path": "data",
            **pagination,
        },
    )


# --- the stack -------------------------------------------------------------------------------


@pytest.fixture
async def app(
    pg_pool: AsyncConnectionPool,
    postgres_dsn: str,
    mongo_uri: str,
    kafka_bootstrap: str,
    portal: Portal,
) -> AsyncIterator[AppContainer]:
    pg = conninfo_to_dict(postgres_dsn)
    mongo = parse_uri(mongo_uri)
    mongo_host, mongo_port = mongo["nodelist"][0]
    settings = Settings(
        POSTGRES_HOST=pg["host"],
        POSTGRES_PORT=int(pg["port"]),
        POSTGRES_USER=pg["user"],
        POSTGRES_PASSWORD=SecretStr(pg["password"]),
        POSTGRES_DB=pg["dbname"],
        MONGO_HOST=mongo_host,
        MONGO_PORT=mongo_port,
        MONGO_USER=mongo["username"],
        MONGO_PASSWORD=SecretStr(mongo["password"]),
        MONGO_DB="e2e_pipeline",
        KAFKA_BOOTSTRAP_SERVERS=kafka_bootstrap,
        KAFKA_RAW_TOPIC=RAW_TOPIC,
        KAFKA_DLQ_TOPIC=DLQ_TOPIC,
    )
    await create_topics(kafka_bootstrap, (RAW_TOPIC, 2), (DLQ_TOPIC, 1))

    async with AppContainer(settings) as container:
        await container.open_pg()
        await container.start_publisher()
        config = portal_config(portal.url)
        await container.sync_site_configs_uc.execute([config])
        # The fake portal's listing URLs are not reachable, and this test is about the pipeline: the
        # verifier is replaced by one that confirms removal.
        container.apply_lifecycle_uc = ApplyLifecycleUseCase(
            container.lifecycle_repo, verifier=ConfirmsRemoval(), verify_delay_sec=0
        )
        await container.mongo_client.drop_database("e2e_pipeline")
        yield container


async def drain(app: AppContainer) -> None:
    """Run the Bronze and Silver/Gold workers until the topic is idle."""
    await app.bronze_worker(run_once=True).run()
    await app.silver_gold_worker(run_once=True).run()


async def rows(pool: AsyncConnectionPool, sql: str) -> list[tuple[Any, ...]]:
    async with pool.connection() as conn:
        cur = await conn.execute(sql)  # type: ignore[call-overload]
        return await cur.fetchall()


# --- the pipeline ----------------------------------------------------------------------------


async def test_a_crawl_reaches_every_layer(
    app: AppContainer, portal: Portal, pg_pool: AsyncConnectionPool
) -> None:
    portal.set_catalog(listing(1), listing(2), listing(3))

    run_id = await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
    await drain(app)

    # Silver: the listings, their details and a first price each.
    assert await rows(pg_pool, "SELECT listing_key FROM listings ORDER BY 1") == [
        ("e2e_1",),
        ("e2e_2",),
        ("e2e_3",),
    ]
    assert await rows(pg_pool, "SELECT count(*) FROM listing_details") == [(3,)]
    assert await rows(pg_pool, "SELECT DISTINCT price_status FROM listing_price_history") == [
        ("initial",)
    ]
    assert await rows(pg_pool, "SELECT site_id FROM listing_feeds GROUP BY 1") == [("e2e",)]
    # Bronze: the untouched payloads.
    docs = [d async for d in app.bronze_repo.collection.find({}, {"latest_raw_payload": 1})]
    assert sorted(d["latest_raw_payload"]["code"] for d in docs) == [1, 2, 3]
    # The run records what the pipeline did with it.
    (run,) = await rows(
        pg_pool,
        "SELECT status, items_scraped, items_processed, new_listings_count, pages_crawled "
        f"FROM crawl_runs WHERE crawl_run_id = '{run_id}'",
    )
    assert run == ("completed", 3, 3, 3, 3)  # two pages of items, then the empty last page
    assert await rows(pg_pool, "SELECT count(*) FROM crawl_runs WHERE status = 'running'") == [(0,)]


async def test_redelivered_events_change_nothing(
    app: AppContainer, portal: Portal, pg_pool: AsyncConnectionPool
) -> None:
    """Crawling the same data twice is the at-least-once guarantee in miniature."""
    portal.set_catalog(listing(1), listing(2))

    await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
    await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
    await drain(app)

    assert await rows(pg_pool, "SELECT count(*) FROM listings") == [(2,)]
    assert await rows(pg_pool, "SELECT count(*) FROM listing_price_history") == [(2,)]  # no change
    docs = [d async for d in app.bronze_repo.collection.find({})]
    assert len(docs) == 2 and all(len(d["crawl_run_ids"]) == 2 for d in docs)


async def test_price_change_new_listing_and_lifecycle(
    app: AppContainer, portal: Portal, pg_pool: AsyncConnectionPool
) -> None:
    portal.set_catalog(listing(1), listing(2), listing(3))
    await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
    await drain(app)

    # Next day: 1 got cheaper, 3 vanished, 4 appeared.
    portal.set_catalog(listing(1, "1 tỷ 800 triệu"), listing(2), listing(4))
    for _ in range(3):  # three complete sweeps without listing 3 expire it
        run_id = await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
        await drain(app)
        assert await app.apply_lifecycle_uc.wait_for_ingestion(run_id, poll_sec=0.2)
        await app.apply_lifecycle_uc.execute(run_id)

    assert await rows(
        pg_pool,
        "SELECT price_status, price_diff_vnd FROM listing_price_history "
        "WHERE listing_key = 'e2e_1' ORDER BY history_id",
    ) == [("initial", 0), ("decreased", -200_000_000)]
    assert await rows(
        pg_pool, "SELECT status, missing_count FROM listings ORDER BY listing_key"
    ) == [
        ("active", 0),
        ("active", 0),
        ("expired", 3),  # gone from three consecutive complete sweeps
        ("active", 0),  # new in the second sweep
    ]
    await app.apply_lifecycle_uc.refresh_gold_views()  # the Gold views refresh on real data


async def test_an_incomplete_sweep_never_expires_listings(
    app: AppContainer, portal: Portal, pg_pool: AsyncConnectionPool
) -> None:
    portal.set_catalog(listing(1), listing(2), listing(3))
    await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
    await drain(app)

    portal.set_catalog(listing(1))  # the portal now shows far less than the full catalogue ...
    config = (await app.config_repo.get_config("e2e")).model_copy(deep=True)
    capped = config.pagination.model_copy(
        update={"max_pages_incremental": 1, "max_pages_full_sweep": 1}
    )
    await app.config_repo.update_config("e2e", config.model_copy(update={"pagination": capped}))
    portal.set_catalog(listing(1), listing(2))  # ... and the page budget stops the sweep early

    for _ in range(3):
        run_id = await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
        await drain(app)
        await app.apply_lifecycle_uc.wait_for_ingestion(run_id, poll_sec=0.2)
        stats = await app.apply_lifecycle_uc.execute(run_id)
        assert (stats["incremented"], stats["expired"]) == (0, 0)  # the health gate said failed

    (run,) = await rows(
        pg_pool, "SELECT status, error_message FROM crawl_runs ORDER BY started_at DESC LIMIT 1"
    )
    assert run[0] == "failed" and "page limit" in run[1]
    assert await rows(pg_pool, "SELECT count(*) FROM listings WHERE status = 'expired'") == [(0,)]


# --- the dead-letter queue -------------------------------------------------------------------


async def test_a_poison_message_is_parked_archived_and_does_not_stop_the_pipeline(
    app: AppContainer, portal: Portal, pg_pool: AsyncConnectionPool
) -> None:
    portal.set_catalog(listing(1))
    await app.publisher.publish(RAW_TOPIC, "garbage_1", {"not": "an event"})  # fails validation
    await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)

    await drain(app)
    await app.dlq_worker(run_once=True).run()

    # The good event went through both stages despite the bad one in front of it.
    assert await rows(pg_pool, "SELECT listing_key FROM listings") == [("e2e_1",)]
    # Each stage parked the bad message, and the archiver stored both, idempotently.
    archived = [d async for d in app.mongo_client["e2e_pipeline"]["dlq_events"].find({})]
    assert sorted(d["consumer_group"] for d in archived) == sorted(
        [app.settings.KAFKA_GROUP_BRONZE, app.settings.KAFKA_GROUP_SILVER_GOLD]
    )
    assert {d["error_type"] for d in archived} == {"ValidationError"}
    assert all(d["raw_payload"] == {"not": "an event"} for d in archived)

    await app.dlq_worker(run_once=True).run()  # re-reading the topic archives nothing new
    assert await app.mongo_client["e2e_pipeline"]["dlq_events"].count_documents({}) == 2


async def test_dlq_replay_puts_a_fixed_event_back_through_the_pipeline(
    app: AppContainer, portal: Portal, pg_pool: AsyncConnectionPool
) -> None:
    from real_estate_price_tracking_systems.infrastructure.messaging.dlq import replay_from_mongo

    # An event that fails today (its listing feed is not registered yet) ...
    portal.set_catalog(listing(1))
    await app.crawl_site_uc.execute("e2e", RunMode.FULL_SWEEP)
    async with pg_pool.connection() as conn:
        await conn.execute("DELETE FROM crawler_configs WHERE site_id = 'e2e'")
        # ... because the run row and feed vanish with the config
    await drain(app)
    await app.dlq_worker(run_once=True).run()
    assert await rows(pg_pool, "SELECT count(*) FROM listings") == [(0,)]

    # ... is replayed once the feed is registered again.
    await app.config_repo.create_config(portal_config(portal.url))
    replayed = await replay_from_mongo(
        mongo_uri=app.settings.mongo_uri,
        db_name="e2e_pipeline",
        target_topic=RAW_TOPIC,
        publisher=app.publisher,
        site_id="e2e",
        delete_on_replay=True,
    )
    await app.silver_gold_worker(run_once=True).run()

    assert replayed >= 1
    assert await rows(pg_pool, "SELECT listing_key FROM listings") == [("e2e_1",)]
    archive = app.mongo_client["e2e_pipeline"]["dlq_events"]
    assert await archive.count_documents({"raw_key": "e2e_1"}) == 0  # deleted once replayed
