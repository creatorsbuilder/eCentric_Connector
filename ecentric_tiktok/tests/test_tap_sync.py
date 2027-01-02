"""TAP sync: orders and products into the CRM tables, resumable windows, promotion links."""
import datetime as dt
import json
import os
import sys
import types
import unittest
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok.affiliate import sync, tap, tap_sync as T  # noqa: E402
from ecentric_tiktok.tiktok.client import TikTokApiError, WriteNotAllowed  # noqa: E402
from ecentric_tiktok.tests.test_tap import CAMP, ORD, PROD, client, raw  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
CID, PID = "7360590375814268715", "1729442777527587334"
LINK = f"{CAMP}/{CID}/products/{PID}/promotion_link/generate"


class Store(sync.MemoryStore):
    def __init__(self):
        super().__init__()
        self.rows[T.PRODUCT_DT] = {}
        self.cursors, self.commits = {}, 0

    def prefetch(self, doctype, names):
        pass

    def set_cursor(self, key, when):
        self.cursors[key] = when

    def commit(self):
        self.commits += 1

    def products(self, campaign):
        return {r["tiktok_product_id"]: r for r in self.rows[T.PRODUCT_DT].values()}

    def optional_product_fields(self, p):
        return {}

    def insert(self, doctype, values):
        if doctype == T.PRODUCT_DT:
            values = dict(values, name="KCPROD-" + values["tiktok_product_id"])
        super().insert(doctype, values)


ORDER_COLUMNS = ("tiktok_order_id", "tiktok_sku_id", "tiktok_product_id", "campaign", "creator", "content_type", "content_id",
                 "tap_campaign_id",
                 "winning_realm", "sources_seen", "settle_status", "ordered_qty", "returned_qty", "currency", "gross_gmv_amount",
                 "settled_nmv_amount", "creator_commission_amt", "partner_commission_amt", "order_created_at", "order_settled_at")
PRODUCT_COLUMNS = ("campaign", "tiktok_product_id", "product_name", "promotion_url", "min_price", "max_price",
                   "total_commission_pct", "creator_commission_pct", "partner_commission_pct")


class Row(dict):
    __getattr__ = dict.get


class Site:
    """One DocType as Frappe keeps it: saving drops unknown fields, reading an unknown column fails."""

    def __init__(self, columns, creators=None):
        self.columns, self.creators, self.rows = set(columns), creators or {}, {}
        self.db = types.SimpleNamespace(commit=lambda: None, get_value=self.get_value)

    def get_value(self, doctype, filters, field):
        return self.creators.get(filters.get("handle_norm")) if doctype == "KOC Creator" else None

    def get_meta(self, doctype):
        return types.SimpleNamespace(has_field=self.columns.__contains__)

    def get_all(self, doctype, filters, fields, limit_page_length):
        unknown = set(fields) - self.columns - {"name"}
        if unknown:
            raise RuntimeError(f"Unknown column {sorted(unknown)}")
        return [Row({f: r.get(f) for f in fields}) for r in self.rows.values()]

    def get_doc(self, doctype, name=None):
        site, values = self, dict(doctype) if name is None else dict(self.rows[name])

        class Doc:
            def update(self, changes):
                values.update(changes)

            def save(self, ignore_permissions=False):
                key = name or (f"KORD-{values['tiktok_order_id']}-{values['tiktok_sku_id']}" if "tiktok_sku_id" in values
                               else "KCPROD-" + values["tiktok_product_id"])
                site.rows[key] = dict({k: v for k, v in values.items() if k in site.columns}, name=key)
            insert = save
        return Doc()


def orders():
    return [tap.normalize_order(o) for o in json.loads(raw("orders_p1.json"))["data"]["sku_orders"]]


class OrderTests(unittest.TestCase):
    def test_settled_order_uses_the_same_name_as_the_seller_sync(self):
        r = T.map_order(orders()[0])
        self.assertEqual(r["name"], "KORD-576962796354307765-1729793769377925388")
        self.assertEqual((r["winning_realm"], r["settle_status"], r["gross_gmv_amount"]), ("TAP", "Settled", 970000.0))
        self.assertEqual(r["settled_nmv_amount"], 970000.0)
        self.assertEqual(r["_link"], {"creator_username": "mebi.review", "tap_campaign_id": CID})
        self.assertTrue(r["order_settled_at"].startswith("2025-12-2"))

    def test_statuses(self):
        base = orders()[0]
        for raw_status, want in (("CUSTOMER UNPAID", "Unpaid"), ("PENDING", "Ordered"), ("FROZEN", "Ordered"),
                                 ("INELIGIBLE", "Ineligible"), (None, "Unpaid")):
            r = T.map_order(dict(base, settle_status=raw_status))
            self.assertEqual((r["settle_status"], r["settled_nmv_amount"]), (want, 0))
        self.assertEqual(T.map_order(dict(base, settle_status="INELIGIBLE"))["returned_qty"], 0)  # not a return
        r = T.map_order(dict(base, settle_status="INELIGIBLE", fully_returned=True))
        self.assertEqual((r["settle_status"], r["returned_qty"]), ("Refunded Cancelled", 2))
        r = T.map_order(dict(base, fully_returned=True))
        self.assertEqual((r["settle_status"], r["returned_qty"]), ("Refunded Cancelled", 2))

    def test_seller_numbers_win_and_replay_writes_nothing(self):
        store, row = Store(), T.map_order(orders()[0])
        sync.upsert_order_rows([row], store, "2026-12-24 17:00:00", realm="TAP")
        self.assertEqual(store.rows[sync.ORDER_DT][row["name"]]["sources_seen"], "TAP")
        self.assertEqual(store.rows[sync.ORDER_DT][row["name"]]["order_settled_at"], row["order_settled_at"])
        n = len(store.writes)
        self.assertEqual(sync.upsert_order_rows([row], store, "x", realm="TAP")["unchanged"], 1)
        self.assertEqual(len(store.writes), n)
        store.rows[sync.ORDER_DT][row["name"]].update(winning_realm="TSP_SELLER", sources_seen="TSP_SELLER", gross_gmv_amount=1.0)
        sync.upsert_order_rows([row], store, "x", realm="TAP")
        got = store.rows[sync.ORDER_DT][row["name"]]
        self.assertEqual((got["winning_realm"], got["gross_gmv_amount"], got["sources_seen"]), ("TSP_SELLER", 1.0, "TSP_SELLER, TAP"))

    def run_sync(self, start, end, deadline=1e9, clock=lambda: 0):
        c, t = client({(ORD, None): (200, "orders_p2.json")})
        store = Store()
        return T.sync_orders(c, "CIPH", store, start, end, T.NEW_KEY, deadline, clock=clock), store, t

    def test_windows_cover_the_range_without_gaps(self):
        rep, store, t = self.run_sync(NOW - dt.timedelta(hours=14), NOW)
        spans = [(c["body"]["create_time_ge"], c["body"]["create_time_lt"]) for c in t.calls]
        self.assertEqual(len(spans), 3)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(spans, spans[1:])))
        self.assertEqual((rep["done"], store.cursors[T.NEW_KEY], store.commits), (True, NOW, 3))

    def test_time_budget_stops_after_a_whole_window_and_resumes(self):
        ticks = iter([0, 10, 99])
        rep, store, t = self.run_sync(NOW - dt.timedelta(days=5), NOW, deadline=50, clock=lambda: next(ticks))
        self.assertFalse(rep["done"])
        self.assertEqual(len(t.calls), 2)
        self.assertEqual(store.cursors[T.NEW_KEY], NOW - dt.timedelta(days=5) + 2 * T.WINDOW)

    def test_unread_pages_never_move_the_cursor(self):
        c, _ = client({(ORD, None): (200, "orders_p1.json")})
        store, saved = Store(), T.MAX_PAGES
        T.MAX_PAGES = 1
        try:
            with self.assertRaises(TikTokApiError):
                T.sync_orders(c, "CIPH", store, NOW - T.WINDOW, NOW, T.NEW_KEY, 1e9, clock=lambda: 0)
        finally:
            T.MAX_PAGES = saved
        self.assertEqual((store.cursors, store.rows[sync.ORDER_DT]), ({}, {}))

    def test_where_each_pass_starts(self):
        oldest = NOW - T.LOOKBACK
        self.assertEqual(T.new_order_start(None, NOW), oldest)
        self.assertEqual(T.new_order_start(NOW - dt.timedelta(hours=1), NOW), NOW - dt.timedelta(hours=3))
        self.assertEqual(T.rescan_start(None, NOW), oldest)
        self.assertEqual(T.rescan_start(NOW - dt.timedelta(days=20), NOW), NOW - dt.timedelta(days=20))
        self.assertEqual(T.rescan_start(NOW - dt.timedelta(hours=20), NOW), oldest)
        self.assertEqual(T.rescan_start(NOW - dt.timedelta(hours=24, seconds=30), NOW), oldest)  # last night finished


