# Real Estate Price Tracker

[![CI](https://github.com/tranhuyhuan0609-web/Real-Estate-Price-Tracking-Systems/actions/workflows/ci.yml/badge.svg)](https://github.com/tranhuyhuan0609-web/Real-Estate-Price-Tracking-Systems/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Coverage: 80%+](https://img.shields.io/badge/coverage-%E2%89%A580%25-brightgreen)
[![Release](https://img.shields.io/github/v/release/tranhuyhuan0609-web/Real-Estate-Price-Tracking-Systems)](https://github.com/tranhuyhuan0609-web/Real-Estate-Price-Tracking-Systems/releases)

Event-driven pipeline that crawls Vietnamese real estate listing sites, tracks price changes over
time and computes ward-level price statistics.

```
YAML site configs -> Scheduler -> Spiders -> Kafka -> Bronze (MongoDB, raw payloads)
                                                  \-> Silver (PostgreSQL/PostGIS, clean listings)
                                                       -> Gold (price history, materialized views)
```

- **Hexagonal architecture:** `domain` <- `application` <- `infrastructure` <- `entrypoints`
- **Medallion layers:** raw Bronze, cleaned Silver, analytical Gold
- **At-least-once delivery** with a dead letter queue and replay
- **Declarative sites:** adding a listing site means adding one YAML file

## Quick start

Requires Docker with Compose v2.

```bash
cp .env.example .env    # then set POSTGRES_PASSWORD and MONGO_PASSWORD
make up                 # builds the image; Kafka, PostGIS, MongoDB, scheduler and workers
make ps                 # every service "healthy"
make logs S=scheduler
```

Feeds run on their schedule (full sweeps at fixed times). To see data immediately, trigger a crawl:

```bash
docker compose --env-file .env -f docker/docker-compose.yml exec scheduler \
  python -m real_estate_price_tracking_systems.entrypoints.cli crawl --site mogi --mode incremental
```

Then look at the result:

```bash
docker compose --env-file .env -f docker/docker-compose.yml exec postgres sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "select count(*) from listings"'
```

`make up-monitoring` adds Prometheus (http://localhost:17104), Alertmanager (Telegram alerts) and a Grafana dashboard (http://localhost:17106).

## Documentation

- [Architecture](docs/architecture.md): layers, data flow, guarantees
- [Operations runbook](docs/runbook.md): running, replaying the DLQ, alerts, backups
- [Decisions](docs/adr/): migrations as the single schema source; portals vs feeds
- [Changelog](CHANGELOG.md)

## Development

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/) (it installs Python 3.13 from `.python-version`).

```bash
make install    # uv sync --frozen
make check      # ruff + mypy (strict) + pytest with coverage - what CI runs
make test-integration   # needs Docker: PostGIS, MongoDB and Kafka in throwaway containers
make format     # apply ruff fixes and formatting
```

Without `make` (e.g. Windows): `uv sync --frozen`, `uv run ruff check src tests migrations scripts`, `uv run mypy`, `uv run pytest`.

## Local infrastructure

Requires Docker with Compose v2.

```bash
cp .env.example .env    # then set MONGO_PASSWORD and POSTGRES_PASSWORD
make up                 # the whole stack
make ps                 # every service should be "healthy"
make logs S=kafka       # follow one service
make down               # stop; data volumes are kept
```

Without `make`: `docker compose --env-file .env -f docker/docker-compose.yml up -d` (same for `ps`, `logs -f`, `down`).

| Service | From the host | From other containers |
|---|---|---|
| Kafka | `127.0.0.1:17100` | `kafka:19092` |
| Kafka UI | http://localhost:17101 | - |
| MongoDB | `127.0.0.1:17102` | `mongo:27017` |
| PostgreSQL + PostGIS | `127.0.0.1:17103` | `postgres:5432` |

All ports listen on 127.0.0.1 only. Topics `Property_data.raw_events` (4 partitions) and
`Property_data.dlq_events` (2 partitions) are created by the `kafka-setup` job; automatic topic
creation is disabled. This single-broker stack is for development (replication factor 1, no TLS).

## Contributing

Branches follow `type/short-description` (`feat/`, `fix/`, `refactor/`, `test/`, `docs/`, `chore/`),
commits follow [Conventional Commits](https://www.conventionalcommits.org/), and every change lands
through a pull request with a green CI run.

## License

[MIT](LICENSE)
