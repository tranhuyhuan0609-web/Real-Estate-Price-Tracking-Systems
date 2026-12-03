"""Silver/Gold worker: Kafka raw events -> PostgreSQL listings, details and price history."""

from real_estate_price_tracking_systems.entrypoints._worker import run_worker


def main() -> None:
    run_worker(
        "Silver/Gold worker (Kafka -> PostgreSQL)",
        lambda c, batch, once: c.silver_gold_worker(batch_size=batch, run_once=once),
        default_batch_size=20,
        needs_postgres=True,
    )


if __name__ == "__main__":
    main()