class IneligibleProbeTests(unittest.TestCase):
    def test_old_crm_schema_keeps_the_old_values(self):
        row = T.map_order(dict(orders()[0], settle_status="INELIGIBLE"))
        store = Store()
        store.has_ineligible = lambda: False
        sync.upsert_order_rows([row], store, "x", realm="TAP")
        got = store.get(sync.ORDER_DT, row["name"])
        self.assertEqual((got["settle_status"], got["returned_qty"]), ("Refunded Cancelled", row["ordered_qty"]))
        self.assertEqual(sync.upsert_order_rows([row], store, "x", realm="TAP")["unchanged"], 1)  # no save on each rescan
        store.has_ineligible = lambda: True
        self.assertEqual(sync.upsert_order_rows([row], store, "x", realm="TAP")["updated"], 1)
        got = store.get(sync.ORDER_DT, row["name"])
        self.assertEqual((got["settle_status"], got["returned_qty"]), ("Ineligible", 0))

    def test_reads_the_option_from_the_schema(self):
        saved = sync.frappe
        try:
            for options, want in (("Unpaid\nRefunded Cancelled", False), ("Unpaid\nIneligible\nRefunded Cancelled", True),
                                  (None, False)):
                meta = types.SimpleNamespace(get_field=lambda f, o=options: types.SimpleNamespace(options=o))
                sync.frappe = types.SimpleNamespace(get_meta=lambda d, meta=meta: meta)
                self.assertEqual(sync.FrappeStore().has_ineligible(), want)
        finally:
            sync.frappe = saved

    def test_groups_by_the_fields_tiktok_filled(self):
        rows = [{"id": "1", "settle_status": "INELIGIBLE", "creator_username": "x", "estimated_commission_base": {"amount": "100"},
                 "creator_standard_commission_rate": "1000", "fully_return": "No"},
                {"id": "2", "settle_status": "INELIGIBLE", "estimated_commission_base": {"amount": "0"}, "fully_return": "No"},
                {"id": "2", "settle_status": "INELIGIBLE", "estimated_commission_base": {"amount": "0"}, "fully_return": "No"},
                {"id": "3", "settle_status": "SETTLED"}]
        saved, tap._pages = tap._pages, lambda *a, **k: [{"sku_orders": rows}]
        try:
            out = T.ineligible_day(None, "C", "2026-12-10")
        finally:
            tap._pages = saved
        self.assertEqual(out["orders"], 2)
        self.assertEqual(out["groups"], {"creator_standard_commission_rate,estimated_commission_base,fully_return=No": ["1"],
                                         "fully_return=No": ["2"]})


class RescanTests(unittest.TestCase):
    def rescan(self, clock):
        c, t = client({(ORD, None): (200, "orders_p2.json")})
        store = Store()
        store.get_cursor = store.cursors.get
        out = T.rescan_orders(c, "CIPH", store, NOW, clock=clock)
        return out, [call["body"]["create_time_ge"] for call in t.calls]

    def test_recent_days_first_then_the_older_ones(self):
        out, starts = self.rescan(lambda: 0)
        self.assertEqual(starts[0], int((NOW - T.RECENT).timestamp()))
        self.assertEqual(starts[14 * 4], int((NOW - T.LOOKBACK).timestamp()))
        self.assertEqual(len(starts), 60 * 4)
        self.assertTrue(out["recent"]["done"] and out["older"]["done"])

    def test_a_cursor_put_before_the_60_days_is_walked_forward(self):
        c, t = client({(ORD, None): (200, "orders_p2.json")})
        store = Store()
        store.get_cursor = store.cursors.get
        start = NOW - T.LOOKBACK - dt.timedelta(days=8)
        store.cursors[T.RESCAN_KEY] = start
        out = T.rescan_orders(c, "CIPH", store, NOW, clock=lambda: 0)
        self.assertEqual(t.calls[14 * 4]["body"]["create_time_ge"], int(start.timestamp()))
        self.assertEqual(len(t.calls), 68 * 4)
        self.assertTrue(out["older"]["done"])

    def test_a_slow_recent_pass_still_leaves_time_for_older_days(self):
        ticks = iter([0, 0, T.RECENT_BUDGET, T.RECENT_BUDGET, T.RESCAN_BUDGET])
        out, starts = self.rescan(lambda: next(ticks))
        self.assertEqual(starts, [int((NOW - T.RECENT).timestamp()), int((NOW - T.LOOKBACK).timestamp())])
        self.assertFalse(out["recent"]["done"])


