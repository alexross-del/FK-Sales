# POS API contract (till -> portal)

Version 1, 2026-11-29. Implemented in `pipeline/pos.py` and `pipeline/pos_http.py`,
served on Vercel through `app.py` at the repo root (one WSGI app). Tests are in `tests/test_pos.py`.
If this file and the code disagree, the code wins, and this file should be fixed.

## 1. Endpoints and authentication

Base URL: `https://<vercel-project>.vercel.app`. Use the production URL, because preview
URLs may sit behind Vercel's login.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/pos/sales` | Bulk upsert of sales, returns and voids (every 15 minutes) |
| POST | `/api/pos/reconcile` | Nightly list of one business day's sale IDs and totals |
| POST | `/api/pos/health` | Heartbeat (every 15 minutes) |
| GET | `/api/pos/health` | Connectivity and key check. Returns `store_id` and `terminal_id` for the key. |
| GET | `/api/pos/status` | Portal side only: per-till status and the offline flag. Needs the admin token, not a till key. |

Every till request carries these headers:

```
Authorization: Bearer fkpos_<key_id>.<secret>
Content-Type: application/json
```

- **One key per till.** Keys are created with `py pipeline/pos_keys.py issue FK-CMB-01 T1`,
  which you run on your own machine. The key is shown once.
- **Storage.** The portal stores only a SHA-256 hash in `fk.pos_terminals`. To revoke a key,
  run `pos_keys.py revoke <key_id>`.
- **On the till,** keep the key in a root-only file, for example `/etc/fkpos/key` with
  mode 600. Never put it in the repo, a chat or a log.
- **Identity check.** The key is bound to one `store_id` and `terminal_id`. Every request
  body must carry the same two values, otherwise the portal returns 403.

## 2. POST /api/pos/sales

```json
{
  "store_id": "FK-CMB-01",
  "terminal_id": "T1",
  "sent_at": "2026-11-29T14:15:00+05:30",
  "sales": [ <sale>, ... ]
}
```

### Sale object

| Field | Type | Required | Notes |
|---|---|---|---|
| `sale_id` | string (number accepted) | yes | OSPOS sale id. Up to 64 characters from `A-Z a-z 0-9 . _ -`. Unique per till. |
| `status` | string | yes | `Sale`, `Return` or `Void`. `Sales` is accepted as an alias for `Sale`. Case-insensitive. |
| `original_sale_id` | string | for Return and Void | The `sale_id` being returned or voided. It may belong to an earlier business day. |
| `original_terminal_id` | string | no | Set it when the original sale was rung on a different till in the same store. Defaults to this till. |
| `receipt_no` | string | no | Printed receipt number, e.g. `POS 1234`. |
| `business_date` | string `YYYY-MM-DD` | yes | The till's trading date. Reporting and reconcile use it. |
| `sale_time` | string, ISO 8601 with offset | yes | e.g. `2026-11-29T14:05:09+05:30` |
| `employee` | string | no | Staff name or id. Do not send customer data; any unknown fields are ignored and not stored. |
| `currency` | string | no | Must be `LKR` if present. |
| `discount_total` | number >= 0 | no, default 0 | Sale-level discounts not already in `line_total`. Credit notes go here, not in `payments`. |
| `promotion_total` | number >= 0 | no, default 0 | Sale-level promotions not already in `line_total`. |
| `tax_total` | number >= 0 | yes | VAT contained in `total`. Prices include VAT at 18%. |
| `total` | number >= 0 | yes | Amount paid or refunded, VAT inclusive. Formula below. |
| `items` | array | yes for Sale and Return (non-empty), optional for Void | See below. |
| `payments` | array | expected for Sale and Return | See below. If missing, or not adding up to `total`, the sale is accepted with a warning. |
| `training` | boolean | no | If `true`, the sale is rejected. Training sales must never be sent. |

`total` = sum(`items[].line_total`) - `discount_total` - `promotion_total`

**Item**

| Field | Type | Required | Notes |
|---|---|---|---|
| `sku` | string | strongly recommended | OSPOS `item_number`, the barcode. Should match the website SKU (`FK-XXX-YYY-NN`). If missing, the sale is accepted with a warning. |
| `name` | string | yes | |
| `qty` | number > 0 | yes | Always positive, including on returns. |
| `unit_price` | number >= 0 | yes | VAT inclusive. |
| `discount` | number >= 0 | no, default 0 | Line-level discount. |
| `line_total` | number >= 0 | yes | `qty * unit_price - discount` |

**Payment**

| Field | Type | Required | Notes |
|---|---|---|---|
| `method` | string | yes | `Cash`, `Credit Card`, `Debit Card`, `Card` (type unknown), `LankaQR` or `Gift Card` (vouchers). Matched case-insensitively and stored in this spelling. Other values are accepted with a warning. |
| `amount` | number >= 0 | yes | Net of change given, so payments add up to `total`. For a Return, this is the refund. |

