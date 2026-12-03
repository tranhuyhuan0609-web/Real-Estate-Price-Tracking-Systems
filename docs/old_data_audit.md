# Audit of the previous system's data (2026-12-03)

The previous system's PostgreSQL dump (113,094 listings, taken the same morning) was restored into a
scratch database, `old_import`, next to the live one and compared with the new system. Nothing was
imported into `Property_data`. To repeat it: restore the dump with `pg_restore --no-owner` into a new
database of the running Postgres container.

## What agrees

On the 6,724 listings present in both systems, area matches (one difference, where the new system has
a value the old one lacked) and price matches except for 223 listings, mostly real price changes since.
58 nhatot listings expired in the old data are active again in the new one (re-posted). About 60
listings are categorised differently; the ones inspected had ambiguous titles ("BÁN/CHO THUÊ", "dòng
tiền thuê 25 triệu/tháng") and the new category is the more reasonable.

## What is wrong in the old data

* **Rent and sale are mixed up.** 1,120 of the 1,946 "rent" listings cost more than 1 billion VND.
  Re-classified with the new `infer_category` (title and URL), 751 of the 1,803 non-batdongsan "rent"
  listings become sale; 461 priced above 1 billion stay rent and were not checked by hand. The price
  per m² of that category is unreliable.
* **Cross-posting.** 1,221 fingerprints appear on more than one portal and 1,980 repeat within a
  portal; collapsing them takes 112,031 active listings to 109,921 properties. This is what the
  `unique_listings` view does in the new system.
* 68 sale listings above 2 billion VND per m², the bound the new parser applies.

## Why it was not imported

The old content has mostly been re-crawled by the new system already; what the old data adds is
price history (108k rows), and that is of limited use next to the classification errors above. Merging
it would add about 100k listings to every statistic, and the rent/sale errors would have to be repaired
first. Revisit if a long price history becomes valuable.

`bds_com_vn` (6,722 listings) has no feed in the new system: batdongsan.com.vn challenges this client
(see the runbook) and is not crawled.

The scratch database can be dropped with `DROP DATABASE old_import`; the original dump stays in
`backups/old-stack/` (git-ignored).