class McnProbeTests(unittest.TestCase):
    ROWS = [{"id": "1", "sku_id": "a", "creator_username": "x", "shop_name": "S", "quantity": 2,
             "price": {"amount": "100"}, "settle_status": "SETTLED"},
            {"id": "1", "sku_id": "b", "creator_username": "x", "shop_name": "S", "quantity": 1,
             "price": {"amount": "50"}, "settle_status": "INELIGIBLE"},
            {"id": "2", "sku_id": "a", "creator_username": "y", "shop_name": "S", "quantity": 1,
             "price": {"amount": "10"}, "settle_status": "PENDING", "fully_return": "Yes"}]

    def test_totals_without_names_or_order_ids(self):
        out = tap.summarize_cap_orders(self.ROWS)
        self.assertEqual((out["rows"], out["orders"], out["creators"], out["shops"]), (3, 2, 2, 1))
        self.assertEqual((out["gmv"], out["gmv_without_cancelled_and_returned"]), (260, 200))
        self.assertNotIn('"x"', json.dumps(out))

    def test_reads_one_local_day_with_the_mcn_category(self):
        assets = [{"cipher": "TAPC", "category_id": "1", "category_name": "Match-Up", "market": "VN"},
                  {"cipher": "CAPC", "category_id": "2", "category_name": "Creator Management", "market": "VN"}]
        seen = {}

        def read(c, cipher, ge, lt, max_pages):
            seen.update(cipher=cipher, ge=ge, lt=lt)
            return self.ROWS, False

        saved = tap.list_category_assets, tap.read_cap_orders
        tap.list_category_assets, tap.read_cap_orders = (lambda c: assets), read
        try:
            out = T.mcn_day(None, "2026-11-15", "Asia/Ho_Chi_Minh")
        finally:
            tap.list_category_assets, tap.read_cap_orders = saved
        start = dt.datetime(2026, 11, 14, 17, 0, tzinfo=UTC).timestamp()
        self.assertEqual(seen, {"cipher": "CAPC", "ge": start, "lt": start + 86400})
        self.assertEqual((out["day"], out["orders"], out["truncated"]), ("2026-11-15", 2, False))

    def test_missing_mcn_category_names_what_is_authorized(self):
        saved = tap.list_category_assets
        tap.list_category_assets = lambda c: [{"cipher": "TAPC", "category_name": "Match-Up"}]
        try:
            with self.assertRaisesRegex(tap.PartnerTokenRequired, "Match-Up"):
                tap.cap_cipher(None)
        finally:
            tap.list_category_assets = saved


class ProductTests(unittest.TestCase):
    def test_new_then_unchanged_then_link_rates_are_kept(self):
        c, _ = client({(PROD, None): (200, "products.json")})
        store = Store()
        first = T.sync_products(c, "CIPH", store, "KCP-1", CID)
        row = store.rows[T.PRODUCT_DT]["KCPROD-" + PID]
        self.assertEqual((row["campaign"], row["total_commission_pct"], row["creator_commission_pct"]), ("KCP-1", 15.0, 10.0))
        again = T.sync_products(c, "CIPH", store, "KCP-1", CID)
        self.assertEqual((again["inserted"], again["updated"], again["unchanged"]), (0, 0, first["inserted"]))
        row.update(promotion_url="https://x", creator_commission_pct=8.0, partner_commission_pct=7.0, max_price=1.0)
        self.assertEqual(T.sync_products(c, "CIPH", store, "KCP-1", CID)["updated"], 1)
        row = store.rows[T.PRODUCT_DT]["KCPROD-" + PID]
        self.assertEqual((row["creator_commission_pct"], row["partner_commission_pct"], row["max_price"]), (8.0, 7.0, 525000.0))

    def test_optional_fields_are_stored_only_when_the_doctype_has_them(self):
        product = {"open_collab_commission_pct": 10.0, "image_url": "https://img/1", "sample_quota": 0, "inventory": 0,
                   "shop_name": "S" * 200, "category": "Baby formula", "category_id": "12222", "creator_commission_pct": 8.0}
        want = {"open_commission_pct": 10.0, "tiktok_creator_pct": 8.0, "image_url": "https://img/1", "tiktok_sample_stock": 0, "tap_stock": 0,
                "tap_shop_name": "S" * 140, "tap_category": "Baby formula", "tap_category_id": "12222"}
        store = T.TapStore()
        with mock.patch.object(T, "frappe", Site(columns=want)):
            self.assertEqual(store.optional_product_fields(product), want)
            self.assertEqual(store.optional_product_fields(dict.fromkeys(product)), {})
            self.assertEqual(store.optional_product_fields({"shop_name": "", "category": "", "category_id": ""}), {})
        with mock.patch.object(T, "frappe", Site(columns=[])):
            self.assertEqual(store.optional_product_fields(product), {})

    def pull(self, site, times=2):
        with mock.patch.object(T, "frappe", site), mock.patch.object(sync, "frappe", site):
            return [T.sync_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", T.TapStore(), "KCP-1", CID)
                    for _ in range(times)]

    def test_shop_category_and_stock_from_the_programme_page(self):
        site = Site(PRODUCT_COLUMNS + ("tap_shop_name", "tap_category", "tap_category_id", "tap_stock"))
        first, again = self.pull(site)
        row = next(r for r in site.rows.values() if r["tiktok_product_id"] == PID)
        self.assertEqual((row["tap_shop_name"], row["tap_category"], row["tap_category_id"], row["tap_stock"]),
                         ("Demo Store Vietnam", "Baby formula", "12222", 89))
        self.assertEqual((again["updated"], again["unchanged"]), (0, first["inserted"]))

    def test_the_rate_tiktok_reports_is_kept_beside_the_rate_of_the_link(self):
        site = Site(PRODUCT_COLUMNS + ("tiktok_creator_pct",))
        self.pull(site, times=1)
        row = next(r for r in site.rows.values() if r["tiktok_product_id"] == PID)
        row.update(promotion_url="https://x", creator_commission_pct=8.0, tiktok_creator_pct=0)
        self.pull(site, times=1)
        row = next(r for r in site.rows.values() if r["tiktok_product_id"] == PID)
        self.assertEqual((row["creator_commission_pct"], row["tiktok_creator_pct"]), (8.0, 10.0))

    def test_products_sync_on_a_site_without_the_new_fields(self):
        site = Site(PRODUCT_COLUMNS)
        first, again = self.pull(site)
        self.assertGreater(first["inserted"], 0)
        self.assertEqual(again["unchanged"], first["inserted"])
        self.assertNotIn("tap_stock", next(iter(site.rows.values())))


