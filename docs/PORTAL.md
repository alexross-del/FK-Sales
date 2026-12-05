# Hosted portal: imports, syncs and invoicing

Pages (all behind the portal password): `/` dashboard, `/imports`, `/invoices`, `/tills`.

## One-time: seed the database

The database must hold the full sales history before imports are allowed. On the
laptop, with `DATABASE_URL` in `.env`:

    py pipeline/migrate_to_db.py

It loads `output/sales_lines.csv` through the same dedup as every import, plus the
SKU map, unmapped queue, invoice counter (forward only), ledger with each invoice's
JSON, and WooCommerce payment fees. It prints CSV vs database totals per channel.
If they differ (rows left by an earlier migration), run it with `--reset`, which
replaces every non-POS row with the CSV. POS rows are never touched.

## Imports

Upload an Odel (.xlsx), Uber Eats (.csv), Daraz (.xlsx/.csv) or WooCommerce (.json)
export, up to 4 MB. The file is parsed in memory, deleted straight away, and only
the canonical sales rows are kept. A preview shows rows to add, orders to replace
(richer version, e.g. with fees) and rows already present before anything is saved.

Dedup: Uber Eats, Daraz and WooCommerce per order ID (richer replaces, otherwise
skip); Odel and rows without an order ID by full row (date, item, outlet, qty, gross).

## Syncs

* WooCommerce webhook (live orders): WooCommerce > Settings > Advanced > Webhooks, topic
  "Order updated", delivery URL `/api/woo/webhook`, secret = `WOO_WEBHOOK_SECRET`.
  Signed deliveries only; cancelled, refunded or failed orders are removed.
* WooCommerce pull (Sync button + daily Vercel Cron at 00:30 UTC / 06:00 Colombo, last
  14 days): `WOO_BASE_URL`, `WOO_CONSUMER_KEY`, `WOO_CONSUMER_SECRET`, and
  `WOO_ORIGIN_IP` (the HostGator server, 50.6.160.72) so it bypasses Cloudflare while
  still verifying the forestkindbody.com certificate. If HostGator moves the site the
  sync reports the address as unreachable; update `WOO_ORIGIN_IP`.
* Daraz: set `DARAZ_APP_KEY`, `DARAZ_APP_SECRET`, redeploy, then use the authorisation
  link on the Imports page and paste the code back. Tokens are kept in the database.

## Invoicing

The counter and ledger live in the database. Issuing locks the counter row, writes
the ledger row and advances the counter in one transaction, so the hosted page and
the laptop console (which uses the database whenever `.env` has `DATABASE_URL`)
never issue the same number. Next numbers can only be set above the last issued.
Issued invoices can be downloaded again as PDF from `/invoices`.

## Local console

`py pipeline/console.py` loads `.env`. With `DATABASE_URL` set it reads and writes
the shared database and keeps `output/sales_lines.csv` refreshed as an export for
`report.py`; without it, everything stays on the local CSV as before.
