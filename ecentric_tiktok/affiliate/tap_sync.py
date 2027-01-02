"""TAP account -> KOC Campaign Product and KOC Affiliate Order Item, plus promotion links at a chosen creator rate.

Uses the partner token this site received itself (tiktok/seller_oauth.start_partner_connect). Nothing runs until that
account is connected, or while KOC Settings.mock_mode is on. Reads are idempotent: the same data writes nothing.

Orders: TikTok filters TAP orders by creation time only, so there are two passes. `run_poll` reads new orders forward from
a cursor. `run_rescan` walks the last 60 days again to pick up settlements and returns. Both work in 6-hour windows,
commit each window with its cursor and stop at a time budget, so a long first run continues on the next schedule.
The rescan reads the last 14 days every night, where settlements and returns happen, and the older days with the time left.
"""
import datetime as dt
import json
import re
import time
from zoneinfo import ZoneInfo

from ecentric_tiktok.affiliate import sync, tap
from ecentric_tiktok.tiktok.client import TikTokApiError

try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

REALM = "TAP"
CAMPAIGN_DT = "KOC Campaign"
PRODUCT_DT = "KOC Campaign Product"
TAP_FIELD = "tiktok_tap_campaign_id"
FROM_FIELD = "tap_campaign_id"  # on a product: the programme it was picked from, when that is not the campaign's own
CATALOG_DT = "KOC Product"  # where an order finds its shop, and the shop its client
SHOP_DT = "TikTok Shop"
DONE_STATUSES = ("Closed",)
SETTLE_MAP = {"CUSTOMER UNPAID": "Unpaid", "PENDING": "Ordered", "FROZEN": "Ordered", "SETTLED": "Settled",
              "INELIGIBLE": sync.INELIGIBLE}  # no commission: delivered or cancelled, TikTok does not say which
WINDOW = dt.timedelta(hours=6)
OVERLAP = dt.timedelta(hours=2)
LOOKBACK = dt.timedelta(days=60)
RECENT = dt.timedelta(days=14)
MAX_PAGES = 200  # of 50 orders, per window
POLL_BUDGET = 8 * 60
RESCAN_BUDGET = 20 * 60
RECENT_BUDGET = 15 * 60  # part of RESCAN_BUDGET: the older days always get the rest
PERFORMANCE_BUDGET = 20 * 60  # about 2,000 products at half a second each; the later runs of a night take the rest
GATEWAY_ROLE = "KOC Portal Gateway"
MAX_LINKS = 20  # per request: one TikTok call each
PRODUCT_PAGES = 100  # pages of one programme's products
NEW_KEY = "ecentric_tiktok_tap_orders_synced_to"
RESCAN_KEY = "ecentric_tiktok_tap_orders_rescanned_to"  # the older days
RECENT_KEY = "ecentric_tiktok_tap_orders_recent_rescanned_to"
PROBE_KEY = "ecentric_tiktok_mcn_probe"
INELIGIBLE_PROBE_KEY = "ecentric_tiktok_ineligible_probe"
LAST_RUN_KEY = "ecentric_tiktok_tap_last_run"
LOCK_KEY = "ecentric_tiktok:tap_sync"
MAX_SAMPLE_PRODUCTS = 20  # per call of sample_requests
MAX_HANDLES = 50  # nicks looked up per call of product_performance
SAMPLE_BUDGET = 40  # seconds, well under the web request limit
PERFORMANCE_KEY = "ecentric_tiktok_tap_performance"  # "1" = read samples, videos and LIVEs every night
PERFORMANCE_RUN_KEY = "ecentric_tiktok_tap_performance_last_run"
PULL_DT = "KOC Link Pull"
VIDEO_DT = "KOC Tracked Video"
SHOWCASE_KEY = "ecentric_tiktok_showcase"  # "1" = follow every day what KOCs did with the links they took
SHOWCASE_RUN_KEY = "ecentric_tiktok_showcase_last_run"
SHOWCASE_BUDGET = 10 * 60
SHOWCASE_EVERY = 20 * 3600  # seconds: a link read this morning waits until tomorrow, one that failed is read at the next start
# The videos of a KOC with a deal count for money: the CRM keeps them waiting (field deal_status) until Ops confirms.
DEAL_STAGES = ("Agreed", "Sample Sent", "Sample Received", "Content Live", "Completed")


# ---------- pure mapping ----------

def map_order(o, tz=sync.DEFAULT_TZ):
    """One tap.normalize_order dict -> KOC Affiliate Order Item values, same name as the seller sync gives the SKU."""
    status = SETTLE_MAP.get(o["settle_status"] or "", "Unpaid")
    if o["fully_returned"]:
        status = "Refunded Cancelled"
    row = {
        "name": f"KORD-{o['order_id']}-{o['sku_id']}",
        "tiktok_order_id": o["order_id"],
        "tiktok_sku_id": o["sku_id"],
        "tiktok_product_id": o["product_id"] or None,
        "winning_realm": REALM,
        "settle_status": status,
        "ordered_qty": o["quantity"],
        "returned_qty": o["quantity"] if status == "Refunded Cancelled" else 0,
        "currency": o["currency"],
        "gross_gmv_amount": round(o["price"] * o["quantity"], 2),
        "settled_nmv_amount": o["commission_base"] if status == "Settled" else 0,
        "creator_commission_amt": o["creator_commission"],
        "partner_commission_amt": o["partner_commission"],
        "order_created_at": sync._ts(o["create_time"], tz),
        "content_type": sync.content_type(o),
        "content_id": str(o["content_id"] or "") or None,
        "_link": {"creator_username": o["creator_username"], "tap_campaign_id": o["campaign_id"]},
    }
    if status == "Settled" and o["settlement_time"]:
        row["order_settled_at"] = sync._ts(o["settlement_time"], tz)
    return row