class PickedTests(unittest.TestCase):
    """Products that a campaign picked from a programme of another campaign, or of none."""

    def setUp(self):
        self.store = Store()
        self.listed = tap.list_campaign_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", CID)
        self.rows = self.store.rows[T.PRODUCT_DT]
        self.rows["PICK"] = {"name": "PICK", "campaign": "KCP-9", "tiktok_product_id": PID, "tap_campaign_id": CID, "max_price": 1.0}

    def test_only_picked_rows_are_refreshed(self):
        out = T.store_products(self.store, "KCP-9", CID, self.listed, own=False)
        self.assertEqual((out["inserted"], out["updated"], len(self.rows)), (0, 1, 1))
        self.assertEqual(self.rows["PICK"]["max_price"], 525000.0)

    def test_the_own_programme_leaves_a_product_picked_elsewhere_alone(self):
        self.rows["PICK"].update(tap_campaign_id="99", tap_shop_name="S", tap_stock=5)
        out = T.store_products(self.store, "KCP-9", CID, self.listed, own=True)
        self.assertEqual((out["inserted"], out["withdrawn"]), (len(self.listed) - 1, 0))
        self.assertEqual((self.rows["PICK"]["max_price"], self.rows["PICK"]["tap_stock"]), (1.0, 5))


class CatalogStore(Store):
    def __init__(self, shops):
        super().__init__()
        self.rows[T.CATALOG_DT] = {}
        self.shops, self.linked, self.picked, self.rollbacks = shops, {}, {}, 0

    def insert(self, doctype, values):
        super().insert(doctype, dict(values, name=values["tiktok_product_id"]) if doctype == T.CATALOG_DT else values)

    def catalog(self, ids):
        return set(ids) & set(self.rows[T.CATALOG_DT])

    def shop(self, name):
        return self.shops.get(name)

    def programme_campaigns(self):
        return self.linked

    def picked_programmes(self):
        return self.picked

    def rollback(self):
        self.rollbacks += 1


class CatalogTests(unittest.TestCase):
    SHOP = {"name": "7495", "shop_name": "Demo Store Vietnam", "organization": "Demo"}

    def run_all(self, store, programmes, fail=()):
        def products(c, cipher, programme):
            if programme in fail:
                raise TikTokApiError(1, "closed")
            return tap.list_campaign_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", CID)
        rows = [{"campaign_id": p, "status": st} for p, st in programmes]
        with mock.patch.object(T.tap, "list_campaigns", lambda *a, **k: rows), mock.patch.object(T, "read_products", products):
            return T.sync_programmes(None, "CIPH", store, "2027-01-02 04:50:00")

    def test_new_products_get_their_shop_and_client_once(self):
        store = CatalogStore({"Demo Store Vietnam": self.SHOP})
        out = self.run_all(store, [(CID, "ONGOING")])
        row = store.rows[T.CATALOG_DT][PID]
        self.assertEqual((row["tiktok_shop"], row["organization"], row["data_source"]), ("7495", "Demo", "TikTok API"))
        self.assertEqual(out["catalog"], len(store.rows[T.CATALOG_DT]))
        row["organization"] = "Changed by hand"
        self.assertEqual(self.run_all(store, [(CID, "ONGOING")])["catalog"], 0)
        self.assertEqual(store.rows[T.CATALOG_DT][PID]["organization"], "Changed by hand")

    def test_an_unknown_shop_is_reported_not_guessed(self):
        out = self.run_all(CatalogStore({}), [(CID, "ONGOING")])
        self.assertEqual(out["catalog"], 0)
        self.assertIn("Demo Store Vietnam", out["unknown_shops"])

    def test_one_read_per_programme_and_one_failure_stops_nothing(self):
        store = CatalogStore({"Demo Store Vietnam": self.SHOP})
        store.linked = {CID: ["KCP-1"], "55": ["KCP-5"]}
        out = self.run_all(store, [("55", "ONGOING"), ("66", "CLOSED"), (CID, "ONGOING")], fail=("55",))
        self.assertEqual((list(out["errors"]), store.rollbacks, out["programmes"]), (["55"], 1, 2))
        self.assertGreater(out["campaigns"]["KCP-1"]["inserted"], 0)

    def test_shop_names_match_without_case_and_only_when_unique(self):
        shops = [Row(name="1", shop_name="Demo  Store", organization="F"), Row(name="2", shop_name="Twin", organization="A"),
                 Row(name="3", shop_name="twin", organization="B"), Row(name="4", shop_name=None, organization="C")]
        with mock.patch.object(T, "frappe", types.SimpleNamespace(get_all=lambda *a, **k: shops)):
            store = T.TapStore()
            self.assertEqual(store.shop("demo store")["name"], "1")
            self.assertEqual((store.shop("Twin"), store.shop(""), store.shop(None), store.shop("Other")), (None,) * 4)


