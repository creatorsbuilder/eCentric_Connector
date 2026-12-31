"""eCentric's staff see and change only the clients they are in charge of, in every list and record, whichever page or API asks.

A `KOC User` without `KOC Manager` works for the clients whose `KOC Brand Store.account_lead` they are, and on eCentric's own
campaigns. Off until the default SWITCH is "1": before anybody is in charge of a client, nobody would see one.
Not covered: code and script reports that read with frappe.get_all or SQL. They have to ask first, for example with
frappe.get_list on the campaign.
"""
try:
    import frappe
except ImportError:  # offline unit tests
    frappe = None

SWITCH = "koc_staff_scope"
STAFF = "KOC User"
WIDE = {"System Manager", "KOC Manager"}
CAMPAIGN, STORE, PRODUCT, ORDER = "KOC Campaign", "KOC Brand Store", "KOC Product", "KOC Affiliate Order Item"
BY_CAMPAIGN = ("KOC Campaign Member", "KOC Campaign Product", "KOC Broadcast Campaign", "KOC Message Job", "KOC Message Outbox",
               "KOC Content Submission", "KOC Tracked Video", "KOC Sample Request", "KOC Deal Offer", "KOC Live Session",
               "KOC Smart Link", "KOC Spark Ad Code", "KOC Link Pull", "KOC Daily Metric")
BY_CLIENT = {"KOC Brand Proposal": "organization", "KOC Brand Approval Log": "organization", "KOC Brand Send Rule": "organization",
             "Omisell Connection": "organization", "KOC TAP Monthly Rollup": "organization", "KOC TAP Content": "primary_organization"}
DOCTYPES = (CAMPAIGN, STORE, ORDER, *BY_CAMPAIGN, *BY_CLIENT)


def clients(user=None):
    """The organizations a member of staff works for (companies and brands), or None when the person is not limited."""
    user = user or frappe.session.user
    roles = set(frappe.get_roles(user))
    if user == "Administrator" or STAFF not in roles or roles & WIDE or str(frappe.db.get_default(SWITCH) or "") != "1":
        return None
    rows = frappe.get_all(STORE, filters={"account_lead": user}, fields=["customer_organization", "brand_organization"], limit_page_length=0)
    return sorted({o for r in rows for o in (r.get("customer_organization"), r.get("brand_organization")) if o})


def query(user=None, doctype=None):
    """permission_query_conditions: the rows of a list, a count or a report."""
    mine = clients(user)
    if mine is None or doctype not in DOCTYPES:
        return ""
    names = "(" + ", ".join(frappe.db.escape(o) for o in mine or [""]) + ")"
    own = f"COALESCE(sc.run_for, '') = 'eCentric' OR COALESCE(sc.organization, '') = '' OR sc.organization IN {names}"
    table = f"`tab{doctype}`"
    if doctype == CAMPAIGN:
        return "(" + own.replace("sc.", table + ".") + ")"
    if doctype == STORE:
        return f"({table}.customer_organization IN {names} OR {table}.brand_organization IN {names})"
    if doctype == ORDER:
        return (f"{table}.tiktok_product_id IN (SELECT sp.name FROM `tab{PRODUCT}` sp LEFT JOIN `tabTikTok Shop` ss ON ss.name = sp.tiktok_shop"
                f" WHERE COALESCE(NULLIF(sp.organization, ''), ss.organization) IN {names})")
    if doctype in BY_CLIENT:
        field = f"{table}.{BY_CLIENT[doctype]}"
        return f"(COALESCE({field}, '') = '' OR {field} IN {names})"
    return f"(COALESCE({table}.campaign, '') = '' OR {table}.campaign IN (SELECT sc.name FROM `tab{CAMPAIGN}` sc WHERE {own}))"


def allowed(doc, ptype=None, user=None):
    """has_permission: one record, also a new or a changed one. A hook can only refuse; anything but True refuses.

    A changed record counts twice, as it is stored and as it would be: moving another client's record to an own one is no way in."""
    mine = clients(user)
    if mine is None or doc.doctype not in DOCTYPES:
        return True
    if not _mine(doc.doctype, doc, mine):
        return False
    stored = None if doc.is_new() else frappe.db.get_value(doc.doctype, doc.name, _fields(doc.doctype), as_dict=True)
    return not stored or _mine(doc.doctype, stored, mine)


def _fields(doctype):
    return {CAMPAIGN: ["run_for", "organization"], STORE: ["customer_organization", "brand_organization"],
            ORDER: ["tiktok_product_id"]}.get(doctype) or [BY_CLIENT.get(doctype, "campaign")]


def _mine(doctype, row, mine):
    if doctype == CAMPAIGN:
        return row.get("run_for") == "eCentric" or not row.get("organization") or row.get("organization") in mine
    if doctype == STORE:
        return row.get("customer_organization") in mine or row.get("brand_organization") in mine
    if doctype == ORDER:
        product = frappe.db.get_value(PRODUCT, row.get("tiktok_product_id") or "", ["organization", "tiktok_shop"], as_dict=True) or {}
        return (product.get("organization") or frappe.db.get_value("TikTok Shop", product.get("tiktok_shop") or "", "organization")) in mine
    if doctype in BY_CLIENT:
        return not row.get(BY_CLIENT[doctype]) or row.get(BY_CLIENT[doctype]) in mine
    if not row.get("campaign"):
        return True
    return _mine(CAMPAIGN, frappe.db.get_value(CAMPAIGN, row.get("campaign"), _fields(CAMPAIGN), as_dict=True) or {}, mine)
