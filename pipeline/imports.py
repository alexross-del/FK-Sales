"""
Portal back end for imports and syncs (used by pos_http.py).

Uploads are parsed in memory: the bytes are written to a private temporary
file only because the spreadsheet readers need a path, and that file is deleted
before the response is sent. Nothing from the upload is stored except the
canonical sales rows (no customer names, phones or addresses are read).

    preview_upload(name, data)   -> what would be added / replaced (dry run)
    commit_upload(name, data)    -> same, written to the database
    sync_woocommerce()           -> pull recent paid orders from the website API
    sync_daraz()                 -> pull recent orders from the Daraz Open Platform
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "adapters"))
import inbox  # noqa: E402
import salesdb  # noqa: E402
from common import append_sku_map, record_unmapped  # noqa: E402

MAX_UPLOAD_BYTES = 4 * 1024 * 1024        # Vercel rejects request bodies over 4.5 MB
ALLOWED_EXT = (".xlsx", ".xlsm", ".csv", ".json")
CHANNEL_LABELS = {"odel": "Odel", "ubereats": "Uber Eats", "daraz": "Daraz",
                  "woocommerce": "Website (WooCommerce)", "retail": "FK store (POS)"}


class ImportError_(ValueError):
    """A problem the user can fix (wrong file, too big, not configured)."""


def _safe_name(name: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    stem, ext = os.path.splitext(re.sub(r"[^\w .()+-]", "_", base))
    return (stem[:100] + ext[:10]) or "upload"


def _parse_upload(name: str, data: bytes):
    name = _safe_name(name)
    ext = os.path.splitext(name)[1].lower()
    if ext == ".xls":
        raise ImportError_("Old .xls files are not supported here. Open the file in Excel "
                           "and save it as .xlsx, then upload that.")
    if ext not in ALLOWED_EXT:
        raise ImportError_(f"Unsupported file type '{ext or '?'}'. Upload the export as "
                           f"{', '.join(ALLOWED_EXT)}.")
    if not data:
        raise ImportError_("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ImportError_(f"The file is {len(data) / 1048576:.1f} MB; the limit is "
                           f"{MAX_UPLOAD_BYTES // 1048576} MB. Export a shorter date range.")
    fd, path = tempfile.mkstemp(suffix=ext, prefix="fk_upload_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            channel = inbox.detect(path)
        except Exception as e:  # unreadable / corrupt
            raise ImportError_(f"Could not read the file ({type(e).__name__}).")
        if channel is None:
            raise ImportError_("This file was not recognised as an Odel, Uber Eats, Daraz "
                               "or WooCommerce export.")
        if channel == "ubereats_summary":
            raise ImportError_("This is the Uber Eats payout summary. Download the order "
                               "(item-level) report instead.")
        lines, learned, unmapped, excluded = inbox.parse_file(channel, path)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return name, channel, lines, learned, unmapped, excluded


def _result(name, channel, lines, unmapped, excluded, res):
    return {"ok": True, "file": name, "channel": channel,
            "channel_label": CHANNEL_LABELS.get(channel, channel),
            "parsed": len(lines), "excluded": excluded,
            "unmapped": sorted(set(u for u in unmapped if u))[:50], **res}


def preview_upload(name: str, data: bytes) -> dict:
    name, channel, lines, _learned, unmapped, excluded = _parse_upload(name, data)
    res = salesdb.ingest(lines, source=f"upload: {name}", dry_run=True)
    return _result(name, channel, lines, unmapped, excluded, res)


def commit_upload(name: str, data: bytes) -> dict:
    name, channel, lines, learned, unmapped, excluded = _parse_upload(name, data)
    append_sku_map(learned)
    res = salesdb.ingest(lines, source=f"upload: {name}")
    record_unmapped(channel, unmapped)
    if channel == "woocommerce":
        salesdb.apply_payment_fees(salesdb.get_payment_fees())
        _store_attribution_from_json(data)
    return _result(name, channel, lines, unmapped, excluded, res)


def _store_attribution_from_json(data: bytes) -> int:
    import json
    import woocommerce
    try:
        orders = json.loads(data)
    except ValueError:
        return 0
    if isinstance(orders, dict):
        orders = orders.get("orders") or [orders]
    return salesdb.upsert_attribution([woocommerce.attribution(o) for o in orders
                                       if isinstance(o, dict)])


# ---------------------------------------------------------------------------
# API syncs
# ---------------------------------------------------------------------------
def sync_woocommerce(days: int | None = None, source: str = "API sync") -> dict:
    import woocommerce
    cfg = woocommerce.env_config()
    if not cfg:
        raise ImportError_("WooCommerce is not configured. Add WOO_BASE_URL, WOO_CONSUMER_KEY "
                           "and WOO_CONSUMER_SECRET in Vercel (Settings > Environment "
                           "Variables), then redeploy.")
    if days:
        cfg["days_back"] = int(days)
    after = datetime.now(timezone.utc) - timedelta(days=int(cfg["days_back"]))
    cfg["after"] = after.strftime("%Y-%m-%dT%H:%M:%S")
    cfg["attempts"] = 2
    t0 = time.time()
    try:
        orders = woocommerce.fetch_orders(cfg)
    except RuntimeError as e:          # Cloudflare challenge is raised as RuntimeError
        salesdb.log_sync("woocommerce", "API sync FAILED: Cloudflare challenge")
        raise ImportError_("Cloudflare on the website blocked this pull, as expected while its "
                           "challenge is on. New orders still arrive through the webhook; to "
                           "test that, update an order in WooCommerce.") from None
    except Exception as e:
        code = getattr(e, "code", None)
        if code is None and cfg.get("origin_ip"):
            salesdb.log_sync("woocommerce", "API sync FAILED: server address unreachable")
            raise ImportError_(f"Could not reach the website's server at {cfg['origin_ip']} "
                               f"({type(e).__name__}). HostGator may have moved the site; "
                               f"update WOO_ORIGIN_IP. The webhook is unaffected.") from None
        msg = {401: "the API key was rejected (check WOO_CONSUMER_KEY / SECRET)",
               403: "access forbidden (403); probably the hosting firewall",
               404: "the REST API was not found (check WOO_BASE_URL)"}.get(code, str(e))
        salesdb.log_sync("woocommerce", f"API sync FAILED: {str(code or type(e).__name__)}")
        raise ImportError_(f"WooCommerce sync failed: {msg}") from None
    lines, unmapped, unpaid = woocommerce.parse_orders(orders)
    res = salesdb.ingest(lines, source=f"woocommerce {source} ({len(orders)} orders, "
                                       f"last {cfg['days_back']} days)")
    record_unmapped("woocommerce", unmapped)
    salesdb.apply_payment_fees(salesdb.get_payment_fees())
    salesdb.upsert_attribution([woocommerce.attribution(o) for o in orders])
    paid_ids = {str(o.get("id")) for o in orders} - {str(u[0]) for u in unpaid}
    waiting = [{"id": str(oid), "status": st} for oid, st in unpaid][:20]
    return {**_result("API", "woocommerce", lines, unmapped, len(unpaid), res),
            "orders": len(orders), "paid_orders": len(paid_ids), "not_paid": waiting,
            "seconds": round(time.time() - t0, 1)}


def backfill_woo_attribution() -> dict:
    """Read the source of every past website order (all statuses, all dates) and store
    it. Only attribution is written; sales rows are not touched."""
    import woocommerce
    cfg = woocommerce.env_config()
    if not cfg:
        raise ImportError_("WooCommerce is not configured.")
    cfg.update(days_back=None, after=None, attempts=2, statuses=["any"],
               fields=["id", "status", "date_created", "date_paid", "meta_data"])
    t0 = time.time()
    try:
        orders = woocommerce.fetch_orders(cfg)
    except Exception as e:
        raise ImportError_(f"Could not read past orders from the website "
                           f"({getattr(e, 'code', None) or type(e).__name__}).") from None
    rows = [woocommerce.attribution(o) for o in orders]
    stored = salesdb.upsert_attribution(rows)
    with_data = sum(1 for r in rows if r and r["source_type"] not in ("", "none"))
    first = min((r["order_date"] for r in rows if r and r["source_type"] not in ("", "none")
                 and r["order_date"]), default="")
    salesdb.log_sync("woocommerce", f"attribution backfill: {len(orders)} orders, "
                                    f"{with_data} with a source")
    return {"ok": True, "orders": len(orders), "with_source": with_data, "stored": stored,
            "first_with_source": first, "seconds": round(time.time() - t0, 1)}


SITE_PAGES_KEY = "woo_site_pages"


def site_pages() -> dict | None:
    return salesdb.get_setting(SITE_PAGES_KEY)


def refresh_site_pages() -> dict:
    """Read the shop's categories and products (for the link builder) and cache them."""
    import woocommerce
    cfg = woocommerce.env_config()
    if not cfg:
        raise ImportError_("WooCommerce is not configured.")
    try:
        pages = woocommerce.fetch_site_pages(cfg)
    except Exception as e:
        raise ImportError_(f"Could not read the shop's pages "
                           f"({getattr(e, 'code', None) or type(e).__name__}).") from None
    pages["fetched_at"] = salesdb._now()
    salesdb.set_setting(SITE_PAGES_KEY, pages)
    return {"ok": True, **pages}