class PerformanceTests(unittest.TestCase):
    def page(self, creators, following=""):
        return {"promotion_creators": creators, "total_creator_count": 5, "next_page_token": following}

    def read(self, pages, max_pages=40, what=None):
        calls = []

        class Client:
            def paginate(self, method, path, query=None, body=None, max_pages=50):
                calls.append((method, path, query))
                return iter(pages[:max_pages])
        return (what or tap.product_performance)(Client(), "CIPH", CID, PID, max_pages=max_pages), calls

    def test_samples_that_left_the_shop_videos_and_lives(self):
        states = ("SHIPPED", "CONTENTPENDING", "CONTENT_PENDING", "PENDING", "AWAITING_SHIPMENT", "REJECTCANCELLED", None)
        rows = [{"free_sample_status": s, "video_count": 2, "room_count": 1, "creator": {"user_name": "secret.nick"}} for s in states]
        got, calls = self.read([self.page(rows[:4], "t"), self.page(rows[4:])])
        self.assertEqual((got["samples_sent"], got["videos"], got["lives"], got["creators"]), (3, 14, 7, 7))
        self.assertEqual(got["sample_status"]["CONTENTPENDING"], 2)  # one state, however TikTok spells it
        self.assertEqual((got["sample_status"]["UNKNOWN"], got["total_creators"], got["truncated"]), (1, 5, False))
        self.assertNotIn("secret.nick", json.dumps(got))
        self.assertEqual(calls[0][0:2], ("GET", f"/affiliate_partner/202508/campaigns/{CID}/products/{PID}/performance"))
        self.assertEqual(calls[0][2]["category_asset_cipher"], "CIPH")  # TikTok refuses the call without it (36009025)

    def test_only_the_asked_nicks_are_named(self):
        rows = [{"video_count": 2, "free_sample_status": "SHIPPED", "creator": {"user_name": "Mai.An"}},
                {"creator": {"user_name": "secret.nick"}}]
        got = self.read([self.page(rows)], what=lambda *a, **k: tap.product_performance(*a, handles=["@mai.an", "gone", ""], **k))[0]
        self.assertEqual(got["found"], {"mai.an": {"videos": 2, "lives": 0, "sample_status": "SHIPPED"}})
        self.assertNotIn("secret.nick", json.dumps(got))

    def test_only_waiting_requests_with_a_nick_are_listed(self):
        def row(state, nick="@Mai.An "):
            return {"free_sample_status": state, "commission": "1500", "creator": {"user_name": nick, "nick_name": "Mai", "follower_num": 9}}
        got, calls = self.read([self.page([row("PENDING"), row("SHIPPED", "b"), row("PENDING", ""), row(None)])], what=tap.sample_requests)
        self.assertEqual(got["waiting"], [{"handle": "mai.an", "name": "Mai", "followers": 9, "commission_pct": 15.0}])
        self.assertEqual((got["sample_status"], got["truncated"]), ({"PENDING": 2, "SHIPPED": 1, "UNKNOWN": 1}, False))
        self.assertEqual(calls[0][2]["category_asset_cipher"], "CIPH")

    def test_a_refused_product_does_not_hide_the_others_and_time_is_kept(self):
        def one(c, cipher, programme, pid):
            if pid == "2":
                raise TikTokApiError(1, "x")
            return {"product_id": pid, "waiting": []}
        with mock.patch.object(T.tap, "sample_requests", one):
            got = T.read_sample_requests(None, "CIPH", CID, ["1", "2", "3"], 10, lambda: 0)
            self.assertEqual([(r["product_id"], bool(r.get("error"))) for r in got["products"]], [("1", False), ("2", True), ("3", False)])
            late = T.read_sample_requests(None, "CIPH", CID, ["1", "2", "3"], 10, lambda: 11)
            self.assertEqual((len(late["products"]), late["left"]), (1, ["2", "3"]))

    def test_a_cut_off_list_says_so_and_no_creator_is_zero(self):
        self.assertTrue(self.read([self.page([], "t"), self.page([])], max_pages=1)[0]["truncated"])
        self.assertEqual(self.read([self.page([])])[0]["samples_sent"], 0)
        with self.assertRaises(ValueError):
            tap.product_performance(None, "CIPH", CID, "../x")

    def walk(self, answers, clock=lambda: 0, before=None):
        saved, rows = {}, [{"name": f"P{i}", "programme": CID, "tiktok_product_id": str(i), "tap_creators": (before or {}).get(f"P{i}")}
                           for i in range(len(answers))]
        store = types.SimpleNamespace(performance_rows=lambda: rows, commit=lambda: None,
                                      save_performance=lambda name, got, now: saved.update({name: got["videos"]}))

        def one(c, cipher, programme, product):
            ans = answers[int(product)]
            if isinstance(ans, Exception):
                raise ans
            return ans
        with mock.patch.object(T.tap, "product_performance", one):
            return T.sync_performance(None, "CIPH", store, 10, "now", clock), saved

    def test_nightly_walk_keeps_going_and_never_stores_half_a_list(self):
        good = {"truncated": False, "videos": 4, "creators": 2}
        out, saved = self.walk([good, TikTokApiError(1, "x"), {"truncated": True, "videos": 1, "creators": 1}, good])
        self.assertEqual((out["read"], out["errors"], saved), (3, 1, {"P0": 4, "P3": 4}))
        out, saved = self.walk([TikTokApiError(1, "x")] * 8)
        self.assertEqual((out["errors"], out["left"], saved), (5, 3, {}))
        times = iter([0, 11])
        self.assertEqual(self.walk([good, good], lambda: next(times))[0]["left"], 1)
        none = {"truncated": False, "videos": 0, "creators": 0}  # what TikTok answers for a product it does not know
        self.assertEqual(self.walk([none, none], before={"P0": 3})[1], {"P1": 0})

    def test_every_product_of_a_running_campaign_is_read_once_a_night(self):
        tables = {
            T.CAMPAIGN_DT: [{"name": "RUN", "status": "Running", T.TAP_FIELD: "77"}, {"name": "OWN", "status": "Running", T.TAP_FIELD: None},
                            {"name": "WAIT", "status": "Submitted to Ops", T.TAP_FIELD: "78"}],
            T.PRODUCT_DT: [{"name": n, "campaign": c, "tiktok_product_id": p, T.FROM_FIELD: own, "tap_creators": 0, "tap_performance_at": at}
                           for n, c, p, own, at in (("old", "RUN", "1", None, "2026-12-30 00:10:00"), ("new", "RUN", "2", "", None),
                                                    ("tonight", "RUN", "3", None, "2027-01-01 00:10:00"), ("noid", "RUN", None, None, None),
                                                    ("picked", "OWN", "4", "79", "2026-12-31 00:10:00"), ("nowhere", "OWN", "5", None, None),
                                                    ("waits", "WAIT", "6", None, None))]}

        class Row(dict):
            __getattr__ = dict.get

        def get_all(doctype, filters, fields, limit_page_length):
            hit = {"is": lambda v, w: bool(v), "in": lambda v, w: v in w, "=": lambda v, w: v == w}
            tests = [(k, *(w if isinstance(w, list) else ("=", w))) for k, w in filters.items()]
            return [Row({f: r[f] for f in fields}) for r in tables[doctype] if all(hit[op](r[k], w) for k, op, w in tests)]
        fake = types.SimpleNamespace(get_all=get_all, get_meta=lambda d: types.SimpleNamespace(has_field=lambda f: True),
                                     utils=types.SimpleNamespace(add_to_date=lambda d, hours: dt.datetime(2026, 12, 31, 13)))
        with mock.patch.object(T, "frappe", fake):
            rows = T.TapStore().performance_rows()
        self.assertEqual([(r["name"], r["programme"]) for r in rows], [("new", "77"), ("old", "77"), ("picked", "79")])