def product_values(p, existing=None):
    """KOC Campaign Product values. A row that already has a promotion link keeps the rates of that link."""
    out = {"min_price": p["lowest_price"], "max_price": p["highest_price"] or p["lowest_price"]}
    if p["total_commission_pct"] is not None:
        out["total_commission_pct"] = p["total_commission_pct"]
    if not (existing or {}).get("promotion_url"):
        for field in ("creator_commission_pct", "partner_commission_pct"):
            if p[field] is not None:
                out[field] = p[field]
    if existing is None:
        out.update(tiktok_product_id=p["product_id"], product_name=(p["name"] or p["product_id"])[:140])
    return out


def link_rates(total_pct, creator_pct):
    """(creator rate in 0.01 %, partner %) or ValueError. eCentric may keep 0 %: the caller warns."""
    total, creator = float(total_pct or 0), float(creator_pct or 0)
    if total <= 0:
        raise ValueError("The total commission of this product is unknown. Sync the programme first.")
    if not 0 < creator <= total:
        raise ValueError("The KOC commission must be above 0 and not above the total commission.")
    return int(round(creator * 100)), round(total - creator, 2)


# ---------- orders ----------

def fetch_window(client, cipher, ge, lt):
    rows, truncated = tap.read_orders(
        client, cipher, {"create_time_ge": int(ge.timestamp()), "create_time_lt": int(lt.timestamp())}, MAX_PAGES)
    if truncated:  # never move the cursor past orders that were not read
        raise TikTokApiError(-2, f"more than {MAX_PAGES} pages of orders between {ge.isoformat()} and {lt.isoformat()}")
    return rows


def sync_orders(client, cipher, store, start, end, cursor_key, deadline, tz=sync.DEFAULT_TZ, clock=time.monotonic,
                now=None):
    """Windows from start to end, oldest first. The cursor moves after each stored window, so stopping is safe."""
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "from": start.isoformat()}
    at = start
    while at < end and clock() < deadline:
        lt = min(at + WINDOW, end)
        rows = [map_order(o, tz) for o in fetch_window(client, cipher, at, lt)]
        store.prefetch(sync.ORDER_DT, [r["name"] for r in rows])
        now_str = (now or end).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S")
        for k, v in sync.upsert_order_rows(rows, store, now_str, realm=REALM).items():
            stats[k] += v
        store.set_cursor(cursor_key, lt)
        store.commit()
        at = lt
    stats.update(to=at.isoformat(), done=at >= end)
    return stats


def new_order_start(cursor, now):
    return max(cursor - OVERLAP, now - LOOKBACK) if cursor else now - LOOKBACK


def rescan_start(cursor, end, span=LOOKBACK):
    """Continue an unfinished walk; one within two days of its end (or none) starts again at its oldest day.

    Two days, not one: last night's finished walk ends a few seconds more or less than a day before tonight's end.
    """
    oldest = end - span
    return cursor if cursor and oldest < cursor < end - dt.timedelta(days=2) else oldest


def rescan_orders(client, cipher, store, now, tz=sync.DEFAULT_TZ, clock=time.monotonic):
    started = clock()
    older_end = now - RECENT
    recent = sync_orders(client, cipher, store, rescan_start(store.get_cursor(RECENT_KEY), now, RECENT), now,
                         RECENT_KEY, started + RECENT_BUDGET, tz, clock)
    stored = store.get_cursor(RESCAN_KEY)
    older_start = rescan_start(stored, older_end, LOOKBACK - RECENT)
    if stored and stored < older_start:  # put before the 60 days by hand (a backfill): walk forward from there
        older_start = stored
    older = sync_orders(client, cipher, store, older_start, older_end, RESCAN_KEY, started + RESCAN_BUDGET, tz, clock,
                        now=now)
    return {"recent": recent, "older": older}


# ---------- MCN (CAP) probe ----------

def mcn_day(client, day, tz=sync.DEFAULT_TZ):
    """Totals of the MCN orders created on one local day (YYYY-MM-DD). Reads only."""
    start = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), ZoneInfo(tz))
    rows, truncated = tap.read_cap_orders(client, tap.cap_cipher(client), start.timestamp(),
                                          (start + dt.timedelta(days=1)).timestamp(), MAX_PAGES)
    return dict(tap.summarize_cap_orders(rows), day=day, truncated=truncated)


def ineligible_day(client, cipher, day, tz=sync.DEFAULT_TZ):
    """INELIGIBLE TAP orders of one local day, grouped by which commission fields TikTok filled: {"base,rate": [order ids]}.

    To find out whether a field tells a delivered order from a cancelled one. Reads only; no nick and no amount is kept.
    """
    start = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), ZoneInfo(tz))
    pages = tap._pages(client, "POST", tap.ORDERS_PATH, {"category_asset_cipher": cipher, "page_size": tap.PAGE_SIZE},
                       {"create_time_ge": int(start.timestamp()),
                        "create_time_lt": int((start + dt.timedelta(days=1)).timestamp())}, max_pages=MAX_PAGES)
    groups = {}
    for page in pages:
        for o in page.get("sku_orders") or []:
            if str(o.get("settle_status") or "").upper() != "INELIGIBLE":
                continue
            filled = []
            for k in sorted(o):
                v = o[k].get("amount") if isinstance(o[k], dict) else o[k]
                if ("commission" in k or "rate" in k or "return" in k) and str(v or "0").strip() not in ("0", "0.0", "0.00"):
                    filled.append(f"{k}={v}" if "return" in k else k)
            ids = groups.setdefault(",".join(filled) or "none", [])
            if str(o.get("id")) not in ids:
                ids.append(str(o.get("id")))
    return {"day": day, "orders": sum(len(v) for v in groups.values()), "groups": groups}


# ---------- products ----------

def read_products(client, cipher, tap_campaign_id):
    return tap.list_campaign_products(client, cipher, tap_campaign_id, review_status="APPROVED", max_pages=PRODUCT_PAGES)


