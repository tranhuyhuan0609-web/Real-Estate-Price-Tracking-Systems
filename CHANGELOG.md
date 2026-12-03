# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/),
and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- `unique_listings` view (one row per property fingerprint, with `duplicate_count` and `portals`); `mv_ward_avg_price_per_m2` is now computed over it, so a property cross-posted on several portals counts once (migration 003). The dashboard shows unique properties and uses them for the district medians.
- `crawl --refetch-details`: fetch every detail page once, ignoring `skip_known`, to backfill a field a mapping has just gained.
- `join:<selector>` selector (text of several elements joined with ", "); mogi and homedy now read the full address from the detail page, so their listings get a ward (was 0% and 1%).
- Telegram digest of new price drops (`PRICE_DROP_ALERT_MIN_PERCENT`, default 10, every `PRICE_DROP_ALERT_INTERVAL_SEC`, default 600): each drop once, nothing on the first run, a failed send is retried. New table `notification_state` (migration 002).
- Grafana dashboard (`--profile monitoring`, http://localhost:17106): active listings by feed, median price per m² by district, new listings and price changes per day, latest crawl runs, steepest price drops, consumer lag. Reads Postgres through the read-only role `grafana_ro` (no access to advertisers).
- `detail_page.skip_known` (on for mogi, homedy, cafeland): a listing already stored with the same price keeps its detail page unfetched, except one in `refresh_every` (default 10) per run; metric `realestate_detail_pages_skipped_total`.
- `nhatot`, `nhatot_hn` (same listing ids as nhatot) and `muaban` feeds. nhatot's public gateway returns ward and coordinates for every listing.
- `batdongsan` feed (batdongsan.com.vn, **disabled**: Cloudflare challenges this client) with district, coordinates and legal status from the detail page; `regex:` selectors for values inside script text.

### Fixed
- `cafeland_project` read no location (94% of its listings had no city): the cards carry none, so city and district now come from the detail page's "Vị trí".
- A price that implies more than 2 billion VND per m2 (an extra "000" at the source) is dropped instead of stored.
- An XPath that starts with `(`, such as `(//a)[3]`, was treated as CSS by the HTML spider.
- A sale that mentions a tenancy ("Bán ..., đang cho thuê") is no longer stored as a rental, and a
  price quoted per month makes a listing a rental.

### Changed
- Lifecycle verifies a listing against its site before expiring it, and skips a sweep far smaller than the recent ones.
- HTML feeds fetch detail pages four at a time (about 3.5 times faster) and every feed now also runs
  incrementally on an interval (30 minutes for meeyland, 2 hours for HTML feeds), in addition to its
  daily full sweeps.

## [1.1.0]

### Added
- `cafeland_project` feed (`/du-an-dang-ban/`, sharing the cafeland portal).
- `CrawlReturnedNothing` alert: the latest crawl of a feed found no items.

## [1.0.0] - Production ready

### Added
- Prometheus metrics, heartbeats and Docker healthchecks for every service; eight alert rules
  delivered to Telegram through Alertmanager (opt-in `monitoring` profile).
- Daily PostgreSQL and MongoDB backups, written atomically, with a `BackupStale` alert.
- Kafka SASL/TLS support.
- CI: lint, format, strict typing and a coverage gate; integration tests including the end-to-end
  pipeline; Docker image build with a check that `requirements.lock` is in step with `uv.lock`.
- Architecture overview and operations runbook.

### Fixed
- The Docker image lacked a dependency because `requirements.lock` was not regenerated; a contract
  test and a CI step now prevent it.

## [0.3.0] - End-to-end pipeline

### Added
- Silver/Gold ingestion: one transaction per batch, stale-event protection, feed membership,
  deterministic lock order, no deadlocks between workers.
- DLQ archive in MongoDB and replay from MongoDB or Kafka.
- Scheduler with a pure scheduling policy, per-feed lifecycle and PostgreSQL advisory-lock leader
  election; ADR 0002 (portals vs feeds).
- Composition root, operator CLI, scheduler and worker entrypoints, Docker image and compose
  services; an end-to-end test through real Kafka, PostGIS and MongoDB.

### Fixed
- The Postgres healthcheck reported healthy while the init server was still running, so `migrate`
  was refused; it now checks TCP.

## [0.2.0] - Crawling and Bronze

### Added
- Vietnamese text parsers (prices, areas, phones, dates, e-mails, road width, legal status).
- `ListingParser`, a config-driven REST spider with retries, proxy rotation and cooldown, and an HTML
  spider with detail pages; golden tests on captured, anonymised pages (mogi, homedy, cafeland).
- Crawl use case with a health gate: a blocked, truncated or empty full sweep is marked `failed`.
- Idempotent Kafka producer; at-least-once consumer framework; Bronze layer in MongoDB.

## [0.1.0] - Foundations

### Added
- Project skeleton, tooling and CI; local Kafka, PostGIS and MongoDB with Docker Compose.
- Typed settings, domain model, administrative data and address parser, declarative site configs.
- Alembic-managed schema with monthly price-history partitions and Gold materialized views;
  `sql/init.sql` generated from the migrations and checked in CI (ADR 0001).
- PostgreSQL repositories behind application ports.