class ShowcaseTests(unittest.TestCase):
    """Links KOCs took: in the showcase or not, and the videos without the KOC handing them in."""
    URL = "https://www.tiktok.com/@mai.an/video/7412345678901234567"

    def row(self, nick="Mai.An", videos=0, lives=0):
        return {"video_count": videos, "room_count": lives, "affiliate_product_id": "55", "creator": {"user_name": nick, "creator_open_id": "openid_-1"}}

    def run_sync(self, rows, content=(), pulls=None, more="", clock=lambda: 0, sold=()):
        calls, saved, added = [], {}, []
        pulls = pulls or [{"name": "L1", "programme": CID, "tiktok_product_id": PID, "handles": ["mai.an"], "showcase_seen_at": None,
                           "tiktok_videos": 0}]

        class Client:
            def paginate(self, method, path, query=None, body=None, max_pages=50):
                if isinstance(rows, Exception):
                    raise rows
                return iter([{"promotion_creators": rows, "next_page_token": more}])

            def request(self, method, path, query=None, body=None):
                calls.append((method, path, query))
                if isinstance(content, Exception):
                    raise content
                return {"creator_content_statistics": list(content)}
        store = types.SimpleNamespace(showcase_pulls=lambda now: pulls, order_videos=lambda every: list(sold), commit=lambda: None, save_pull=lambda p, v: saved.update({p["name"]: v}),
                                      add_video=lambda p, v: added.append(v) or 1)
        return T.sync_showcase(Client(), "CIPH", store, 10, "now", clock), saved, added, calls

    def test_in_the_showcase_without_a_video_asks_no_more(self):
        out, saved, added, calls = self.run_sync([self.row(lives=2), self.row("other")])
        self.assertEqual(saved["L1"], {"in_showcase": 1, "tiktok_checked_at": "now", "tiktok_lives": 2, "showcase_seen_at": "now"})
        self.assertEqual((out["in_showcase"], added, calls), (1, [], []))

    def test_a_new_video_is_stored_by_itself(self):
        out, saved, added, calls = self.run_sync([self.row(videos=1)], [{"content_type": "VIDEO", "source_url": self.URL + "?q=x&t=1"}])
        self.assertEqual(added, [{"video_id": "7412345678901234567", "url": self.URL}])
        self.assertEqual((saved["L1"]["tiktok_videos"], out["new_videos"]), (1, 1))
        self.assertEqual(calls, [("GET", f"/affiliate_partner/202508/campaigns/{CID}/products/{PID}/creator/openid_-1/content/statistics",
                                  {"category_asset_cipher": "CIPH", "affiliate_product_id": "55", "content_type": "VIDEO"})])

    def test_the_count_waits_until_the_videos_are_read(self):
        for content in (TikTokApiError(1, "x"), []):  # refused, or not listed yet
            out, saved, added, _ = self.run_sync([self.row(videos=1)], content)
            self.assertNotIn("tiktok_videos", saved["L1"])
            self.assertEqual((saved["L1"]["in_showcase"], added), (1, []))
        out, saved, _, _ = self.run_sync([self.row(videos=1)], [{"source_url": "https://vt.tiktok.com/abc"}])
        self.assertEqual((saved["L1"]["tiktok_videos"], out["unread_videos"]), (1, 1))

    def test_a_missing_nick_is_out_only_when_the_list_is_whole(self):
        self.assertEqual(self.run_sync([self.row("other")])[1], {"L1": {"in_showcase": 0, "tiktok_checked_at": "now"}})
        self.assertEqual(self.run_sync([self.row("other")], more="t")[1], {})

    def test_no_time_and_errors(self):
        self.assertEqual(self.run_sync([self.row()], clock=lambda: 11)[0]["left"], 1)
        pulls = [{"name": str(i), "programme": CID, "tiktok_product_id": str(i), "handles": ["a"], "showcase_seen_at": None, "tiktok_videos": 0}
                 for i in range(8)]
        out, saved, _, _ = self.run_sync(TikTokApiError(1, "x"), pulls=pulls)
        self.assertEqual((out["errors"], out["left"], saved), (5, 3, {}))

    def test_a_video_only_the_orders_know_is_stored_too(self):
        out, _, added, _ = self.run_sync([self.row()], sold=[({"name": "L1"}, {"video_id": "1", "url": "u"})])
        self.assertEqual((out["new_videos"], out["new_videos_from_orders"], added), (0, 1, [{"video_id": "1", "url": "u"}]))

    def test_videos_of_the_orders(self):
        pull = {"tiktok_product_id": PID, "programme": CID, "handles": ["mai.an"], "profiles": ["TEMP-1", "K1"], "first_taken_at": "2027-01-01 08:00:00"}
        good = {"creator": "TEMP-1", "tiktok_product_id": PID, "tap_campaign_id": CID, "content_id": "7412345678901234567",
                "order_created_at": "2027-01-02 09:00:00"}
        site, _ = self.store({T.sync.ORDER_DT: [good, good, dict(good, content_id="7412345678901234568", order_created_at="2026-12-31 09:00:00"),
                                           dict(good, content_id="7412345678901234569", tiktok_product_id="9"),
                                           dict(good, content_id="7412345678901234570", tap_campaign_id="9"), dict(good, content_id="x")]})
        with mock.patch.object(T, "frappe", site):
            self.assertEqual(T.TapStore().order_videos([pull]), [(pull, {"video_id": "7412345678901234567", "url": self.URL})])
            self.assertEqual(T.TapStore().order_videos([]), [])

    def store(self, tables, exists=False, member=None, waits=True):
        made = []

        def get_all(doctype, filters=None, fields=None, pluck=None, limit_page_length=0):
            rows = [Row(r) for r in tables[doctype]]
            if doctype == "KOC Creator":
                rows = [r for r in rows if r.name in filters["name"][1]]
            return [r[pluck] for r in rows] if pluck else rows

        def get_doc(values):
            return types.SimpleNamespace(insert=lambda **k: made.append(values))
        site = types.SimpleNamespace(
            get_all=get_all, get_doc=get_doc, get_meta=lambda d: types.SimpleNamespace(has_field=lambda f: waits),
            db=types.SimpleNamespace(exists=lambda *a: exists, get_value=lambda *a, **k: member))
        return site, made

    def test_pulls_of_a_merged_profile_and_of_a_closed_campaign(self):
        pull = {"creator": "TEMP-1", "campaign": "C1", "campaign_product": "P", "tiktok_product_id": PID, "tap_program_id": CID}
        site, _ = self.store({T.CAMPAIGN_DT: [{"name": "C1"}], "KOC Creator": [
            {"name": "TEMP-1", "handle": "@Old", "merged_into_creator": "K1"}, {"name": "K1", "handle_norm": "mai.an"}],
            T.PULL_DT: [dict(pull, name="late", tiktok_checked_at="2027-01-01 06:30:09"), dict(pull, name="today", tiktok_checked_at="2027-01-02 06:30:09"), dict(pull, name="new"), dict(pull, name="shut", campaign="C2"),
                        dict(pull, name="ghost", creator="gone")]})
        with mock.patch.object(T, "frappe", site):
            got = T.TapStore().showcase_pulls("2027-01-02 07:30:00")
        self.assertEqual([(r["name"], r["koc"], r["handles"]) for r in got], [(n, "K1", ["mai.an", "old"]) for n in ("new", "late")])

    def test_a_video_is_added_once_and_for_a_deal_only_when_it_can_wait(self):
        pull = {"campaign": "C1", "campaign_product": "P", "koc": "K1", "handles": ["mai.an"]}
        video = {"video_id": "7412345678901234567", "url": self.URL}
        for exists, member, waits, want in ((False, None, True, 1), (False, {"name": "M", "stage": "Shortlisted"}, False, 1), (True, None, True, 0),
                                            (False, {"name": "M", "stage": "Agreed"}, True, 1), (False, {"name": "M", "stage": "Agreed"}, False, 0)):
            site, made = self.store({}, exists, member, waits)
            with mock.patch.object(T, "frappe", site):
                self.assertEqual((T.TapStore().add_video(pull, video), len(made)), (want, want))
            if made:
                self.assertEqual((made[0]["creator"], made[0]["ingestion_source"]), ("K1", "TikTok API"))