def sync_products(client, cipher, store, campaign, tap_campaign_id):
    return store_products(store, campaign, tap_campaign_id, read_products(client, cipher, tap_campaign_id), own=True)


def store_products(store, campaign, tap_campaign_id, listed, own):
    """own=True: the campaign's own programme, every product becomes a row. False: only refresh the rows picked from it."""
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "withdrawn": 0}
    rows, tap_campaign_id = store.products(campaign), str(tap_campaign_id)
    have = {pid: r for pid, r in rows.items() if str(r.get(FROM_FIELD) or (tap_campaign_id if own else "")) == tap_campaign_id}
    for p in listed:
        row = have.get(p["product_id"])
        if row is None and (not own or p["product_id"] in rows):  # the campaign has it from another programme
            continue
        values = dict(product_values(p, row), **store.optional_product_fields(p))
        if row is None:
            store.insert(PRODUCT_DT, dict(values, campaign=campaign))
            stats["inserted"] += 1
            continue
        diff = sync._changes(row, values)
        if diff:
            store.update(PRODUCT_DT, row["name"], diff)
        stats["updated" if diff else "unchanged"] += 1
    # A product the programme no longer lists gets stock 0, which the portal hides; the next listing fills the stock again.
    # Only after a whole list: an empty or cut-off one says nothing. Rows the sync never saw (no shop name) are left alone.
    if listed and len(listed) < PRODUCT_PAGES * tap.PAGE_SIZE:
        for pid in set(have) - {p["product_id"] for p in listed}:
            row = have[pid]
            if row.get("tap_shop_name") and row.get("tap_stock"):
                store.update(PRODUCT_DT, row["name"], {"tap_stock": 0})
                stats["withdrawn"] += 1
    store.commit()
    return stats


def store_catalog(store, listed, now_str):
    """New products get a KOC Product with their shop, so tonight's orders already find their client. TikTok gives the shop
    by name only: a name that no shop or several shops have is reported, never guessed. Known products are left as they are."""
    known, added, unknown = store.catalog([p["product_id"] for p in listed]), 0, set()
    for p in listed:
        if p["product_id"] in known:
            continue
        known.add(p["product_id"])
        shop = store.shop(p["shop_name"])
        if not shop:
            unknown.add(str(p["shop_name"] or "?")[:80])
            continue
        store.insert(CATALOG_DT, {"tiktok_product_id": p["product_id"], "product_name": (p["name"] or p["product_id"])[:140],
                                  "tiktok_shop": shop["name"], "shop_name": shop["shop_name"],
                                  "organization": shop["organization"], "data_source": "TikTok API", "source_updated_at": now_str})
        added += 1
    store.commit()
    return added, unknown


def sync_programmes(client, cipher, store, now_str):
    """Every open programme of eCentric is read once and feeds three places: the campaign it belongs to, the products other
    campaigns picked from it, and the product catalog."""
    linked, picked = store.programme_campaigns(), store.picked_programmes()
    report = {"campaigns": {}, "catalog": 0, "unknown_shops": [], "errors": {}}
    open_ids = []
    try:
        open_ids = [c["campaign_id"] for c in tap.list_campaigns(client, cipher, campaign_type="MY_CAMPAIGNS")
                    if c["status"] != "CLOSED"]
    except TikTokApiError as exc:  # the linked ones are still read
        report["errors"]["list"] = str(exc)
    unknown = set()
    for tap_id in dict.fromkeys(open_ids + list(linked) + list(picked)):
        try:
            listed = read_products(client, cipher, tap_id)
            for name in linked.get(tap_id, []):
                report["campaigns"][name] = store_products(store, name, tap_id, listed, own=True)
            for name in picked.get(tap_id, []):
                store_products(store, name, tap_id, listed, own=False)
            added, missing = store_catalog(store, listed, now_str)
            report["catalog"] += added
            unknown |= missing
        except (TikTokApiError, ValueError) as exc:  # one closed or foreign programme must not stop the others
            store.rollback()
            report["errors"][tap_id] = str(exc)
    report.update(programmes=len(open_ids), unknown_shops=sorted(unknown)[:20], unknown_shop_count=len(unknown))
    return report


def sync_performance(client, cipher, store, deadline, now_str, clock=time.monotonic):
    """Samples sent, videos and LIVEs of the products of running campaigns, oldest reading first."""
    stats = {"read": 0, "left": 0, "errors": 0}
    rows = store.performance_rows()
    for i, r in enumerate(rows):
        if clock() >= deadline:
            stats["left"] = len(rows) - i
            break
        try:
            got = tap.product_performance(client, cipher, r["programme"], r["tiktok_product_id"])
        except (TikTokApiError, ValueError) as exc:
            stats["errors"] += 1
            stats["last_error"] = str(exc)
            if stats["errors"] >= 5 and not stats["read"]:  # nothing works: do not walk through all products
                stats["left"] = len(rows) - i - 1
                break
            continue
        gone = not got["creators"] and r.get("tap_creators")  # an unknown product answers with zeros, not with an error
        if not got["truncated"] and not gone:  # half a list would make the numbers fall
            store.save_performance(r["name"], got, now_str)
        stats["read"] += 1
        store.commit()
    return stats


