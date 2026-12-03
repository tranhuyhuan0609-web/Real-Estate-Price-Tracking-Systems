# Operations runbook

Commands assume the repository root. `make` wraps `docker compose --env-file .env -f docker/docker-compose.yml`;
without `make`, use that command directly.

## 1. Start and check

```bash
cp .env.example .env     # set POSTGRES_PASSWORD and MONGO_PASSWORD
make up                  # builds the image, then: postgres, mongo, kafka -> migrate -> config-sync -> services
make ps                  # every service "healthy"; migrate, config-sync, kafka-setup "Exited (0)"
make logs S=scheduler
```

| What | From the host |
|---|---|
| Kafka | `127.0.0.1:17100` |
| Kafka UI | http://localhost:17101 |
| MongoDB | `127.0.0.1:17102` |
| PostgreSQL | `127.0.0.1:17103` |
| Prometheus | http://localhost:17104 (`make up-monitoring`) |
| Alertmanager | http://localhost:17105 (`make up-monitoring`) |

The first start initialises PostgreSQL from `sql/init.sql`. `migrate` then upgrades an older volume
to the latest revision (a no-op on a new one), and `config-sync` loads the feeds before anything
schedules them.

## 2. Crawl runs and site configs

Feeds are scheduled by `schedule_times` (full sweeps at those times, read in `source_timezone`) and
`interval_seconds` (incremental runs). A feed with only `schedule_times` does nothing between slots,
so a fresh stack looks idle until the next slot. To see data now, trigger a run:

```bash
docker compose --env-file .env -f docker/docker-compose.yml exec scheduler \
  python -m real_estate_price_tracking_systems.entrypoints.cli crawl --site mogi --mode incremental
# on the host (needs the stack up and .env):  uv run realestate crawl --site mogi --mode full_sweep
```

`configs/sites/<site_id>.yaml` is the source of truth. The scheduler reads the `crawler_configs`
table, so a YAML change takes effect after a sync:

1. Edit or add `configs/sites/<site_id>.yaml` (the file name must equal `site_id`).
2. `make test` (contract tests load every file and compile every selector).
3. `uv run realestate sync-configs --dry-run`, then `make sync-configs` (or `make up`, whose
   `config-sync` job runs before the scheduler). The scheduler sees the change on its next poll (15 s).

To stop a feed for good set `enabled: false` in the YAML; a manual SQL toggle lasts only until the next sync.

Incremental runs of the HTML feeds skip the detail page of a listing that is already stored with the same price (`detail_page.skip_known`), so a run fetches mostly new or repriced listings. One known listing in `refresh_every` is still fetched each run, rotating daily, so phones and descriptions are refreshed about every `refresh_every` days. After a mapping gains a field from the detail page, run `crawl --site <feed> --refetch-details` once to backfill the stored listings (otherwise they get it through the daily refresh, in `refresh_every` days). Set `skip_known: false` in the feed's YAML to fetch every page always; `realestate_detail_pages_skipped_total` shows how many were saved.

## 3. Dead letter queue and replay

Both consumers publish what they cannot process to `Property_data.dlq_events`; `dlq-worker` archives
it in MongoDB `dlq_events`, one document per Kafka record.

```javascript
// mongosh "mongodb://huyhuan:<password>@127.0.0.1:17102/Property_data?authSource=admin"
db.dlq_events.find().sort({ failed_at: -1 }).limit(5)
db.dlq_events.aggregate([{ $group: { _id: "$error_type", n: { $sum: 1 } } }])
```

After fixing the cause:

```bash
uv run realestate replay-dlq --site-id mogi --limit 50          # a site
uv run realestate replay-dlq --limit 500 --delete               # all; remove what was republished
uv run realestate replay-dlq --source kafka --limit 500         # straight from the topic (dlq-worker was down)
```

A replayed event goes through both consumers again; both are idempotent. An event from a feed that
is not in `crawler_configs` fails with an integrity error and returns to the DLQ: run
`sync-configs` and replay again.

## 4. Lifecycle and expiry

After a `full_sweep`, the scheduler:

1. waits until the Silver/Gold worker has processed at least 95% of the run's items;
2. adds 1 to `missing_count` of this feed's active listings that nothing has seen since the sweep
   started, and expires those that reach 3;
3. refreshes the Gold views concurrently.

