"""Staff scope: the conditions really run on sqlite and must agree with the check of a single record."""
import os
import sqlite3
import sys
import unittest
from unittest import mock

APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

from ecentric_tiktok import access as A  # noqa: E402

ROWS = {
    "KOC Brand Store": [{"name": "S1", "customer_organization": "Mine Co", "brand_organization": "Mine Brand", "account_lead": "an@ec.vn"},
                        {"name": "S2", "customer_organization": "Other Co", "brand_organization": None, "account_lead": "binh@ec.vn"}],
    "KOC Campaign": [{"name": "C-mine", "organization": "Mine Brand", "run_for": "Client"}, {"name": "C-co", "organization": "Mine Co", "run_for": "Client"},
                     {"name": "C-other", "organization": "Other Co", "run_for": "Client"}, {"name": "C-ec", "organization": "Other Co", "run_for": "eCentric"},
                     {"name": "C-none", "organization": None, "run_for": "Client"}],
    "KOC Campaign Member": [{"name": "M-" + c, "campaign": c} for c in ("C-mine", "C-other", "C-ec")] + [{"name": "M-", "campaign": None}],
    "KOC Brand Proposal": [{"name": "P1", "organization": "Mine Co"}, {"name": "P2", "organization": "Other Co"}],
    "KOC TAP Content": [{"name": "V1", "primary_organization": "Mine Co"}, {"name": "V2", "primary_organization": "Other Co"}, {"name": "V3", "primary_organization": None}],
    "TikTok Shop": [{"name": "T1", "organization": "Mine Brand"}, {"name": "T2", "organization": "Other Co"}],
    "KOC Product": [{"name": "1", "organization": "Mine Co", "tiktok_shop": None}, {"name": "2", "organization": "", "tiktok_shop": "T1"},
                    {"name": "3", "organization": None, "tiktok_shop": "T2"}, {"name": "4", "organization": None, "tiktok_shop": None}],
    "KOC Affiliate Order Item": [{"name": "O" + p, "tiktok_product_id": p} for p in ("1", "2", "3", "4", "9")] + [{"name": "O", "tiktok_product_id": None}],
}
SEEN = {"KOC Brand Store": ["S1"], "KOC Campaign": ["C-co", "C-ec", "C-mine", "C-none"], "KOC Campaign Member": ["M-", "M-C-ec", "M-C-mine"],
        "KOC Brand Proposal": ["P1"], "KOC TAP Content": ["V1", "V3"], "KOC Affiliate Order Item": ["O1", "O2"]}


class Doc(dict):
    __getattr__ = dict.get

    def is_new(self):
        return bool(self.get("fresh"))


class Site:
    """The few frappe calls access.py makes, on ROWS."""
    roles, switch, session = {"KOC User"}, "1", mock.Mock(user="an@ec.vn")

    def __init__(self):
        self.db = self

    def get_roles(self, user):
        return self.roles

    def get_default(self, key):
        return self.switch

    def escape(self, text):
        return "'" + str(text).replace("'", "''") + "'"

    def get_all(self, doctype, filters, fields, limit_page_length):
        return [r for r in ROWS[doctype] if all(r.get(k) == v for k, v in filters.items())]

    def get_value(self, doctype, name, field, as_dict=False):
        row = next((r for r in ROWS[doctype] if r["name"] == name), None)
        return row if row is None or as_dict else row.get(field)


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.site = Site()
        patch = mock.patch.object(A, "frappe", self.site)
        patch.start()
        self.addCleanup(patch.stop)

    def listed(self, doctype, user="an@ec.vn"):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        for name, rows in ROWS.items():
            cols = list(rows[0])
            db.execute(f"CREATE TABLE `tab{name}` ({', '.join(cols)})")
            db.executemany(f"INSERT INTO `tab{name}` VALUES ({','.join('?' * len(cols))})", [[r.get(c) for c in cols] for r in rows])
        where = A.query(user, doctype=doctype)
        return sorted(r[0] for r in db.execute(f"SELECT name FROM `tab{doctype}`" + (f" WHERE {where}" if where else "")))

    def test_a_list_and_a_record_agree(self):
        for doctype, names in SEEN.items():
            self.assertEqual(self.listed(doctype), names, doctype)
            self.assertEqual(sorted(r["name"] for r in ROWS[doctype] if A.allowed(Doc(r, doctype=doctype), "read", "an@ec.vn")), names, doctype)

    def test_in_charge_of_nobody_sees_no_client(self):
        self.assertEqual(self.listed("KOC Campaign", "new@ec.vn"), ["C-ec", "C-none"])
        self.assertEqual(self.listed("KOC Affiliate Order Item", "new@ec.vn"), [])

    def test_managers_other_roles_and_a_site_without_the_switch_are_not_limited(self):
        for roles, switch, user in (({"KOC User", "KOC Manager"}, "1", "m@ec.vn"), ({"KOC Finance"}, "1", "f@ec.vn"),
                                    ({"KOC User"}, None, "an@ec.vn"), ({"KOC User"}, "1", "Administrator")):
            self.site.roles, self.site.switch = roles, switch
            self.assertEqual(A.query(user, doctype="KOC Campaign"), "")
            self.assertIs(A.allowed(Doc(ROWS["KOC Campaign"][2], doctype="KOC Campaign"), "write", user), True)

    def test_a_record_cannot_be_moved_in_or_made_for_another_client(self):
        taken = Doc(name="C-other", doctype="KOC Campaign", organization="Mine Co", run_for="Client")
        self.assertIs(A.allowed(taken, "write"), False)
        given = Doc(name="C-mine", doctype="KOC Campaign", organization="Other Co", run_for="Client")
        self.assertIs(A.allowed(given, "write"), False)
        for campaign, ok in (("C-mine", True), ("C-other", False), ("C-ec", True)):
            self.assertIs(A.allowed(Doc(doctype="KOC Campaign Member", campaign=campaign, fresh=1), "create"), ok)

    def test_a_name_with_a_quote_stays_text(self):
        with mock.patch.dict(ROWS, {"KOC Brand Store": [{"name": "S", "customer_organization": "O'Brand') OR 1=1 --", "brand_organization": None, "account_lead": "q@ec.vn"}]}):
            self.assertEqual(self.listed("KOC Brand Proposal", "q@ec.vn"), [])

    def test_hooks_cover_the_same_records(self):
        from ecentric_tiktok import hooks
        self.assertEqual(set(hooks.has_permission), set(A.DOCTYPES))
        self.assertEqual(set(hooks.permission_query_conditions), set(A.DOCTYPES) | {"KOC Creator"})


if __name__ == "__main__":
    unittest.main()