def sync_showcase(client, cipher, store, deadline, now_str, clock=time.monotonic):
    """Did the KOCs who took a link add the product to their showcase, and which videos did they post for it?

    One read per product, the one that was read longest ago first. The video count of a pull is stored only after its videos
    are, so a failed read is asked again the next time."""
    stats = {"read": 0, "left": 0, "errors": 0, "in_showcase": 0, "new_videos": 0, "unread_videos": 0}
    groups = {}
    every = store.showcase_pulls(now_str)
    for p in every:
        groups.setdefault((p["programme"], p["tiktok_product_id"]), []).append(p)

    def failed(exc):
        stats["errors"] += 1
        stats["last_error"] = str(exc)

    for i, ((programme, product), pulls) in enumerate(groups.items()):
        if clock() >= deadline or (stats["errors"] >= 5 and not stats["read"]):  # no time, or nothing works
            stats["left"] = len(groups) - i
            break
        try:
            got = tap.showcase(client, cipher, programme, product, [h for p in pulls for h in p["handles"]])
        except (TikTokApiError, ValueError) as exc:
            failed(exc)
            continue
        stats["read"] += 1
        for p in pulls:
            hit = next((got["found"][h] for h in p["handles"] if h in got["found"]), None)
            if not hit:
                if not got["truncated"]:  # half a list does not say that the product is gone
                    store.save_pull(p, {"in_showcase": 0, "tiktok_checked_at": now_str})
                continue
            stats["in_showcase"] += 1
            values = {"in_showcase": 1, "tiktok_checked_at": now_str, "tiktok_lives": hit["lives"]}
            if not p["showcase_seen_at"]:
                values["showcase_seen_at"] = now_str
            if hit["videos"] != int(p["tiktok_videos"] or 0):
                try:
                    videos, unread = tap.creator_videos(client, cipher, programme, product, hit["open_id"],
                                                        hit["affiliate_product_id"]) if hit["videos"] else ([], 0)
                    stats["new_videos"] += sum(store.add_video(p, v) for v in videos)
                    stats["unread_videos"] += unread
                    if len(videos) + unread >= hit["videos"]:  # TikTok can count a video before it lists it
                        values["tiktok_videos"] = hit["videos"]
                except (TikTokApiError, ValueError) as exc:
                    failed(exc)
            store.save_pull(p, values)
        store.commit()
    # Second source: TikTok's list can show no video although one sold (seen once in January 2027).
    stats["new_videos_from_orders"] = sum(store.add_video(p, v) for p, v in store.order_videos(every))
    store.commit()
    return stats


# ---------- Frappe ----------

