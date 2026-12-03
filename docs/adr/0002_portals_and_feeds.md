# ADR 0002: Portals own listing identity, feeds own schedules

## Status
Accepted (`001_initial`)

## Context
Several crawler configs can crawl the *same* portal with different filters: a `mogi` feed and a
`mogi_apartment` feed, `homedy` and `homedy_apartment`, `nhatot` and `nhatot_hn`. If every config
were its own identity space (`listing_key = <site_id>_<id>`), an ad shown in two feeds would become
two listings, two price histories and two rows in the per-ward price averages.

Moving lifecycle to the portal does not work either: a `mogi_apartment` full sweep only sees
apartments, so it would count every mogi house as "missing" and expire it.

## Decision
- A **portal** owns a listing-id space. `CrawlerConfig.portal` (default: `site_id`) names it;
  `listing_key = <portal>_<id>` and `listings.source = portal`. `listings.source` has no foreign
  key, because a portal is not necessarily a configured feed.
- A **feed** is a crawler config. It keeps its schedule, its `crawl_runs` and its metrics.
- `listing_feeds(listing_key, site_id, first_seen_at, last_seen_at)` records which feeds have seen a
  listing. A feed's full sweep counts a listing as missing only if **that feed** has seen it before
  and **nothing has seen it since the sweep started**.
- A listing's `missing_count` is reset by any sighting, and the listing expires at three misses.
- Only a completed full sweep that scraped items may count or expire anything. The crawl health
  gate marks a blocked, truncated or empty sweep `failed`, so lifecycle skips it.
- `portal` must name a configured site that is not itself a feed of another portal (contract test).

## Consequences
- One ad is one listing whatever the number of feeds that list it.
- A listing in two feeds can collect missing counts from both feeds' sweeps, so it can expire after
  fewer calendar days than one with a single feed. That is acceptable: it really is missing from
  both.
- An event from a feed with no `crawler_configs` row violates the `listing_feeds` foreign key. It is
  an integrity error: the event goes to the DLQ and can be replayed once the config is synced.
- Re-keying rows from an older, per-feed key scheme would need a data migration; this schema starts
  with portal keys.