**VAT in the sales figures.** The portal keeps VAT in till sales (gross = `line_total`,
net = gross minus the sale's discount and promotion share), the same as the website and
Daraz. `tax_total` is stored with the till record and shown on the day check, but is not
taken off the figures. Uber Eats is the one channel reported excluding VAT.

**Signs.** All amounts are positive. The `status` field decides the direction: the portal
stores a Return as negative quantity and value, and a Void contributes nothing.

### Example (one sale, one return, one void)

```json
{
  "store_id": "FK-CMB-01",
  "terminal_id": "T1",
  "sent_at": "2026-11-29T14:15:00+05:30",
  "sales": [
    {
      "sale_id": "1201",
      "receipt_no": "POS 1201",
      "status": "Sale",
      "business_date": "2026-11-29",
      "sale_time": "2026-11-29T14:05:09+05:30",
      "employee": "Staff 1",
      "discount_total": 500.00,
      "promotion_total": 0,
      "tax_total": 1052.54,
      "total": 6900.00,
      "items": [
        {"sku": "FK-SHP-LR-03", "name": "Shampoo LR", "qty": 2, "unit_price": 2950.00, "discount": 0, "line_total": 5900.00},
        {"sku": "FK-HM-WB-10", "name": "Wash Bar", "qty": 1, "unit_price": 1500.00, "discount": 0, "line_total": 1500.00}
      ],
      "payments": [
        {"method": "Card", "amount": 5000.00},
        {"method": "Cash", "amount": 1900.00}
      ]
    },
    {
      "sale_id": "1202",
      "receipt_no": "POS 1202",
      "status": "Return",
      "original_sale_id": "1150",
      "business_date": "2026-11-29",
      "sale_time": "2026-11-29T14:09:30+05:30",
      "employee": "Staff 1",
      "tax_total": 228.81,
      "total": 1500.00,
      "items": [
        {"sku": "FK-HM-WB-10", "name": "Wash Bar", "qty": 1, "unit_price": 1500.00, "discount": 0, "line_total": 1500.00}
      ],
      "payments": [{"method": "Cash", "amount": 1500.00}]
    },
    {
      "sale_id": "1203",
      "status": "Void",
      "original_sale_id": "1199",
      "business_date": "2026-11-29",
      "sale_time": "2026-11-29T14:12:00+05:30",
      "employee": "Staff 1",
      "tax_total": 0,
      "total": 0
    }
  ]
}
```

## 3. Duplicates and resends

- The unique key is `store_id + terminal_id + sale_id`.
- **A resend replaces the stored copy.** The latest version wins and the sale's report lines
  are rebuilt, so a sale is never counted twice. Resending is always safe.
- Two Return records against the same receipt on one day can be merged on the till. They
  are just Return records, each with its own `sale_id`.
- **Voids.** A Void record marks the original sale voided and removes it from totals. If the
  Void arrives before the original, it is applied when the original arrives. If a resend
  changes the Void record to some other status, the original is restored.

## 4. Responses

HTTP 200 means the batch was processed. Each sale is accepted or rejected individually:

```json
{
  "ok": true,
  "received_at": "2026-11-29T08:45:01Z",
  "received": 3,
  "accepted": ["1201", "1202", "1203"],
  "rejected": [{"sale_id": "1204", "errors": ["business_date must be YYYY-MM-DD"]}],
  "warnings": [{"sale_id": "1201", "warnings": ["items[2] has no sku"]}]
}
```

- **Accepted** sales are stored, including those with warnings. Warnings are cross-checks
  with a 1.00 LKR tolerance: total against the line formula, payments against total, VAT
  against 18%, line arithmetic within 0.05, plus unknown payment methods and missing SKUs.
  They are also stored with the sale.
- **Rejected** sales are not stored. Resending them unchanged gives the same result, so the
  till should log them and flag them for a person rather than retry in a loop.

**Errors.** The whole request fails with `{"ok": false, "error": "..."}`:

| Status | Meaning | Till action |
|---|---|---|
| 400 | Body is not JSON, or `sales` is not a list | Fix the client, do not retry |
| 401 | Missing, malformed, unknown or revoked key | Stop and alert |
| 403 | `store_id`/`terminal_id` don't match the key | Stop and alert |
| 413 | More than 200 sales, or body over 4 MB | Split the batch |
| 415 | `Content-Type` is not `application/json` | Fix the client |
| 5xx, timeout, network error | Temporary failure (e.g. the database) | Keep the queue and retry with backoff (1, 2, 4, 8, 15 minutes and so on) |

## 5. Limits

- Up to 200 sales per request, and up to 500 items per sale.
- The body can be up to 4 MB (Vercel's limit is 4.5 MB).
- Set the till's HTTP timeout to 30 seconds. Requests normally finish in well under a second.
  The functions run in Singapore (`sin1`), next to the database.
- The health payload can be up to 16 KB.

## 6. POST /api/pos/reconcile

Send this nightly, once per till and business day. It can also be re-sent for earlier days.

```json
{
  "store_id": "FK-CMB-01",
  "terminal_id": "T1",
  "business_date": "2026-11-29",
  "sale_count": 3,
  "sales": [
    {"sale_id": "1201", "status": "Sale",   "total": 6900.00},
    {"sale_id": "1202", "status": "Return", "total": 1500.00},
    {"sale_id": "1203", "status": "Void",   "total": 0}
  ]
}
```

- `sales` lists every record that still exists on the till for that `business_date`,
  including Void records. `sale_count` must equal its length. A Void entry may carry
  `original_sale_id`; if it does not, the original is taken from a `<n>-void` id, or from
  the Void record the portal already holds.
- **Missing.** A sale the till has but the portal doesn't appears in `missing`. The till
  should resend it through `/api/pos/sales`.
- **Mismatched.** A sale whose status or total differs appears in `mismatched`. The till
  should resend it.
- **Deleted on the till.** A Sale or Return the portal has but the till no longer lists is
  voided on the portal, with reason `reconcile:<date>`, and appears in `voided`. If it
  reappears in a later reconcile or resend, it is restored and appears in `restored`.
- **Safety guard.** If more than half of the day's live portal sales would be voided, the
  portal voids nothing and lists them in `voids_held`. This protects against a bug sending
  an empty list. To void them anyway, send `"allow_bulk_void": true`.

Response:

```json
{
  "ok": true, "business_date": "2026-11-29", "till_count": 3, "portal_count": 3,
  "missing": [], "mismatched": [], "voided": [], "restored": [], "voids_held": [],
  "till_net_total": 5400.00, "portal_net_total": 5400.00, "in_sync": true
}
```

Net totals are Sales minus Returns, excluding Voids and voided sales. On the till side, a
Sale or Return that has a Void in the same list (a deleted sale) is left out too, so a day
with a deleted sale still reports `in_sync: true`.

## 7. Stores and channels

- `fk.stores` holds `store_id` (e.g. `FK-CMB-01`), `name`, `timezone` (`Asia/Colombo`),
  `currency`, `channel` (`retail`), and `trading_open`/`trading_close` (default
  `10:00`/`22:00`).
- `fk.pos_terminals` holds one row per key: `store_id`, `terminal_id`, `last_seen` (last
  sales or reconcile push) and `last_health_at`.
- Every POS item becomes a canonical `sales_lines` row with `channel = retail`,
  `order_id = "<store_id>:<terminal_id>:<sale_id>"` and `location = store_id`. It is
  stored ex-VAT like the other channels: gross = line_total / 1.18, sale-level discounts
  are allocated pro rata, `tax` is the VAT actually paid, and net = gross - discount.

## 8. POST /api/pos/health (heartbeat)

Send this every 15 minutes, independently of sales.

```json
{
  "store_id": "FK-CMB-01",
  "terminal_id": "T1",
  "sent_at": "2026-11-29T14:15:00+05:30",
  "last_sale_at": "2026-11-29T14:05:09+05:30",
  "last_backup_at": "2026-11-29T02:00:00+05:30",
  "last_backup_ok": true,
  "last_mall_submission": {"business_date": "2026-11-28", "state": "accepted", "http_status": 200, "message": ""},
  "disk_free_gb": 21.4,
  "printer_ok": true,
  "fkmall_version": "0.3.1"
}
```

- `store_id` and `terminal_id` are required and must match the key. All other fields are
  stored as sent.
- The response is `{"ok": true, "received_at": "..."}`.
- **Offline flag.** `GET /api/pos/status` (admin token) marks a till `offline: true` when it
  is inside the store's trading hours and no heartbeat has arrived for 30 minutes.

## 9. Fallback file

There is no CSV upload. The fallback file uses the same JSON as section 2, either one
object per file (`.json`) or one object per line (`.jsonl`). Name files
`<store_id>_<terminal_id>_<business_date>.json`. Import one with:

```
FK_POS_KEY=<till key> py pipeline/pos_import.py FK-CMB-01_T1_2026-11-29.json
```

The import uses the same validation and upsert as the API, so importing a file whose sales
were also sent online changes nothing.

## 10. Invoice ID in the portal

`sale_id` is the number printed on the receipt (`POS 1201`) and the mall `InvoiceId`.
The portal shows it as **Invoice ID** wherever POS sales are listed. Voids and exchanges
sent as `<n>-void` / `<n>-ret` are shown as the base number `<n>` with a Void / Return
label, and returns show `original_sale_id` as **Original invoice**. The Tills page search
accepts `1201`, `POS 1201`, `#1201` or `1201-void` and lists the sale with every void or
return against it. Any new screen (including the mall draft review) should format IDs with
`portal.invoice_ref()` and search with `portal.search_pos_sales()`.

## 11. Not built yet

The mall integration endpoints (`/api/mall/drafts...`) are not built. They are waiting on
the mall API integration plan (section 11) and the `fkmall` reference code.