class TapStore(sync.FrappeStore):
    ORDER_FIELDS = ("name", "winning_realm", "sources_seen", "settle_status", "ordered_qty", "returned_qty", "currency",
                    "tiktok_order_id", "tiktok_sku_id", "tiktok_product_id", "gross_gmv_amount", "settled_nmv_amount",
                    "creator_commission_amt", "partner_commission_amt", "order_created_at", "order_settled_at",
                    "campaign", "creator", "content_type", "content_id", "creator_username", "tap_campaign_id")

    def __init__(self):
        self._rows, self._links, self._shops = {}, {}, None

    def prefetch(self, doctype, names):
        """One read per window instead of one per order."""
        meta = frappe.get_meta(doctype)
        fields = [f for f in self.ORDER_FIELDS if f not in sync.OPTIONAL_KEYS or meta.has_field(f)]
        self._rows = {r.name: r for i in range(0, len(names), 500) for r in frappe.get_all(
            doctype, filters={"name": ["in", names[i:i + 500]]}, fields=fields, limit_page_length=0)}

    def get(self, doctype, name):
        return self._rows.get(name)

    def resolve_order_links(self, link):
        key = (link.get("creator_username"), link.get("tap_campaign_id"))
        if key not in self._links:
            self._links[key] = super().resolve_order_links(link)
        return self._links[key]

    def products(self, campaign):
        meta = frappe.get_meta(PRODUCT_DT)
        fields = ["name", "tiktok_product_id", "promotion_url", "min_price", "max_price", "total_commission_pct",
                  "creator_commission_pct", "partner_commission_pct"]
        fields += [f for f in (*OPTIONAL_PRODUCT, FROM_FIELD) if meta.has_field(f)]
        return {r.tiktok_product_id: r for r in frappe.get_all(PRODUCT_DT, filters={"campaign": campaign}, fields=fields,
                                                              limit_page_length=0)}

    def optional_product_fields(self, p):
        meta = frappe.get_meta(PRODUCT_DT)
        out = {f: p[src] for f, src in OPTIONAL_PRODUCT.items() if p.get(src) not in (None, "") and meta.has_field(f)}
        return {f: v[:140] if f in ("tap_shop_name", "tap_category") else v for f, v in out.items()}  # Data fields

    def programme_campaigns(self):
        out = {}
        for c in tap_campaigns():
            out.setdefault(str(c[TAP_FIELD]), []).append(c.name)
        return out

    def picked_programmes(self):
        """{programme: campaigns that are not closed and hold products picked from it}"""
        if not frappe.get_meta(PRODUCT_DT).has_field(FROM_FIELD):
            return {}
        rows = frappe.get_all(PRODUCT_DT, filters={FROM_FIELD: ["is", "set"]}, fields=["campaign", FROM_FIELD],
                              distinct=True, limit_page_length=0)
        live = set(frappe.get_all(CAMPAIGN_DT, filters={"status": ["not in", DONE_STATUSES]}, pluck="name", limit_page_length=0))
        out = {}
        for r in rows:
            if r.campaign in live:
                out.setdefault(str(r[FROM_FIELD]), []).append(r.campaign)
        return out

    def catalog(self, ids):
        return {n for i in range(0, len(ids), 500) for n in frappe.get_all(
            CATALOG_DT, filters={"name": ["in", ids[i:i + 500]]}, pluck="name", limit_page_length=0)}

    def shop(self, name):
        """The one TikTok Shop with this name, or None."""
        if self._shops is None:
            self._shops = {}
            for s in frappe.get_all(SHOP_DT, fields=["name", "shop_name", "organization"], limit_page_length=0):
                self._shops.setdefault(shop_key(s.shop_name), []).append(s)
        found = self._shops.get(shop_key(name)) or []
        return found[0] if len(found) == 1 and shop_key(name) else None

    def performance_rows(self):
        meta = frappe.get_meta(PRODUCT_DT)
        if not meta.has_field("tap_performance_at"):
            return []
        camps = {c.name: str(c.get(TAP_FIELD) or "") for c in frappe.get_all(
            CAMPAIGN_DT, filters={"status": "Running"}, fields=["name", TAP_FIELD], limit_page_length=0)}
        rows = frappe.get_all(PRODUCT_DT, filters={"campaign": ["in", list(camps)], "tiktok_product_id": ["is", "set"]},
                              fields=["name", "campaign", "tiktok_product_id", "tap_creators", "tap_performance_at"]
                              + ([FROM_FIELD] if meta.has_field(FROM_FIELD) else []), limit_page_length=0)
        rows = [dict(r, programme=str(r.get(FROM_FIELD) or camps[r.campaign])) for r in rows]
        tonight = str(frappe.utils.add_to_date(None, hours=-12))  # read by an earlier run of this night
        return sorted((r for r in rows if r["programme"] and str(r["tap_performance_at"] or "") < tonight),
                      key=lambda r: str(r["tap_performance_at"] or ""))

    def save_performance(self, name, got, now_str):
        frappe.db.set_value(PRODUCT_DT, name, {
            "tap_creators": got["creators"], "tap_samples_sent": got["samples_sent"], "tap_videos": got["videos"],
            "tap_lives": got["lives"], "tap_performance_at": now_str}, update_modified=False)

    def showcase_pulls(self, now_str):
        """Links KOCs took in campaigns that are not closed and that were not read today, the one read longest ago first. A merged profile keeps its links:
        its nick and the nick of the profile in use are both looked for, and a video goes to the profile in use."""
        if not frappe.get_meta(PULL_DT).has_field("tiktok_checked_at"):
            return []
        live = set(frappe.get_all(CAMPAIGN_DT, filters={"status": ["not in", DONE_STATUSES]}, pluck="name", limit_page_length=0))
        due = str(dt.datetime.fromisoformat(now_str) - dt.timedelta(seconds=SHOWCASE_EVERY))
        rows = [r for r in frappe.get_all(
            PULL_DT, filters={"tap_program_id": ["is", "set"]},
            fields=["name", "creator", "campaign", "campaign_product", "tiktok_product_id", "tap_program_id", "showcase_seen_at",
                    "tiktok_videos", "tiktok_checked_at", "first_taken_at"], limit_page_length=0)
            if r.campaign in live and str(r.tiktok_checked_at or "")[:19] <= due and str(r.tap_program_id).isdigit() and str(r.tiktok_product_id or "").isdigit()]
        known, ask = {}, {r.creator for r in rows}
        for _ in range(4):  # merges in a row
            ask = list(ask - set(known))
            for i in range(0, len(ask), 500):
                for c in frappe.get_all("KOC Creator", filters={"name": ["in", ask[i:i + 500]]},
                                        fields=["name", "handle", "handle_norm", "merged_into_creator"], limit_page_length=0):
                    known[c.name] = c
            ask = {c.merged_into_creator for c in known.values() if c.merged_into_creator}
        out = []
        for r in rows:
            chain = []
            at = known.get(r.creator)
            while at and at not in chain:
                chain.append(at)
                at = known.get(at.merged_into_creator)
            handles = [h for h in dict.fromkeys(sync_nick(c.handle_norm or c.handle) for c in reversed(chain)) if h]
            if handles:
                out.append(dict(r, programme=str(r.tap_program_id), tiktok_product_id=str(r.tiktok_product_id), handles=handles,
                                koc=chain[-1].name, profiles=[c.name for c in chain]))
        return sorted(out, key=lambda r: str(r.get("tiktok_checked_at") or ""))

    def order_videos(self, pulls):
        """(pull, video) of each video that sold the product of a pull since its link was taken, as the TAP orders name it."""
        if not pulls:
            return []
        by_key = {}
        for p in pulls:
            for who in p["profiles"]:
                by_key.setdefault((who, p["tiktok_product_id"], p["programme"]), p)
        out, creators = {}, sorted({k[0] for k in by_key})
        for i in range(0, len(creators), 500):
            for o in frappe.get_all(sync.ORDER_DT, filters={"creator": ["in", creators[i:i + 500]], "content_type": "VIDEO", "content_id": ["is", "set"]},
                                    fields=["creator", "tiktok_product_id", "tap_campaign_id", "content_id", "order_created_at"], limit_page_length=0):
                p = by_key.get((o.creator, str(o.tiktok_product_id or ""), str(o.tap_campaign_id or "")))
                vid = str(o.content_id)
                if p and re.fullmatch(r"[0-9]{8,25}", vid) and str(o.order_created_at or "")[:19] >= str(p.get("first_taken_at") or "")[:19]:
                    out[vid] = (p, {"video_id": vid, "url": f"https://www.tiktok.com/@{p['handles'][0]}/video/{vid}"})
        return list(out.values())

    def save_pull(self, pull, values):
        frappe.db.set_value(PULL_DT, pull["name"], values, update_modified=False)

    def add_video(self, pull, video):
        """1 when the video is new. The same record as submit_video in koc_portal_jobs (CRM): the campaign row is not touched.
        With a deal the CRM marks it as waiting for Ops; a CRM that cannot do that yet does not get it."""
        if frappe.db.exists(VIDEO_DT, {"tiktok_content_id": video["video_id"]}):
            return 0
        member = frappe.db.get_value("KOC Campaign Member", {"campaign": pull["campaign"], "creator": pull["koc"]},
                                     ["name", "stage"], as_dict=True) or {}
        if member.get("stage") in DEAL_STAGES and not frappe.get_meta(VIDEO_DT).has_field("deal_status"):
            return 0
        frappe.get_doc({
            "doctype": VIDEO_DT, "campaign": pull["campaign"], "campaign_member": member.get("name"),
            "campaign_product": pull["campaign_product"], "creator": pull["koc"], "creator_handle": pull["handles"][0],
            "tiktok_content_id": video["video_id"], "public_url": video["url"], "ingestion_source": "TikTok API",
            "poll_track": "Manual/Excel"}).insert(ignore_permissions=True, ignore_if_duplicate=True)
        return 1

    def rollback(self):
        frappe.db.rollback()

    def get_cursor(self, key):
        raw = frappe.db.get_default(key)
        return dt.datetime.fromisoformat(raw) if raw else None

    def set_cursor(self, key, when):
        frappe.db.set_default(key, when.isoformat())

    def commit(self):
        frappe.db.commit()


