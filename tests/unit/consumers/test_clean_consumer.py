"""Silver/Gold use case and consumer with a fake listing repository."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from real_estate_price_tracking_systems.application.ports import ListingObservation
from real_estate_price_tracking_systems.application.use_cases.ingest_silver_gold import (
    ProcessSilverGoldUseCase,
)
from real_estate_price_tracking_systems.domain.entities import ParsedListingItem, RawEventMessage
from real_estate_price_tracking_systems.infrastructure.messaging.clean_consumer import (
    CleanEventProcessorService,
)
from tests.fakes import FakePublisher, make_item
from tests.unit.consumers.test_consumers import FakeKafka, dlq_values, msg

T0 = datetime(2026, 11, 1, tzinfo=UTC)


class FakeListingRepo:
    def __init__(self) -> None:
        self.batches: list[Sequence[ListingObservation]] = []
        self.singles: list[dict[str, Any]] = []
        self.metrics: list[tuple[str, int, int, int]] = []
        self.batch_error: Exception | None = None
        self.metrics_error: Exception | None = None

    async def ingest_listing_transactional(
        self,
        item: ParsedListingItem,
        crawl_run_id: str,
        update_crawl_run: bool = True,
        event_time: datetime | None = None,
        feed: str | None = None,
    ) -> tuple[bool, bool]:
        self.singles.append(
            {
                "key": item.listing_key,
                "run": crawl_run_id,
                "update": update_crawl_run,
                "t": event_time,
                "feed": feed,
            }
        )
        return True, False

    async def ingest_batch_transactional(
        self, batch: Sequence[ListingObservation]
    ) -> list[tuple[bool, bool]]:
        if self.batch_error:
            raise self.batch_error
        self.batches.append(batch)
        return [(o.item.listing_key.endswith("1"), o.item.listing_key.endswith("2")) for o in batch]

    async def batch_update_crawl_run_metrics(
        self,
        crawl_run_id: str,
        *,
        items_processed: int,
        new_listings_count: int = 0,
        price_changes_detected: int = 0,
    ) -> None:
        if self.metrics_error:
            raise self.metrics_error
        self.metrics.append(
            (crawl_run_id, items_processed, new_listings_count, price_changes_detected)
        )


def event(n: int, run: str = "r1", site: str = "meeyland") -> RawEventMessage:
    return RawEventMessage(
        listing_key=f"{site}_{n}",
        site_id=site,
        crawl_run_id=run,
        scraped_at=T0,
        parsed_data=make_item(n, site),
        raw_payload={"id": n},
    )


def payload(n: int, run: str = "r1") -> dict[str, Any]:
    return event(n, run).model_dump(mode="json")


def consumer(
    kafka: FakeKafka, repo: FakeListingRepo, dlq: FakePublisher
) -> CleanEventProcessorService:
    return CleanEventProcessorService(
        use_case=ProcessSilverGoldUseCase(repo),
        listing_repo=repo,
        consumer_factory=lambda: kafka,
        dlq_publisher=dlq,
        dlq_topic="dlq",
        group_id="silver",
        run_once=True,
    )


# --- use case --------------------------------------------------------------------------------


async def test_use_case_maps_an_event_to_an_observation() -> None:
    repo = FakeListingRepo()
    results = await ProcessSilverGoldUseCase(repo).execute_batch([event(1), event(2, site="mogi")])

    (batch,) = repo.batches
    assert [(o.item.listing_key, o.crawl_run_id, o.event_time, o.feed) for o in batch] == [
        ("meeyland_1", "r1", T0, "meeyland"),
        ("mogi_2", "r1", T0, "mogi"),
    ]
    assert [(e.listing_key, new, changed) for e, new, changed in results] == [
        ("meeyland_1", True, False),
        ("mogi_2", False, True),
    ]


async def test_use_case_empty_batch_writes_nothing() -> None:
    repo = FakeListingRepo()
    assert await ProcessSilverGoldUseCase(repo).execute_batch([]) == []
    assert not repo.batches


async def test_use_case_single_event_passes_time_and_feed() -> None:
    repo = FakeListingRepo()
    assert await ProcessSilverGoldUseCase(repo).execute(event(1), update_crawl_run=False) == (
        True,
        False,
    )
    assert repo.singles == [
        {"key": "meeyland_1", "run": "r1", "update": False, "t": T0, "feed": "meeyland"}
    ]


# --- consumer --------------------------------------------------------------------------------


async def test_a_batch_is_stored_and_counted_per_run() -> None:
    kafka = FakeKafka(
        [msg(0, payload(1, "r1")), msg(1, payload(2, "r1")), msg(2, payload(3, "r2"))]
    )
    repo = FakeListingRepo()

    await consumer(kafka, repo, FakePublisher()).run()

    assert sorted(repo.metrics) == [("r1", 2, 1, 1), ("r2", 1, 0, 0)]
    assert kafka.commits == 1


async def test_a_failing_metrics_update_does_not_block_the_commit() -> None:
    kafka = FakeKafka([msg(0, payload(1))])
    repo = FakeListingRepo()
    repo.metrics_error = RuntimeError("db hiccup")

    await consumer(kafka, repo, FakePublisher()).run()

    assert kafka.commits == 1


async def test_invalid_events_are_parked() -> None:
    kafka = FakeKafka([msg(0, payload(1)), msg(1, {"listing_key": "x"})])
    dlq = FakePublisher()

    await consumer(kafka, FakeListingRepo(), dlq).run()

    assert [r["offset"] for r in dlq_values(dlq)] == [1] and kafka.commits == 1


@pytest.mark.parametrize(
    ("error", "poison"),
    [
        (ValueError("x"), True),
        (TypeError("x"), True),
        (psycopg.errors.DataError("x"), True),
        (psycopg.errors.IntegrityError("x"), True),
        (psycopg.errors.CheckViolation("x"), True),
        (psycopg.OperationalError("x"), False),
        (psycopg.errors.ProgrammingError("x"), False),
        (TimeoutError("x"), False),
    ],
)
def test_which_errors_are_poison_pills(error: Exception, poison: bool) -> None:
    kafka = FakeKafka()
    assert consumer(kafka, FakeListingRepo(), FakePublisher()).is_poison_pill(error) is poison


async def test_a_data_error_in_a_batch_parks_only_the_bad_event() -> None:
    class Repo(FakeListingRepo):
        async def ingest_batch_transactional(
            self, batch: Sequence[ListingObservation]
        ) -> list[tuple[bool, bool]]:
            raise psycopg.errors.CheckViolation("negative price")

        async def ingest_listing_transactional(
            self,
            item: ParsedListingItem,
            crawl_run_id: str,
            update_crawl_run: bool = True,
            event_time: datetime | None = None,
            feed: str | None = None,
        ) -> tuple[bool, bool]:
            if item.listing_key == "meeyland_2":
                raise psycopg.errors.CheckViolation("negative price")
            return True, False

    kafka = FakeKafka([msg(0, payload(1)), msg(1, payload(2)), msg(2, payload(3))])
    dlq = FakePublisher()

    await consumer(kafka, Repo(), dlq).run()

    assert [r["offset"] for r in dlq_values(dlq)] == [1]
    assert (kafka.commits, kafka.seeks) == (1, [])


async def test_a_database_outage_rewinds_instead_of_parking() -> None:
    class Outage(FakeListingRepo):
        async def ingest_batch_transactional(
            self, batch: Sequence[ListingObservation]
        ) -> list[tuple[bool, bool]]:
            raise psycopg.OperationalError("connection refused")

        async def ingest_listing_transactional(
            self, item: ParsedListingItem, crawl_run_id: str, *args: Any, **kwargs: Any
        ) -> tuple[bool, bool]:
            raise psycopg.OperationalError("connection refused")

    kafka = FakeKafka([msg(0, payload(1))])
    dlq = FakePublisher()

    await consumer(kafka, Outage(), dlq).run()

    assert not dlq.singles  # the event is fine; the database is not
    assert kafka.commits == 0 and len(kafka.seeks) == 1