def daraz_auth_url() -> str | None:
    import urllib.parse
    import daraz
    cfg = daraz.load_config()
    if not cfg:
        return None
    q = urllib.parse.urlencode({"response_type": "code", "force_auth": "true",
                                "redirect_uri": cfg["redirect_uri"], "client_id": cfg["app_key"]})
    return f"{cfg.get('auth_base', 'https://api.daraz.lk').rstrip('/')}/oauth/authorize?{q}"


def daraz_status() -> dict:
    import daraz
    cfg = daraz.load_config()
    if not cfg:
        return {"configured": False, "authorised": False}
    return {"configured": True, "authorised": bool(cfg.get("refresh_token")),
            "auth_url": daraz_auth_url(), "redirect_uri": cfg.get("redirect_uri", "")}


def daraz_exchange_code(code: str) -> dict:
    import daraz
    cfg = daraz.load_config()
    if not cfg:
        raise ImportError_("Daraz is not configured (DARAZ_APP_KEY / DARAZ_APP_SECRET).")
    code = (code or "").strip()
    m = re.search(r"[?&]code=([^&\s]+)", code)     # accept the whole redirect URL too
    if m:
        code = m.group(1)
    if not re.fullmatch(r"[\w-]{4,200}", code):
        raise ImportError_("That does not look like a Daraz authorisation code.")
    try:
        daraz.exchange_code(cfg, code)
    except Exception as e:
        raise ImportError_(f"Daraz rejected the code: {e}") from None
    return {"ok": True}