# filled only when the DocType has them: rate without a TAP link, creator rate TikTok reports for the programme (also when a
# link keeps its own rate in creator_commission_pct), product picture, free samples, shop, leaf category, stock
OPTIONAL_PRODUCT = {"open_commission_pct": "open_collab_commission_pct", "tiktok_creator_pct": "creator_commission_pct",
                    "image_url": "image_url",
                    "tiktok_sample_stock": "sample_quota", "tap_shop_name": "shop_name", "tap_category": "category",
                    "tap_category_id": "category_id", "tap_stock": "inventory"}


def sync_nick(value):
    return str(value or "").strip().lstrip("@").lower()


def shop_key(name):
    return " ".join(str(name or "").split()).casefold()


class TapNotConnected(Exception):
    pass


def connection(allow_write=False):
    """(client, category cipher) of the connected TAP account."""
    from ecentric_tiktok.affiliate import seller
    from ecentric_tiktok.tiktok import seller_oauth as oauth
    from ecentric_tiktok.tiktok.client import TikTokClient
    row = oauth.partner_row()
    if not row or oauth.shop_status(row.expires_at, frappe.utils.now_datetime()) != "Connected":
        raise TapNotConnected("The TAP account is not connected, or its token has expired.")
    base = seller.app_client(allow_write)
    token = frappe.get_doc(oauth.VAULT, row.name).get_password("access_token_enc")
    return TikTokClient(base.app_key, base._secret, token, allow_write=allow_write, limiter=base.limiter,
                        heavy_limiter=base.heavy_limiter, on_rate_limit=base._on_rate_limit), row.cipher_value


def _mock():
    return int(frappe.db.get_single_value("KOC Settings", "mock_mode") or 0) == 1


def tap_campaigns():
    return frappe.get_all(CAMPAIGN_DT, filters={TAP_FIELD: ["is", "set"], "status": ["not in", DONE_STATUSES]},
                          fields=["name", TAP_FIELD], limit_page_length=0)