Only a **completed** full sweep that scraped items does this. A sweep that was blocked, stopped at
the page cap or found nothing is `failed` (see `crawl_runs.error_message`) and expires nothing.
A listing that reappears is active again and its count resets.

## 5. Schema changes, partitions and resets

Migrations in `migrations/versions/` are the only schema source (ADR 0001).

1. Write a revision. 2. `make schema` regenerates `sql/init.sql`; commit both (a contract test fails
if you forget). 3. `make up` runs `migrate`, or `make migrate` from the host.

`listing_price_history` is partitioned by month. The scheduler creates two months ahead at start and
every 24 hours; by hand:

```sql
SELECT ensure_price_history_partitions(2);                  -- how many it created
SELECT count(*) FROM listing_price_history_default;         -- should stay 0
ALTER TABLE listing_price_history DETACH PARTITION listing_price_history_y2026m01;  -- archive a month
```

Wipe the ingested data but keep configs and run history (and the Bronze collection):

```bash
uv run realestate reset --confirm
```

## 6. Monitoring and alerts

Every service exposes `/metrics` on `:9100` inside the compose network and beats a heartbeat; Docker
marks a container unhealthy, and restarts it, when its loop has not beaten for 120 seconds.

`make up-monitoring` adds Prometheus and Alertmanager. Rules are in `docker/monitoring/alerts.yml`:

| Alert | Meaning | First thing to check |
|---|---|---|
| `ProcessStalled`, `TargetDown` | a loop is stuck or the process died | `make logs S=<service>`, `make ps` |
| `DeadLetterQueueGrowing` | parser or data drift | the DLQ query in section 3, then fix and replay |
| `ConsumerRetryLoop` | Postgres, Mongo or Kafka is unavailable | `make ps` |
| `ConsumerLagHigh` | consumers cannot keep up | more replicas (the topic has 4 partitions) |
| `CrawlReturnedNothing` | the latest crawl of a feed found no items: a moved URL, a layout change or a block | open the feed's URL from its YAML; section 7 |
| `ParseErrorsSpiking` | a selector broke | section 7 |
| `FullSweepFailing` | lifecycle is not running for a feed | `SELECT error_message FROM crawl_runs WHERE site_id = '...' ORDER BY started_at DESC LIMIT 3` |
| `MassExpiry` | one sweep expired many listings | was the sweep truncated? compare `items_scraped` with earlier runs |
| `BackupStale` | no good dump for two days | section 9 |

### Telegram setup (once)

Bots can message a **chat id**, and only after you message them first.

1. In Telegram, **@BotFather** → `/newbot`; put the token in `.env` as `TELEGRAM_BOT_TOKEN`.
2. Open your bot and press **Start** (or add it to a group and write there).
3. `uv run realestate telegram-chat-id` (or `make telegram-chat-id`); put the id in `.env` as `TELEGRAM_CHAT_ID`.
4. `make telegram-test`: you should receive a message.
5. `make up-monitoring` restarts Alertmanager with the values. Its log says "sending alerts to
   Telegram chat ..." or that alerts are NOT delivered when they are unset.

Firing alerts repeat every 4 hours; resolved ones are announced. Silence an alert during maintenance
in the Alertmanager UI.

### Price-drop alerts

With `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` set, the scheduler leader sends a digest of the price drops of at least `PRICE_DROP_ALERT_MIN_PERCENT` recorded since the last digest, checked every `PRICE_DROP_ALERT_INTERVAL_SEC` (0 turns it off). The position is kept in `notification_state` (`price_drop_alert`): the first run only records it, so nothing old is announced. To resend, lower the value; to skip a backlog, set it to the newest `history_id`. A failed send leaves the position unchanged and is retried at the next check.

### Dashboard

`docker compose --profile monitoring up -d` also starts Grafana at http://localhost:17106 (user `admin`, password `GRAFANA_ADMIN_PASSWORD`). The datasources and the **Real estate overview** dashboard (`docker/grafana/dashboards/overview.json`) are provisioned from files, so edits made in the UI are not kept: change the JSON and restart Grafana. Listings are read through the role `grafana_ro`, which the one-shot `grafana-db-setup` service creates on every start (password `GRAFANA_DB_PASSWORD`); it can read every table except `advertisers`. Set both passwords in `.env` before exposing the port beyond localhost.

## 7. When a site changes its layout