class WithdrawnTests(unittest.TestCase):
    """A product the programme no longer lists gets stock 0; a failed, empty or cut-off list changes nothing."""

    def setUp(self):
        self.store = Store()
        T.sync_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", self.store, "KCP-1", CID)
        rows = self.store.rows[T.PRODUCT_DT]
        rows["GONE"] = {"name": "GONE", "campaign": "KCP-1", "tiktok_product_id": "1", "tap_shop_name": "Shop", "tap_stock": 5,
                        "promotion_url": "https://x"}
        rows["PASTED"] = {"name": "PASTED", "campaign": "KCP-1", "tiktok_product_id": "2", "tap_stock": 5}

    def stocks(self):
        return [self.store.rows[T.PRODUCT_DT][n]["tap_stock"] for n in ("GONE", "PASTED")]

    def sync(self):
        return T.sync_products(client({(PROD, None): (200, "products.json")})[0], "CIPH", self.store, "KCP-1", CID)

    def test_only_a_row_the_sync_saw_before(self):
        self.assertEqual(self.sync()["withdrawn"], 1)
        self.assertEqual((self.stocks(), self.store.rows[T.PRODUCT_DT]["GONE"]["promotion_url"]), ([0, 5], "https://x"))
        self.assertEqual(self.sync()["withdrawn"], 0)

    def test_an_empty_or_cut_off_list_hides_nothing(self):
        with mock.patch.object(T.tap, "list_campaign_products", lambda *a, **k: []):
            self.assertEqual(self.sync()["withdrawn"], 0)
        with mock.patch.object(T, "PRODUCT_PAGES", 0):
            self.assertEqual(self.sync()["withdrawn"], 0)
        self.assertEqual(self.stocks(), [5, 5])


class RateTests(unittest.TestCase):
    """programme_rates: the live read the KOC portal walks a programme with."""

    def ask(self, programme=CID, token="", roles=("KOC Portal Gateway",), mock_mode=0, pages=7):
        asked = []

        class Client:
            def paginate(self, method, path, query=None, body=None, max_pages=50):
                asked.append((method, path, dict(query)))
                first = int((query or {}).get("page_token") or 0)
                for n in range(first, min(first + max_pages, pages)):
                    yield {"products": [{"id": str(n), "open_collaboration_commission_rate": 500, "total_commission_rate": 1000,
                                         "lowest_price": {"amount": "9000", "currency": "VND"}, "highest_price": {"amount": "12000", "currency": "VND"}, "inventory": n}],
                           "next_page_token": str(n + 1) if n + 1 < pages else ""}

        def throw(message, kind=ValueError):
            raise kind(message)

        fake = types.SimpleNamespace(_=lambda s: s, throw=throw, PermissionError=PermissionError,
                                     get_roles=lambda user: list(roles), session=types.SimpleNamespace(user="u"))
        with mock.patch.multiple(T, frappe=fake, _mock=lambda: mock_mode == 1, _connected=lambda: (Client(), "CIPH")):
            return T.programme_rates(programme, token), asked

    def test_walks_a_programme_in_turns(self):
        first, asked = self.ask()
        self.assertEqual([p["id"] for p in first["products"]], ["0", "1", "2", "3", "4"])
        self.assertEqual(first["products"][0], {"id": "0", "open_pct": 5.0, "total_pct": 10.0, "price_min": 9000.0, "price_max": 12000.0, "stock": 0})
        self.assertEqual((first["next"], asked[0][0], asked[0][2]["review_status"]), ("5", "GET", "APPROVED"))
        last, _ = self.ask(token=first["next"])
        self.assertEqual(([p["id"] for p in last["products"]], last["next"]), (["5", "6"], ""))

    def test_refuses_other_users_mock_mode_and_bad_ids(self):
        with self.assertRaises(PermissionError):
            self.ask(roles=("KOC User",))
        with self.assertRaises(ValueError):
            self.ask(mock_mode=1)
        with self.assertRaises(ValueError):
            self.ask(programme="1/../2")

    def test_programme_without_products(self):
        self.assertEqual(self.ask(pages=0)[0], {"products": [], "next": ""})