def _run(work, key=LAST_RUN_KEY):
    if not frappe:
        return {"skipped": "no frappe context"}
    if _mock():
        return {"skipped": "mock_mode=1"}
    lock = sync._cache().lock(LOCK_KEY, timeout=30 * 60)
    if not lock.acquire(blocking=False):
        return {"skipped": "previous run still active"}
    report = {"started_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    try:
        client, cipher = connection()
        work(client, cipher, TapStore(), report)
    except TapNotConnected as exc:
        return {"skipped": str(exc)}
    except (TikTokApiError, tap.PartnerTokenRequired) as exc:
        frappe.db.rollback()  # finished windows are already committed with their cursor
        report["error"] = str(exc)
        frappe.log_error(title="TAP sync", message=str(exc))
    finally:
        lock.release()
    report.update(finished_at=dt.datetime.now(dt.timezone.utc).isoformat(), ok="error" not in report)
    frappe.db.set_default(key, json.dumps(report, default=str)[:4000])
    frappe.db.commit()
    return report


def _tz():
    return frappe.utils.get_system_timezone() or sync.DEFAULT_TZ


def _enqueue(method):
    """Scheduler jobs get 5 minutes; these need longer. Nothing is queued before the TAP account is connected."""
    from ecentric_tiktok.tiktok.seller_oauth import partner_row
    if _mock() or not partner_row():
        return
    path = f"{__name__}.{method}"
    frappe.enqueue(path, queue="long", timeout=28 * 60, job_id=path, deduplicate=True)


def poll():
    """Every 30 minutes."""
    _enqueue("run_poll")


def rescan():
    """Every night."""
    _enqueue("run_rescan")


def performance():
    """Three times a night, only while the default PERFORMANCE_KEY is "1"."""
    if frappe.db.get_default(PERFORMANCE_KEY) == "1":
        _enqueue("run_performance")


def showcase():
    """Every morning, only while the default SHOWCASE_KEY is "1". The later starts read what the first could not: a link is read once a day."""
    if frappe.db.get_default(SHOWCASE_KEY) == "1":
        _enqueue("run_showcase")


def _now_str():
    return dt.datetime.now(ZoneInfo(_tz())).strftime("%Y-%m-%d %H:%M:%S")


def run_poll():
    """New TAP orders."""
    def work(client, cipher, store, report):
        now = dt.datetime.now(dt.timezone.utc)
        report["new_orders"] = sync_orders(client, cipher, store, new_order_start(store.get_cursor(NEW_KEY), now), now,
                                           NEW_KEY, time.monotonic() + POLL_BUDGET, _tz())
    return _run(work)


def run_rescan():
    """Products of every open programme, then settlements and returns of the last 60 days."""
    def work(client, cipher, store, report):
        report["products"] = sync_programmes(client, cipher, store, _now_str())
        now = dt.datetime.now(dt.timezone.utc)
        report["rescan"] = rescan_orders(client, cipher, store, now, _tz())
    return _run(work)


def run_performance():
    """Samples, videos and LIVEs per product. Not at the minute of poll or rescan: all hold the same lock."""
    def work(client, cipher, store, report):
        report["performance"] = sync_performance(client, cipher, store, time.monotonic() + PERFORMANCE_BUDGET, _now_str())
    return _run(work, PERFORMANCE_RUN_KEY)


def run_showcase():
    """What KOCs did with the links they took: showcase, videos, LIVEs."""
    def work(client, cipher, store, report):
        report["showcase"] = sync_showcase(client, cipher, store, time.monotonic() + SHOWCASE_BUDGET, _now_str())
    return _run(work, SHOWCASE_RUN_KEY)


# ---------- Ops API ----------

def _post(fn):
    return frappe.whitelist(methods=["POST"])(fn) if frappe else fn


def _get(fn):
    return frappe.whitelist(methods=["GET"])(fn) if frappe else fn


def _campaign(name, required=True):
    """The campaign's TAP programme id ("" without one), for a manager who may edit that campaign."""
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    doc = frappe.get_doc(CAMPAIGN_DT, name)
    doc.check_permission("write")
    if required and not doc.get(TAP_FIELD):
        frappe.throw(frappe._("This campaign has no TAP programme."))
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    return str(doc.get(TAP_FIELD) or "")


def _connected(allow_write=False):
    try:
        return connection(allow_write)
    except TapNotConnected as exc:
        frappe.throw(frappe._(str(exc)))


@_get
def programmes():
    """eCentric's own TAP programmes that are not closed, each with the CRM campaign linked to it."""
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    client, cipher = _connected()
    linked = {str(c[TAP_FIELD]): c.name for c in frappe.get_all(
        CAMPAIGN_DT, filters={TAP_FIELD: ["is", "set"]}, fields=["name", TAP_FIELD], limit_page_length=0)}
    try:
        rows = tap.list_campaigns(client, cipher, campaign_type="MY_CAMPAIGNS")
    except tap.PartnerTokenRequired:
        frappe.throw(frappe._("The connected account is not a TAP account. Connect the TAP account again."))
    return [dict(c, campaign=linked.get(c["campaign_id"], "")) for c in rows if c["status"] != "CLOSED"]


@_post
def programme_rates(programme_id, page_token=""):
    """Rates, prices and stock of up to 250 approved products of one programme, read live and stored nowhere. For the KOC portal,
    which shows a product only when its link pays more than the open rate. `next` is empty after the last page."""
    from ecentric_tiktok.tiktok.seller_oauth import PARTNER_ROLES
    if not (PARTNER_ROLES | {GATEWAY_ROLE}) & set(frappe.get_roles(frappe.session.user)):
        frappe.throw(frappe._("You do not have permission to read TAP rates."), frappe.PermissionError)
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    if not str(programme_id or "").isdigit():
        frappe.throw(frappe._("The programme ID must be a number."))
    client, cipher = _connected()
    rows, following = tap.product_pages(client, cipher, programme_id, str(page_token or ""))
    return {"products": [{"id": p["product_id"], "open_pct": p["open_collab_commission_pct"],
                          "total_pct": p["total_commission_pct"], "price_min": p["lowest_price"],
                          "price_max": p["highest_price"], "stock": p["inventory"]} for p in rows], "next": following}


def _manager_read(*ids):
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    if not all(str(i or "").isdigit() for i in ids):
        frappe.throw(frappe._("The programme ID must be a number."))
    return _connected()


@_post
def programme_products(programme_id, page_token=""):
    """Up to 250 approved products of one programme, read live and stored nowhere, to pick from. `next` is empty at the end."""
    client, cipher = _manager_read(programme_id)
    rows, following = tap.product_pages(client, cipher, programme_id, str(page_token or ""))
    return {"products": [{"id": p["product_id"], "name": p["name"], "shop": p["shop_name"], "image": p["image_url"],
                          "total_pct": p["total_commission_pct"], "open_pct": p["open_collab_commission_pct"],
                          "price_min": p["lowest_price"], "price_max": p["highest_price"], "stock": p["inventory"],
                          "samples": p["sample_quota"]} for p in rows], "next": following}


@_post
def product_performance(programme_id, product_id, handles=""):
    """Samples, videos and LIVEs of one product as TikTok reports them now. Stores nothing: compare it with Partner Center
    before PERFORMANCE_KEY is turned on. `handles` (nicks separated by commas, at most MAX_HANDLES) also tells which of them
    added the product; no other creator is named."""
    nicks = [h for h in str(handles or "").split(",") if h.strip()]
    if len(nicks) > MAX_HANDLES:
        frappe.throw(frappe._("Look up at most {0} nicks at a time.").format(MAX_HANDLES))
    client, cipher = _manager_read(programme_id, product_id)
    try:
        return tap.product_performance(client, cipher, programme_id, product_id, handles=nicks)
    except (TikTokApiError, tap.PartnerTokenRequired) as exc:
        frappe.throw(str(exc))


@_post
def creator_videos(programme_id, product_id, handle):
    """One nick and one product as TikTok reports them now: in the showcase or not, and the links of the videos. Stores nothing:
    compare it with TikTok before SHOWCASE_KEY is turned on."""
    client, cipher = _manager_read(programme_id, product_id)
    try:
        got = tap.showcase(client, cipher, programme_id, product_id, [handle])
        hit = next(iter(got["found"].values()), None)
        videos, unread = tap.creator_videos(client, cipher, programme_id, product_id, hit["open_id"],
                                            hit["affiliate_product_id"]) if hit else ([], 0)
    except (TikTokApiError, tap.PartnerTokenRequired, ValueError) as exc:
        frappe.throw(str(exc))
    return {"in_showcase": bool(hit), "video_count": hit["videos"] if hit else 0, "live_count": hit["lives"] if hit else 0,
            "videos": videos, "unread": unread, "truncated": got["truncated"]}


def read_sample_requests(client, cipher, programme_id, ids, deadline, clock=time.monotonic):
    """One product that TikTok refuses does not hide the others; what the time does not allow comes back in `left`."""
    out = []
    for i, pid in enumerate(ids):
        if i and clock() >= deadline:
            return {"products": out, "left": ids[i:]}
        try:
            out.append(tap.sample_requests(client, cipher, programme_id, pid))
        except TikTokApiError as exc:
            out.append({"product_id": pid, "waiting": [], "error": str(exc)})
    return {"products": out, "left": []}


@_post
def sample_requests(programme_id, product_ids):
    """Creators waiting for a sample of up to MAX_SAMPLE_PRODUCTS products, read live and stored nowhere. Approving stays in
    Partner Center: TikTok has no partner call for it."""
    ids = json.loads(product_ids) if isinstance(product_ids, str) else product_ids
    ids = list(dict.fromkeys(str(i) for i in ids)) if isinstance(ids, list) else []
    if not ids or len(ids) > MAX_SAMPLE_PRODUCTS:
        frappe.throw(frappe._("Choose 1 to {0} products.").format(MAX_SAMPLE_PRODUCTS))
    client, cipher = _manager_read(programme_id, *ids)
    try:
        return read_sample_requests(client, cipher, programme_id, ids, time.monotonic() + SAMPLE_BUDGET)
    except tap.PartnerTokenRequired as exc:
        frappe.throw(str(exc))


@_post
def sync_campaign(campaign):
    """Pull the approved products of the campaign's programme now."""
    tap_id = _campaign(campaign)
    client, cipher = _connected()
    return sync_products(client, cipher, TapStore(), campaign, tap_id)


@_post
def generate_links(campaign, products, creator_pct, replace=0):
    """Create promotion links for KOC Campaign Product rows at one creator rate; at most MAX_LINKS per call.

    A product that already has a link is skipped unless replace=1: whether TikTok keeps the old link alive is unknown.
    A link already at this rate is never made again. TikTok answers with the link only, so the stored rate is the requested one.
    """
    tap_id = _campaign(campaign, required=False)
    names = json.loads(products) if isinstance(products, str) else list(products or [])
    if not names or len(names) > MAX_LINKS:
        frappe.throw(frappe._("Choose 1 to {0} products.").format(MAX_LINKS))
    rows = frappe.get_all(PRODUCT_DT, filters={"name": ["in", names], "campaign": campaign},
                          fields=["name"], limit_page_length=0)
    client, cipher = _connected(allow_write=True)
    out = []
    for r in rows:
        res = {"product": r.name}
        out.append(res)
        # Locked until the commit: a second request for this product waits here and then sees the link of the first one.
        doc = frappe.get_doc(PRODUCT_DT, r.name, for_update=True)
        if doc.promotion_url and (str(replace) != "1" or float(doc.creator_commission_pct or 0) == float(creator_pct or 0)):
            res["status"] = "has_link"
            continue
        try:
            programme = str(doc.get(FROM_FIELD) or "") or tap_id
            if not programme:
                raise ValueError("This product comes from no TAP programme.")
            rate, partner_pct = link_rates(doc.total_commission_pct, creator_pct)
            url = tap.generate_link(client, cipher, programme, doc.tiktok_product_id, rate)
        except (ValueError, TikTokApiError, tap.PartnerTokenRequired) as exc:
            res.update(status="error", error=str(exc))
            continue
        doc.update({"promotion_url": url, "creator_commission_pct": rate / 100, "partner_commission_pct": partner_pct})
        doc.save(ignore_permissions=True)  # checked above; the partner rate sits on permlevel 1
        frappe.db.commit()  # the link exists at TikTok: keep it even if a later product fails
        res.update(status="created", url=url, partner_pct=partner_pct)
    return out


def run_mcn_probe(day):
    try:
        out = mcn_day(connection()[0], day, _tz())
    except (TapNotConnected, TikTokApiError, tap.PartnerTokenRequired) as exc:
        out = {"day": day, "error": str(exc)}
    frappe.db.set_default(PROBE_KEY, json.dumps(out))
    frappe.db.commit()


def _queue_probe(day, key, method):
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    try:
        day = dt.date.fromisoformat(str(day)).isoformat()
    except ValueError:
        frappe.throw(frappe._("Give the day as YYYY-MM-DD."))
    if _mock():
        frappe.throw(frappe._("Turn off mock mode to use the TAP account."))
    _connected()
    frappe.db.set_default(key, json.dumps({"day": day, "status": "queued"}))
    path = f"{__name__}.{method}"
    frappe.enqueue(path, queue="long", timeout=20 * 60, job_id=path, deduplicate=True, day=day)
    return {"day": day, "status": "queued"}


@_post
def probe_mcn_orders(day):
    """Queue a read of one day of MCN orders; read the totals with mcn_probe. Writes no order."""
    return _queue_probe(day, PROBE_KEY, "run_mcn_probe")


@_get
def mcn_probe():
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    return json.loads(frappe.db.get_default(PROBE_KEY) or "{}")


def run_ineligible_probe(day):
    try:
        client, cipher = connection()
        out = ineligible_day(client, cipher, day, _tz())
    except (TapNotConnected, TikTokApiError, tap.PartnerTokenRequired) as exc:
        out = {"day": day, "error": str(exc)}
    frappe.db.set_default(INELIGIBLE_PROBE_KEY, json.dumps(out))
    frappe.db.commit()


@_post
def probe_ineligible_orders(day):
    """Queue a read of the INELIGIBLE TAP orders of one day; read the answer with ineligible_probe. Writes no order."""
    return _queue_probe(day, INELIGIBLE_PROBE_KEY, "run_ineligible_probe")


@_get
def ineligible_probe():
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    return json.loads(frappe.db.get_default(INELIGIBLE_PROBE_KEY) or "{}")


@_get
def last_run():
    from ecentric_tiktok.tiktok.seller_oauth import _partner_guard
    _partner_guard()
    return json.loads(frappe.db.get_default(LAST_RUN_KEY) or "{}")
