"""Bronze worker: Kafka raw events -> MongoDB ``raw_listings``."""

from real_estate_price_tracking_systems.entrypoints._worker import run_worker


def main() -> None:
    run_worker(
        "Bronze worker (Kafka -> MongoDB)",
        lambda c, batch, once: c.bronze_worker(batch_size=batch, run_once=once),
        default_batch_size=50,
        needs_postgres=False,
    )


if __name__ == "__main__":
    main()