class OrderNickTests(unittest.TestCase):
    NAME = "KORD-576962796354307765-1729793769377925388"

    def store_order(self, site, times=1, **order):
        with mock.patch.object(T, "frappe", site), mock.patch.object(sync, "frappe", site):
            for _ in range(times):
                store, row = T.TapStore(), T.map_order(dict(orders()[0], **order))
                store.prefetch(sync.ORDER_DT, [row["name"]])
                stats = sync.upsert_order_rows([row], store, "2026-12-24 17:00:00", realm="TAP")
        return stats, site.rows[self.NAME]

    def test_order_of_an_unknown_koc_keeps_the_nick(self):
        stats, row = self.store_order(Site(ORDER_COLUMNS + ("creator_username",)), times=2)
        self.assertEqual((row["creator_username"], row.get("creator")), ("mebi.review", None))
        self.assertEqual(stats, {"inserted": 0, "updated": 0, "unchanged": 1})

    def test_order_with_a_koc_is_never_overwritten(self):
        site = Site(ORDER_COLUMNS + ("creator_username",), creators={"mebi.review": "KOC-NEW"})
        self.store_order(site)
        site.rows[self.NAME].update(creator="KOC-BY-STAFF", creator_username="old.nick")
        stats, row = self.store_order(site)
        self.assertEqual((row["creator"], row["creator_username"], stats["unchanged"]), ("KOC-BY-STAFF", "old.nick", 1))

    def test_an_order_stored_before_gets_only_its_nick(self):
        site = Site(ORDER_COLUMNS + ("creator_username",))
        self.store_order(site)
        site.rows[self.NAME].update(creator="KOC-1", creator_username=None, winning_realm="TSP_SELLER",
                                    sources_seen="TSP_SELLER, TAP", gross_gmv_amount=1.0)
        before = dict(site.rows[self.NAME])
        stats, row = self.store_order(site)
        self.assertEqual((stats["updated"], row), (1, dict(before, creator_username="mebi.review")))

    def test_order_without_a_nick_never_clears_the_stored_one(self):
        site = Site(ORDER_COLUMNS + ("creator_username",))
        self.store_order(site)
        stats, row = self.store_order(site, creator_username=None)
        self.assertEqual((row["creator_username"], stats["unchanged"]), ("mebi.review", 1))

    def test_the_programme_id_is_kept_also_without_a_campaign_and_under_seller_numbers(self):
        site = Site(ORDER_COLUMNS + ("creator_username",))
        _, row = self.store_order(site)
        tap_id = orders()[0]["campaign_id"]
        self.assertTrue(tap_id)
        self.assertEqual((row["tap_campaign_id"], row.get("campaign")), (tap_id, None))
        site.rows[self.NAME].update(tap_campaign_id=None, winning_realm="TSP_SELLER")
        stats, row = self.store_order(site)
        self.assertEqual((stats["updated"], row["tap_campaign_id"]), (1, tap_id))

    def test_orders_sync_on_a_site_without_the_field(self):
        site = Site(ORDER_COLUMNS, creators={"mebi.review": "KOC-1"})
        stats, row = self.store_order(site, times=2)
        self.assertEqual((row["creator"], stats["unchanged"]), ("KOC-1", 1))
        self.assertNotIn("creator_username", row)


class LinkTests(unittest.TestCase):
    def test_rates(self):
        self.assertEqual(T.link_rates(10, 8), (800, 2.0))
        self.assertEqual(T.link_rates(10, "7.55"), (755, 2.45))
        self.assertEqual(T.link_rates(10, 10), (1000, 0.0))
        for total, creator in ((0, 5), (10, 10.01), (10, 0), (10, -1), (None, 5)):
            with self.assertRaises(ValueError):
                T.link_rates(total, creator)

    def test_link_needs_a_write_client(self):
        c, t = client({})
        with self.assertRaises(WriteNotAllowed):
            tap.generate_link(c, "CIPH", CID, PID, 800)
        self.assertEqual(t.calls, [])

    def generate(self, rows, answers, meanwhile=None, **kw):
        """meanwhile: what another request stored after this one read the list and before it got the row lock."""
        docs, calls = {r["name"]: dict(r) for r in rows}, []

        def locked(dt_, name, for_update=False):
            self.assertTrue(for_update)
            docs[name].update((meanwhile or {}).get(name, {}))
            return Doc(**docs[name])

        class Doc(types.SimpleNamespace):
            def get(self, field):
                return getattr(self, field, None)

            def update(self, v):
                docs[self.name].update(v)

            def save(self, **k):
                pass

        class Client:
            def request(self, method, path, query=None, body=None):
                calls.append((path, body))
                ans = answers.pop(0)
                if isinstance(ans, Exception):
                    raise ans
                return {"product_promotion_link": ans}

        fake = types.SimpleNamespace(
            _=lambda s: s, throw=lambda m, *a: (_ for _ in ()).throw(ValueError(m)),
            get_all=lambda *a, **k: [Row(r) for r in rows],
            get_doc=locked, db=types.SimpleNamespace(commit=lambda: None))
        saved = T.frappe, T._campaign, T._connected
        T.frappe, T._campaign, T._connected = fake, lambda c, required=True: kw.pop("own", CID), lambda allow_write=False: (Client(), "CIPH")
        try:
            return T.generate_links("KCP-1", json.dumps([r["name"] for r in rows]), 8, **kw), docs, calls
        finally:
            T.frappe, T._campaign, T._connected = saved

    def row(self, i, **kw):
        return dict({"name": f"P{i}", "tiktok_product_id": str(i), "total_commission_pct": 10, "promotion_url": "",
                     "creator_commission_pct": 0}, **kw)

    def test_one_failure_does_not_stop_the_rest_and_old_links_stay(self):
        rows = [self.row(1), self.row(2), self.row(3, promotion_url="https://old"), self.row(4, total_commission_pct=5), self.row(5)]
        out, docs, calls = self.generate(rows, ["https://a", TikTokApiError(1, "no"), "http://not-https"])
        self.assertEqual([o["status"] for o in out], ["created", "error", "has_link", "error", "error"])
        self.assertEqual((docs["P1"]["promotion_url"], docs["P1"]["creator_commission_pct"], docs["P1"]["partner_commission_pct"]),
                         ("https://a", 8.0, 2.0))
        self.assertEqual((docs["P3"]["promotion_url"], docs["P5"]["promotion_url"]), ("https://old", ""))
        self.assertEqual(calls[0][1], {"creator_commission_rate": 800})
        self.assertEqual(len(calls), 3)

    def test_a_picked_product_uses_its_own_programme(self):
        out, _, calls = self.generate([self.row(1, tap_campaign_id="99"), self.row(2)], ["https://a", "https://b"])
        self.assertEqual([o["status"] for o in out], ["created", "created"])
        self.assertIn("/campaigns/99/products/1/", calls[0][0])
        self.assertIn(f"/campaigns/{CID}/products/2/", calls[1][0])

    def test_replace_and_limit(self):
        out, docs, _ = self.generate([self.row(3, promotion_url="https://old")], ["https://new"], replace=1)
        self.assertEqual((out[0]["status"], docs["P3"]["promotion_url"]), ("created", "https://new"))
        with self.assertRaises(ValueError):
            self.generate([self.row(i) for i in range(T.MAX_LINKS + 1)], [])

    def test_two_requests_at_once_make_one_link(self):
        first = {"P1": {"promotion_url": "https://first", "creator_commission_pct": 8.0}}
        for replace, before in ((0, self.row(1)), (1, self.row(1, promotion_url="https://zero", creator_commission_pct=10.0))):
            out, docs, calls = self.generate([before], [], meanwhile=first, replace=replace)
            self.assertEqual((out[0]["status"], docs["P1"]["promotion_url"], calls), ("has_link", "https://first", []))


if __name__ == "__main__":
    unittest.main()
