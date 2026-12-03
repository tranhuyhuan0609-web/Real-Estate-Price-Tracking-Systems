# Architecture

An event-driven pipeline that crawls Vietnamese real estate listing sites, tracks price changes
over time and computes ward-level price statistics. It follows a **hexagonal architecture** and the
**medallion** (Bronze / Silver / Gold) data pattern, with Kafka as the asynchronous backbone.

```mermaid
flowchart TD
    subgraph Crawl ["Scheduling and crawling"]
        YAML["configs/sites/*.yaml"] -- "config-sync (one-shot)" --> PG_CFG[("PostgreSQL: crawler_configs")]
        PG_CFG --> SCHED["Scheduler (leader-elected)"]
        SCHED --> SPIDERS["Generic REST and HTML spiders"]
        SPIDERS --> KAFKA_RAW["Kafka: Property_data.raw_events"]
    end

    subgraph Bronze ["Bronze (raw)"]
        KAFKA_RAW --> BRONZE["Bronze worker"]
        BRONZE --> MONGO[("MongoDB: raw_listings")]
    end

    subgraph SilverGold ["Silver and Gold (relational)"]
        KAFKA_RAW --> CLEAN["Silver/Gold worker"]
        CLEAN --> PG_LISTINGS[("listings, advertisers, listing_feeds")]
        CLEAN --> PG_DETAILS[("listing_details (PostGIS)")]
        CLEAN --> PG_HISTORY[("listing_price_history (monthly partitions)")]
        PG_HISTORY --> MV[("mv_ward_avg_price_per_m2, mv_steep_price_drops_7d")]
    end

    subgraph DLQ ["Dead letter queue"]
        CLEAN -. "poison pills" .-> KAFKA_DLQ["Kafka: Property_data.dlq_events"]
        BRONZE -. "poison pills" .-> KAFKA_DLQ
        KAFKA_DLQ --> DLQ_WORKER["DLQ worker"] --> MONGO_DLQ[("MongoDB: dlq_events")]
        MONGO_DLQ -. "realestate replay-dlq" .-> KAFKA_RAW
    end
```

## Layers of the code

Imports point inwards only. A contract test (`tests/contract/test_layering.py`) reads every import
with `ast` and fails the build if a layer reaches outwards.

```
entrypoints / bootstrap  ->  infrastructure  ->  application  ->  domain
```

| Layer | Contains | May import |
|---|---|---|
| `domain` | entities, value objects, pure services (fingerprint, price change, scheduling), location parsing | the standard library and pydantic only |
| `application` | ports (Protocols) and use cases | `domain` |
| `infrastructure` | adapters: PostgreSQL, MongoDB, Kafka, HTTP spiders, parsers, config, metrics | `application`, `domain` |
| `bootstrap`, `entrypoints` | the composition root and the processes | everything |

Use cases depend on ports, so they are tested with in-memory fakes (`tests/fakes.py`) and the
adapters are tested separately against real databases.

## Data layers

**Bronze (MongoDB `raw_listings`).** The untouched portal payload, one document per listing, upserted
by `listing_key`. Every update is a set-union or a min/max, so redelivery and out-of-order events
leave the document unchanged. Bronze lets the parser be fixed and the data replayed.

**Silver (PostgreSQL).** `listings` (current state), `listing_details` (text, address, PostGIS point,
photos), `advertisers`, and `listing_feeds` (which feeds have seen a listing).

- `listing_key = <portal>_<id>`: the identity of a listing across crawls (ADR 0002).
- The **property fingerprint** is a SHA-256 of normalised title, area and location. Price and phone
  are excluded, so a price change or a revealed phone keeps it. Listings are not merged
  automatically; the fingerprint exists for duplicate analysis.

**Gold (PostgreSQL).** `listing_price_history` is append-only and partitioned by month on
`recorded_at`; `unique_listings` keeps one active listing per property fingerprint (the same ad cross-posted or re-posted; it finds identical title, area and location, so it under-merges), and `mv_ward_avg_price_per_m2` is computed over it. `mv_ward_avg_price_per_m2` and `mv_steep_price_drops_7d` are materialized views with
unique indexes so they refresh concurrently (ADR 0001).

## Processes

| Process | Responsibility | Scaling |
|---|---|---|
| `migrate`, `config-sync` | one-shot: schema upgrade, YAML to `crawler_configs` | once per deploy |
| `scheduler` | decides due crawls, runs them, applies lifecycle, refreshes Gold views | one active (advisory lock), others stand by |
| `bronze-worker` | `raw_events` to MongoDB | a consumer group; scale to the partition count |
| `silver-gold-worker` | `raw_events` to PostgreSQL | a consumer group; scale to the partition count |
| `dlq-worker` | `dlq_events` to the MongoDB archive | one |
| `realestate` CLI | `crawl`, `sync-configs`, `replay-dlq`, `reset` | operator |

`bootstrap.AppContainer` is the only composition root. It builds everything lazily, so a process
opens only the stores it touches.

## Guarantees and how they are kept

- **No event is lost.** A consumer commits offsets only when every message of the batch is stored or
  parked on the DLQ. Anything else rewinds to the earliest failed offset. If the DLQ itself is down,
  the message is retried, never dropped (`BaseConsumer`).
- **Redelivery is harmless.** Bronze upserts are idempotent. Silver treats an event older than
  `listings.last_seen_at` as stale: it cannot change the price, status or advertiser and writes no
  history, it only widens `first_seen_at` and fills a missing `published_at`.
- **No deadlocks between workers.** A batch locks all its listings in one statement, ordered by
  `listing_key`, so overlapping batches take locks in the same order.
- **Listings expire only after a complete crawl.** A full sweep that was blocked, hit the page cap or
  found nothing is marked `failed`; lifecycle ignores it. A listing expires after three consecutive
  complete sweeps that miss it, per feed, and never because a sibling feed's sweep did not see it.
- **One scheduler.** A PostgreSQL session advisory lock elects the leader; a crashed leader frees the
  lock and a standby takes over on its next poll.
- **One schema source.** Alembic migrations; `sql/init.sql` is generated from them and checked by a
  contract test (ADR 0001).

## Observability

Every service exposes Prometheus metrics on `:9100` (consumer outcomes, lag, batch time, crawl
results, parse errors, expired listings, backup age) and beats a heartbeat that backs the Docker
healthcheck. Alert rules (`docker/monitoring/alerts.yml`) are delivered to Telegram by Alertmanager.
A contract test keeps every metric an alert uses defined in code. See the [runbook](runbook.md).

## Decisions

- [ADR 0001: migrations are the only schema source; price history is partitioned](adr/0001_migrations_single_schema_source.md)
- [ADR 0002: portals own listing identity, feeds own schedules](adr/0002_portals_and_feeds.md)
