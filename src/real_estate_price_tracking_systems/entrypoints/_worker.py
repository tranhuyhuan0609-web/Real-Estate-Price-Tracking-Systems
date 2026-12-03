"""Shared ``main()`` of the three Kafka worker processes."""

import argparse
from collections.abc import Callable
from typing import Any

from real_estate_price_tracking_systems.bootstrap import AppContainer
from real_estate_price_tracking_systems.entrypoints._runtime import (
    configure_runtime,
    run_service,
    serve_metrics,
)
from real_estate_price_tracking_systems.infrastructure.messaging.base_consumer import BaseConsumer

WorkerFactory = Callable[[AppContainer, int, bool], BaseConsumer[Any, Any]]


def run_worker(
    description: str, factory: WorkerFactory, *, default_batch_size: int, needs_postgres: bool
) -> None:
    """Parse the common flags, build the worker and run it until SIGTERM.

    The Kafka producer is always started: every worker parks bad messages on the DLQ topic.
    ``--once`` drains the topic and exits when it has been idle for a few polls (for tests and
    one-off backfills).
    """
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--batch-size", type=int, default=default_batch_size, help="Max per poll")
    parser.add_argument("--once", action="store_true", help="Drain the topic and exit when idle")
    args = parser.parse_args()

    configure_runtime()
    serve_metrics()
    container = AppContainer()
    worker = factory(container, args.batch_size, args.once)

    async def serve() -> None:
        async with container:
            if needs_postgres:
                await container.open_pg()
            await container.start_publisher()
            await worker.run()

    run_service(serve(), worker.stop)
