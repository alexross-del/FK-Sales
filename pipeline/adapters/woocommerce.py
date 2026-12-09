"""
WooCommerce adapter.

Pulls orders straight from the WooCommerce REST API of the FK website -- this
is the one channel that can be fully automated (no manual export).

CREDENTIALS: never pass keys in chat. Create pipeline/config/woocommerce.json
(copy woocommerce.example.json) and fill in:

    {
      "base_url": "https://shop.example.com",
      "consumer_key": "ck_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
      "consumer_secret": "cs_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
      "statuses": ["completed", "processing"],
      "days_back": 90
    }

Generate a READ-ONLY key in WooCommerce: WP Admin > WooCommerce > Settings >
Advanced > REST API > Add key (Permissions: Read). Keep that file off any share.

Offline / testing: any *.json files dropped in data/incoming/woocommerce/
(a saved array of WooCommerce order objects) are parsed too -- handy for
validating without hitting the live store.

Mapping (all ex-tax, per order line item):
    sku          = line_item.sku  (auto if the Woo SKU is the FK master SKU;
                   otherwise resolved via sku_map, else queued to unmapped)
    gross_amount = line_item.subtotal          (before line discount)
    discount     = subtotal - total            (line-level discount)
    tax          = line_item.total_tax
    fees         = 0   (own website; payment-gateway fees aren't in order data)
    net_amount   = line_item.total             (= gross - discount)
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Browser-like UA — some hosts' bot-protection 403s non-browser agents.
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 FK-sales-pipeline")
# Statuses to retry on (transient WAF / rate-limit / upstream hiccups).
_RETRY_CODES = {403, 408, 429, 500, 502, 503, 504}

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from common import (  # noqa: E402
    SalesLine, INCOMING, OUTPUT, UNMAPPED, num, iso_date, now_iso,
    append_sales_lines, load_sku_map, record_unmapped, extract_fk_sku,
)

CHANNEL = "woocommerce"
LOCATION = "Online (website)"
CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "config", "woocommerce.json")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _ssl_context():
    import ssl
    return ssl.create_default_context()      # full certificate + hostname checks


def _pinned_opener(origin_ip: str):
    """urllib opener that connects to `origin_ip` (the web server itself, behind
    Cloudflare) while still sending SNI/Host for the real hostname and verifying
    the certificate against that hostname. Same as curl --resolve."""
    import http.client
    import socket

    class PinnedHTTPS(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection((origin_ip, self.port or 443), self.timeout)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)

    class Handler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(PinnedHTTPS, req, context=_ssl_context())

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), Handler)


def _get(url, key, secret, attempts=5, extra_headers=None, origin_ip=None):
    """GET with retry+backoff. Note: this host sits behind Cloudflare, which can
    serve a JS bot-challenge ('Just a moment…') that a script can't solve — that
    shows up as a 403. The real fix is a Cloudflare rule that lets the REST API
    through (see README); `extra_headers` carries the shared-secret header such a
    rule can match on."""
    token = base64.b64encode(f"{key}:{secret}".encode()).decode()
    last = None
    for i in range(attempts):
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Basic {token}")
        req.add_header("User-Agent", _UA)
        req.add_header("Accept", "application/json")
        for hk, hv in (extra_headers or {}).items():
            req.add_header(hk, hv)
        try:
            opener = _pinned_opener(origin_ip) if origin_ip else urllib.request.build_opener()
            with opener.open(req, timeout=60) as resp:
                return json.loads(resp.read().decode()), resp.headers
        except urllib.error.HTTPError as e:
            last = e
            server = (e.headers.get("Server") or "").lower()
            body = b""
            try:
                body = e.read(400)
            except Exception:
                pass
            if e.code == 403 and ("cloudflare" in server or b"Just a moment" in body):
                raise RuntimeError(
                    "blocked by the Cloudflare bot challenge (not a WooCommerce or key "
                    "problem). See README 'WooCommerce API blocked by Cloudflare'.")
            if e.code in _RETRY_CODES and i < attempts - 1:
                wait = 2 * (2 ** i)  # 2, 4, 8, 16s
                print(f"[woocommerce] HTTP {e.code}; retry {i+1}/{attempts-1} in {wait}s")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            if i < attempts - 1:
                time.sleep(2 * (2 ** i)); continue
            raise
    if last:
        raise last


def fetch_orders(cfg):
    base = cfg["base_url"].rstrip("/")
    statuses = ",".join(cfg.get("statuses", ["completed", "processing"]))
    params = {"per_page": "100", "status": statuses, "orderby": "date", "order": "desc"}
    if cfg.get("fields"):
        params["_fields"] = ",".join(cfg["fields"])     # smaller responses
    days = cfg.get("days_back")
    if days:
        # ISO 8601 'after' filter; computed by the caller and passed in cfg
        if cfg.get("after"):
            params["after"] = cfg["after"]
    orders, page = [], 1
    while True:
        params["page"] = str(page)
        url = f"{base}/wp-json/wc/v3/orders?" + urllib.parse.urlencode(params)
        batch, headers = _get(url, cfg["consumer_key"], cfg["consumer_secret"],
                              attempts=int(cfg.get("attempts", 5)),
                              extra_headers=cfg.get("extra_headers"),
                              origin_ip=cfg.get("origin_ip"))
        if not batch:
            break
        orders.extend(batch)
        total_pages = int(headers.get("X-WP-TotalPages", page))
        if page >= total_pages:
            break
        page += 1
        time.sleep(1)  # be gentle with the host's bot-protection
    return orders


# ---------------------------------------------------------------------------
# Parsing (shared by API and offline JSON)
# ---------------------------------------------------------------------------
# Orders with these statuses are never sales: cancelled, refunded, failed, deleted, or
# "pending payment" (the customer never finished checkout).
NOT_SALE_STATUSES = ("cancelled", "refunded", "failed", "trash", "pending",
                     "checkout-draft", "draft")


def parse_orders(orders, require_paid=False):
    """Every posted order counts as a sale (staff rarely mark orders paid), except the
    NOT_SALE_STATUSES. require_paid=True restores the stricter rule: a payment date
    or 'completed' is needed."""
    sku_map = load_sku_map()
    lines, unmapped = [], []
    skipped_unpaid = []
    ingested = now_iso()
    for o in orders:
        oid = str(o.get("id", "")).strip()
        status = (o.get("status") or "").strip()
        paid_ts = o.get("date_paid") or o.get("date_paid_gmt")
        is_paid = bool(paid_ts) or status == "completed"
        if status.lower() in NOT_SALE_STATUSES or (require_paid and not is_paid):
            skipped_unpaid.append((oid, status))
            continue
        odate = iso_date(paid_ts or o.get("date_created") or "")
        currency = o.get("currency", "LKR")
        pay = str(o.get("payment_method_title") or o.get("payment_method") or "").strip()
        for li in o.get("line_items", []):
            name = (li.get("name") or "").strip()
            raw_sku = (li.get("sku") or "").strip()
            prod_name = name
            # Resolve to an FK master SKU:
            #   1) Woo SKU is already FK-formatted -> use it
            #   2) sku_map alias by Woo SKU, then by product name
            #   3) neither -> ingest under the Woo SKU but flag it for mapping
            if extract_fk_sku(raw_sku):
                sku = raw_sku
            else:
                m = (sku_map.get((CHANNEL, raw_sku.lower())) if raw_sku else None) \
                    or sku_map.get((CHANNEL, name.lower()))
                if m:
                    sku = m["master_sku"]
                    prod_name = m.get("product_name") or name
                else:
                    sku = raw_sku          # keep source id so nothing is lost
                    unmapped.append(raw_sku or name)

            subtotal = num(li.get("subtotal"))     # ex-tax, before discount
            total = num(li.get("total"))           # ex-tax, after discount
            discount = round(subtotal - total, 2)
            lines.append(SalesLine(
                channel=CHANNEL,
                order_id=oid,
                order_date=odate,
                location=LOCATION,
                sku=sku,
                product_name=prod_name,
                quantity=num(li.get("quantity")) or 1.0,
                currency=currency,
                gross_amount=round(subtotal, 2),
                tax=round(num(li.get("total_tax")), 2),
                discount=discount if discount > 0 else 0.0,
                fees=0.0,                       # payment-method fees applied by apply_payment_fees()
                net_amount=round(total, 2),
                order_status=status,
                payment_method=pay,
                source_file=f"woocommerce_api (order {oid})",
                ingested_at=ingested,
            ))
    return lines, unmapped, skipped_unpaid


# ---------------------------------------------------------------------------
# Payment-method fees (recompute over the store — editable from the console)
# ---------------------------------------------------------------------------
PAYMENT_BUCKETS = ["Cash", "Card", "Koko", "Bank transfer"]


def normalize_payment(pm):
    """Map a WooCommerce payment-method title to one of PAYMENT_BUCKETS."""
    p = (pm or "").lower()
    if "koko" in p:
        return "Koko"
    if any(k in p for k in ("card", "credit", "debit", "visa", "master", "stripe",
                            "payhere", "amex")):
        return "Card"
    if "cash" in p or "cod" in p:
        return "Cash"
    if "bank" in p or "transfer" in p or "bacs" in p:
        return "Bank transfer"
    return "Other"


def apply_payment_fees(fees):
    """Recompute WooCommerce rows' fees/net from a {bucket: pct} table. Runs over
    the whole store so it's idempotent and takes effect without a re-sync."""
    import csv
    from common import SALES_LINES, db_backend  # local import to avoid cycles
    if db_backend():
        import salesdb
        salesdb.apply_payment_fees(fees)
        return
    if not os.path.exists(SALES_LINES):
        return
    fees = {k: float(v or 0) for k, v in (fees or {}).items()}
    with open(SALES_LINES, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
        header = rows[0].keys() if rows else []
    if not rows:
        return
    for r in rows:
        if r["channel"] != CHANNEL:
            continue
        base = num(r["gross_amount"]) - num(r["discount"])   # net before fee
        pct = fees.get(normalize_payment(r.get("payment_method", "")), 0)
        fee = round(base * pct / 100, 2)
        r["fees"] = fee
        r["net_amount"] = round(base - fee, 2)
    with open(SALES_LINES, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(header))
        w.writeheader()
        w.writerows(rows)


def _write_unmapped(items):
    record_unmapped(CHANNEL, items)


def env_config():
    """Hosted config from env vars: WOO_BASE_URL, WOO_CONSUMER_KEY,
    WOO_CONSUMER_SECRET, optional WOO_EXTRA_HEADERS (JSON), WOO_DAYS_BACK and
    WOO_ORIGIN_IP (connect to the web server directly, bypassing Cloudflare)."""
    base = os.environ.get("WOO_BASE_URL", "").strip()
    key = os.environ.get("WOO_CONSUMER_KEY", "").strip()
    secret = os.environ.get("WOO_CONSUMER_SECRET", "").strip()
    if not (base and key and secret):
        return None
    extra = {}
    if os.environ.get("WOO_EXTRA_HEADERS", "").strip():
        extra = json.loads(os.environ["WOO_EXTRA_HEADERS"])
    origin = os.environ.get("WOO_ORIGIN_IP", "").strip() or None
    if origin:
        import ipaddress
        ipaddress.ip_address(origin)          # refuse anything that is not an IP
    return {"base_url": base, "consumer_key": key, "consumer_secret": secret,
            "origin_ip": origin,
            "statuses": ["completed", "processing", "on-hold"], "extra_headers": extra,
            "days_back": int(os.environ.get("WOO_DAYS_BACK", "60") or 60)}


def _load_config():
    if not os.path.exists(CONFIG):
        return None
    with open(CONFIG, encoding="utf-8") as fh:
        cfg = json.load(fh)
    # resolve days_back -> an ISO 'after' cutoff, without importing time-of-day
    # (kept simple: if days_back set, the API returns recent orders; dedup on append)
    return cfg


def run():
    orders, source = [], None

    # 1) offline JSON drops (also used for testing)
    folder = os.path.join(INCOMING, CHANNEL)
    os.makedirs(folder, exist_ok=True)
    json_files = [f for f in os.listdir(folder) if f.lower().endswith(".json")]
    for f in json_files:
        with open(os.path.join(folder, f), encoding="utf-8") as fh:
            data = json.load(fh)
        orders.extend(data if isinstance(data, list) else data.get("orders", []))
    if json_files:
        source = f"{len(json_files)} local JSON file(s)"

    # 2) live API
    cfg = _load_config()
    if cfg and cfg.get("consumer_key", "").startswith(("ck_", "CK_")):
        try:
            api_orders = fetch_orders(cfg)
            orders.extend(api_orders)
            source = (source + " + API" if source else
                      f"API ({len(api_orders)} orders)")
        except Exception as e:  # network / auth errors shouldn't kill the run
            print(f"[woocommerce] API fetch failed: {e}")
    elif not json_files:
        print("[woocommerce] no config and no JSON drops -- skipping. "
              f"Create {os.path.relpath(CONFIG, os.path.dirname(folder))} to enable.")
        return

    require_paid = cfg.get("require_paid", False) if cfg else False
    lines, unmapped, skipped = parse_orders(orders, require_paid=require_paid)
    written = append_sales_lines(lines, source=f"woocommerce {source}")
    from common import db_backend
    if db_backend():
        import salesdb
        fees = salesdb.get_payment_fees()
    else:
        fees = (cfg or {}).get("payment_fees", {})
    apply_payment_fees(fees)   # apply any per-method fees
    _write_unmapped(unmapped)
    print(f"[woocommerce] source: {source}. parsed {len(lines)} lines, "
          f"{written} new, {len(set(unmapped))} product(s) needing a SKU map")
    if skipped:
        shown = ", ".join(f"#{oid}({st})" for oid, st in skipped[:8])
        print(f"[woocommerce] excluded {len(skipped)} unpaid order(s): {shown}")
    if unmapped:
        print(f"[woocommerce] -> add SKUs in {os.path.relpath(UNMAPPED, OUTPUT)}")


if __name__ == "__main__":
    run()


# ---------------------------------------------------------------------------
# Order attribution (WooCommerce 8.5+ stores where each order came from as
# _wc_order_attribution_* order meta). Only marketing fields are read; the
# customer's user agent and anything personal are ignored.
# ---------------------------------------------------------------------------
_ATTR = "_wc_order_attribution_"
_SOCIAL = (("instagram", "Instagram"), ("facebook", "Facebook"), ("fb", "Facebook"),
           ("tiktok", "TikTok"), ("whatsapp", "WhatsApp"), ("wa.me", "WhatsApp"),
           ("youtube", "YouTube"), ("pinterest", "Pinterest"), ("linkedin", "LinkedIn"),
           ("t.co", "X / Twitter"), ("twitter", "X / Twitter"))
_SEARCH = ("google", "bing", "yahoo", "duckduckgo", "yandex", "baidu", "ecosia")
_PAID = ("cpc", "ppc", "paid", "paidsocial", "paid_social", "paid-social", "ads", "ad",
         "boost", "boosted", "sponsored", "display")


def _host(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    if "//" not in u:
        u = "//" + u
    try:
        h = (urllib.parse.urlsplit(u).hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


def _path(url: str) -> str:
    try:
        p = urllib.parse.urlsplit((url or "").strip()).path or ""
    except ValueError:
        return ""
    return p[:200]


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def classify_source(source_type: str, utm_source: str, utm_medium: str,
                    referrer_host: str = "") -> tuple:
    """(group, label) for reporting, e.g. ('Instagram', 'Instagram (paid)')."""
    st = (source_type or "").lower()
    src = (utm_source or "").lower().strip()
    med = (utm_medium or "").lower().strip()
    probe = src or (referrer_host or "").lower()
    if not st and not probe:
        return "Unknown", "Unknown"
    if st == "admin":
        return "Admin / manual", "Created in WooCommerce admin"
    if st == "mobile_app":
        return "Mobile app", "WooCommerce mobile app"
    if st == "pos":
        return "Admin / manual", "WooCommerce POS"
    if st == "typein" or probe in ("(direct)", "direct"):
        return "Direct", "Direct (typed in, bookmark or untagged app link)"
    paid = med in _PAID
    for key, name in _SOCIAL:
        # dotted keys (t.co, wa.me) must be the whole host, or "lankapost.com" is X
        hit = (probe == key or probe.endswith("." + key)) if "." in key else key in probe
        if hit:
            return name, f"{name} ({'paid' if paid else 'organic'})"
    if any(k in probe for k in _SEARCH):
        name = next(k for k in _SEARCH if k in probe).capitalize()
        if paid or med == "cpc":
            return "Google Ads" if name == "Google" else "Paid search", f"{name} ads"
        return ("Google search" if name == "Google" else "Other search"), f"{name} search"
    if med in ("email", "newsletter"):
        return "Email", f"Email ({probe or 'unknown'})"
    if st == "referral":
        return "Other websites", f"Referral: {probe}"
    return "Other campaigns", f"{probe or 'unknown'} / {med or '-'}"


def attribution(order: dict):
    """Attribution row for one REST/webhook order, or None if it carries none."""
    meta = {}
    for m in order.get("meta_data") or []:
        k = str(m.get("key") or "")
        if k.startswith(_ATTR):
            meta[k[len(_ATTR):]] = m.get("value")
    oid = str(order.get("id") or "").strip()
    if not oid:
        return None
    st = str(meta.get("source_type") or "").strip()
    utm_source = str(meta.get("utm_source") or "").strip()[:120]
    utm_medium = str(meta.get("utm_medium") or "").strip()[:120]
    utm_campaign = str(meta.get("utm_campaign") or "").strip()[:200]
    ref_host = _host(str(meta.get("referrer") or ""))
    group, label = classify_source(st, utm_source, utm_medium, ref_host)
    paid_ts = order.get("date_paid") or order.get("date_paid_gmt")
    return {
        "channel": CHANNEL, "order_id": oid,
        "order_date": iso_date(paid_ts or order.get("date_created") or ""),
        "status": str(order.get("status") or ""),
        "source_type": st or ("" if meta else "none"),
        "source_group": group, "source_label": label,
        "utm_source": utm_source, "utm_medium": utm_medium, "utm_campaign": utm_campaign,
        "referrer_host": ref_host[:120],
        "device_type": str(meta.get("device_type") or "").strip()[:40],
        "landing_path": _path(str(meta.get("session_entry") or "")),
        "session_pages": _int(meta.get("session_pages")),
        "session_count": _int(meta.get("session_count")),
    }


# ---------------------------------------------------------------------------
# Shop pages for the portal's link builder: categories and published products,
# with their real addresses (no customer data involved).
# ---------------------------------------------------------------------------
def _all_pages(cfg, path, params):
    base = cfg["base_url"].rstrip("/")
    out, page = [], 1
    while True:
        q = dict(params, per_page="100", page=str(page))
        batch, headers = _get(f"{base}{path}?" + urllib.parse.urlencode(q),
                              cfg["consumer_key"], cfg["consumer_secret"], attempts=2,
                              extra_headers=cfg.get("extra_headers"),
                              origin_ip=cfg.get("origin_ip"))
        if not isinstance(batch, list) or not batch:
            break
        out.extend(batch)
        if page >= int(headers.get("X-WP-TotalPages", page) or page) or page >= 20:
            break
        page += 1
    return out


# Section anchors on the shop page (the <div id> of each block), used as
# https://forestkindbody.com/shop/#Shop_Hair_Care. Re-read from the live page on each
# refresh; this list is the fallback if that fails.
SHOP_SECTIONS = ["Shop_Hair_Care", "Shop_Body_Care", "Shop_Skin_Care", "Shop_Gift_Cards"]


def shop_sections(html_text: str) -> list:
    import re
    out = []
    for sid in re.findall(r'id=["\'](Shop_[A-Za-z0-9_-]{1,60})["\']', html_text or ""):
        if sid not in out:
            out.append(sid)
    return out


def _fetch_shop_sections(cfg) -> list:
    url = cfg["base_url"].rstrip("/") + "/shop/"
    req = urllib.request.Request(url)
    req.add_header("User-Agent", _UA)
    req.add_header("Accept", "text/html")
    origin = cfg.get("origin_ip")
    opener = _pinned_opener(origin) if origin else urllib.request.build_opener()
    with opener.open(req, timeout=30) as resp:
        return shop_sections(resp.read(3_000_000).decode("utf-8", "replace"))


def section_label(sid: str) -> str:
    return sid.removeprefix("Shop_").replace("_", " ").replace("-", " ").strip()


def fetch_site_pages(cfg) -> dict:
    base = cfg["base_url"].rstrip("/")
    try:
        sections = _fetch_shop_sections(cfg) or SHOP_SECTIONS
    except Exception:  # noqa: BLE001 - the shop page is optional
        sections = SHOP_SECTIONS
    cats = _all_pages(cfg, "/wp-json/wc/v3/products/categories",
                      {"hide_empty": "true", "_fields": "id,name,slug,parent,count"})
    links = {}
    try:      # the category's real address (WordPress knows the permalink base)
        for c in _all_pages(cfg, "/wp-json/wp/v2/product_cat", {"_fields": "id,link"}):
            links[c.get("id")] = c.get("link")
    except Exception:  # noqa: BLE001 - fall back to WooCommerce's default address
        pass
    by_id = {c["id"]: c for c in cats}

    def default_link(c):
        slugs, cur, guard = [], c, 0
        while cur and guard < 10:
            slugs.insert(0, cur.get("slug") or "")
            cur = by_id.get(cur.get("parent"))
            guard += 1
        return f"{base}/product-category/{'/'.join(slugs)}/"

    categories = [{"id": c["id"], "name": html_unescape(c.get("name") or ""),
                   "parent": c.get("parent") or 0, "count": c.get("count") or 0,
                   "link": links.get(c["id"]) or default_link(c)}
                  for c in cats if (c.get("slug") or "") != "uncategorized"]
    prods = _all_pages(cfg, "/wp-json/wc/v3/products",
                       {"status": "publish", "_fields": "id,name,permalink,categories"})
    products = [{"name": html_unescape(p.get("name") or ""), "link": p.get("permalink") or "",
                 "cats": [c.get("id") for c in p.get("categories") or []]}
                for p in prods if p.get("permalink")]
    return {"shop": f"{base}/shop/", "categories": categories, "products": products,
            "sections": [{"id": sid, "name": section_label(sid), "link": f"{base}/shop/#{sid}"}
                         for sid in sections]}


def html_unescape(s: str) -> str:
    import html as _h
    return _h.unescape(s)