def sync_daraz(source: str = "API sync") -> dict:
    import daraz
    cfg = daraz.load_config()
    if not cfg:
        raise ImportError_("The Daraz API is not configured. Add DARAZ_APP_KEY and "
                           "DARAZ_APP_SECRET in Vercel, redeploy, then authorise below.")
    if not cfg.get("refresh_token"):
        raise ImportError_("Daraz is configured but not authorised yet: open the "
                           "authorisation link below, approve, and paste the code back.")
    t0 = time.time()
    try:
        daraz._ensure_token(cfg)
        orders = daraz.fetch_orders(cfg)
        lines, unmapped, skipped = daraz.parse(cfg, orders, require_valid=True, pause=0.1)
    except Exception as e:
        salesdb.log_sync("daraz", f"API sync FAILED: {type(e).__name__}")
        raise ImportError_(f"Daraz sync failed: {e}") from None
    res = salesdb.ingest(lines, source=f"daraz {source} ({len(orders)} orders, "
                                       f"last {cfg.get('days_back', 60)} days)")
    record_unmapped("daraz", unmapped)
    return {**_result("API", "daraz", lines, unmapped, len(skipped), res),
            "orders": len(orders), "seconds": round(time.time() - t0, 1)}


# ---------------------------------------------------------------------------
# WooCommerce webhook (the website pushes orders to us; no Cloudflare involved)
# ---------------------------------------------------------------------------
WOO_DROP_STATUSES = ("cancelled", "refunded", "failed", "trash", "pending")
WOO_SALE_STATUSES = ("processing", "completed", "on-hold")


def woo_webhook(headers, raw: bytes) -> tuple:
    """Handle POST /api/woo/webhook. Returns (http_status, json_obj).

    WooCommerce signs every delivery: X-WC-Webhook-Signature is
    base64(HMAC-SHA256(secret, raw body)); unsigned or wrongly signed requests
    are refused. When a webhook is first saved WooCommerce sends a ping
    (form body "webhook_id=N") which only needs a 200.
    """
    import base64
    import hashlib
    import hmac
    import json
    secret = os.environ.get("WOO_WEBHOOK_SECRET", "")
    if not secret:
        return 503, {"ok": False, "error": "WOO_WEBHOOK_SECRET is not set"}
    sig = headers.get("X-WC-Webhook-Signature") or ""
    if not sig:
        if re.fullmatch(rb"webhook_id=\d+", (raw or b"").strip()):
            return 200, {"ok": True, "ping": True}
        return 401, {"ok": False, "error": "missing signature"}
    good = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
    if not hmac.compare_digest(sig.strip(), good):
        return 401, {"ok": False, "error": "bad signature"}
    try:
        order = json.loads(raw)
    except ValueError:
        return 400, {"ok": False, "error": "body is not JSON"}
    if not isinstance(order, dict) or not order.get("id"):
        return 200, {"ok": True, "ignored": "not an order"}

    import woocommerce
    oid = str(order["id"])
    status = (order.get("status") or "").lower()
    try:
        salesdb.upsert_attribution([woocommerce.attribution(order)])
    except Exception:          # attribution is extra; never block the sale itself
        import traceback
        traceback.print_exc()
    if status in WOO_DROP_STATUSES:
        n = salesdb.remove_order("woocommerce", oid, f"woocommerce webhook: order {oid} {status}")
        return 200, {"ok": True, "order": oid, "status": status, "removed": n}
    if status not in WOO_SALE_STATUSES:
        return 200, {"ok": True, "order": oid, "status": status, "ignored": "not a sale"}
    lines, unmapped, unpaid = woocommerce.parse_orders([order])
    if not lines:
        return 200, {"ok": True, "order": oid, "ignored": "no line items"}
    res = salesdb.ingest(lines, source=f"woocommerce webhook: order {oid}")
    record_unmapped("woocommerce", unmapped)
    if res["changed"]:
        salesdb.apply_payment_fees(salesdb.get_payment_fees())
    return 200, {"ok": True, "order": oid, "added": res["added"],
                 "replaced": res["replaced"], "skipped": res["skipped"]}