The golden tests run the production YAML against captured pages
(`tests/unit/spiders/test_html_site_golden.py`). To refresh them:

```bash
curl -sL -A "Mozilla/5.0" https://mogi.vn/mua-nha-dat -o list.html
curl -sL -A "Mozilla/5.0" "<first listing URL>" -o detail.html
uv run python scripts/capture_site_fixture.py mogi list.html detail.html   # trims and anonymises
uv run pytest tests/unit/spiders/test_html_site_golden.py                  # then update EXPECTED
```

The script replaces phones, e-mails and names with fakes; a test scans the fixtures for real contact data.

### A site that answers with a challenge

A feed that suddenly returns nothing may be behind a bot challenge (HTTP 403 with a "Just a moment"
page; `CrawlReturnedNothing` fires). The spider stops at once and never retries around it, and that
is deliberate: do not add browser impersonation or challenge solving, which defeats an access
control. Disable the feed (`enabled: false`), and enable it again only with a legitimate path such as
a partner agreement or a data feed. `batdongsan` is disabled for this reason.

## 8. Kafka security

The local stack uses PLAINTEXT bound to 127.0.0.1. For any broker reachable from outside a private
network set `KAFKA_SECURITY_PROTOCOL=SASL_SSL` with `KAFKA_SASL_USERNAME` and `KAFKA_SASL_PASSWORD`
(`KAFKA_SASL_MECHANISM` defaults to SCRAM-SHA-512). Every producer, consumer and replay tool takes
these from `Settings.kafka_client_kwargs()`.

## 9. Backups and restore

`pg-backup` and `mongo-backup` dump daily to `./backups/{postgres,mongo}` and keep
`BACKUP_KEEP_DAYS` (default 7). A dump is written to `*.tmp` and renamed only when it succeeded, so
the newest file is always complete.

```bash
make backup-now
# restore Postgres (stop the writers first: docker compose ... stop scheduler silver-gold-worker)
docker cp backups/postgres/<file>.dump real-estate-price-tracking-systems-postgres-1:/tmp/r.dump
docker compose --env-file .env -f docker/docker-compose.yml exec postgres \
  sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists /tmp/r.dump'
# restore Mongo
docker cp backups/mongo/<file>.archive.gz real-estate-price-tracking-systems-mongo-1:/tmp/r.gz
docker compose --env-file .env -f docker/docker-compose.yml exec mongo \
  sh -c 'mongorestore -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --archive=/tmp/r.gz --gzip --drop'
```

A backup on the same disk is not a backup: copy `./backups` off the machine, and practise a restore.

## 10. Two schedulers

Schedulers elect a leader with a PostgreSQL advisory lock. Only the leader schedules; the others
report healthy, log "standing by" and take over within one poll (15 s) if the leader dies.
`docker compose ... up -d --scale scheduler=2` is safe.

## 11. Time zones

`source_timezone` (default UTC) is the zone of `schedule_times`. `content_timezone` (default
`Asia/Ho_Chi_Minh`) is how dates printed on a site ("Ngày đăng 04/11/2026") are read. They are
independent, so moving a schedule never shifts `published_at`.

## 12. Before production: the defaults are for development

`docker/docker-compose.yml` is a single-machine development stack. Each row is fine on a laptop and
must change before the data matters:

| Area | Default | Risk | Production |
|---|---|---|---|
| Kafka brokers | 1 broker, KRaft combined mode | broker or disk loss stops the pipeline and loses un-consumed events | 3 or more brokers, or a managed Kafka |
| Topic replication | factor 1 | any broker failure loses data | factor 3, `min.insync.replicas=2` (the producer already uses `acks=all`) |
| Kafka transport | PLAINTEXT on 127.0.0.1 | readable by anything that reaches the port | SASL_SSL (section 8) |
| PostgreSQL, MongoDB | one container each, local volume | disk loss is total loss | managed or replicated; keep the backups and copy them off-site |
| Secrets | `.env` | leaks with the machine or a careless commit | a secret manager; rotate DB, Kafka and Telegram secrets |
| Scheduler | 1 replica | no crawling while it is down | 2 replicas (section 10) |
| Kafka UI | enabled, no auth | full read/write on topics | disable it, or put it behind SSO |
| Monitoring | on the same host | the host dying silences its own alerts | run it elsewhere, or add an external uptime check |
