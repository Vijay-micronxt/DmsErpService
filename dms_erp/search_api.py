"""Header ⌘K search (BRD §1 "Global search bar (cmd+k style)") -- server-side, so it
covers every record rather than only whatever the frontend happened to have loaded,
and so it reaches documents with no screen of their own in the app yet (Sales/Purchase
Invoice, Payment Entry, Journal Entry, Delivery Note), which the frontend opens in the
ERPNext desk instead.

Two kinds of source:
  "app"  -- doctypes the app has its own screen for. Gated by the same roles as that
            screen's API (any staff role unless the source names its own).
  "desk" -- doctypes only the ERPNext desk can open. Gated by real doctype read
            permission, since that's exactly what decides whether the desk link works.

Search fields that don't exist on a site (the tally_* fields only exist where the Tally
migration ran) are dropped per site rather than erroring.
"""

import frappe
from frappe import _

from dms_erp.finance.payment_api import PAYMENT_READ_ROLES
from dms_erp.purchase.purchase_invoice_api import PURCHASE_INVOICE_READ_ROLES
from dms_erp.sales.delivery_note_api import DELIVERY_NOTE_READ_ROLES
from dms_erp.sales.invoice_api import INVOICE_READ_ROLES

STAFF_ROLES = {"DMS Sales", "DMS Purchase", "DMS Warehouse", "DMS Management", "DMS Finance", "System Manager", "Accounts User", "Accounts Manager"}
MIN_QUERY_LENGTH = 2
RESULTS_PER_DOCTYPE = 5

SOURCES = [
	{"doctype": "Customer", "label": "Dealers", "kind": "app", "title": "customer_name", "subtitle": ["customer_group", "custom_phone"],
	 "search": ["name", "customer_name", "custom_phone", "custom_gstin", "gstin"]},
	{"doctype": "Supplier", "label": "Suppliers", "kind": "app", "title": "supplier_name", "subtitle": ["supplier_group"],
	 "search": ["name", "supplier_name", "gstin"]},
	{"doctype": "Item", "label": "Items", "kind": "app", "title": "item_name", "subtitle": ["item_group", "custom_size"],
	 "search": ["name", "item_name"]},
	# 12 Nov 2026 rebuild -- "item" dropped from both lists: it moved to the
	# Inquiry Item child table, which this generic same-doctype field search
	# can't reach into. Searching an Inquiry by item code isn't wired up here
	# any more (dealer/status/contact/PO search still works) -- a real, accepted
	# reduction, not an oversight.
	{"doctype": "Inquiry", "label": "Inquiries", "kind": "app", "title": "name", "subtitle": ["dealer", "status"],
	 "search": ["name", "dealer", "contact_name", "contact_phone", "customer_po"]},
	{"doctype": "Quotation", "label": "Quotations", "kind": "app", "title": "name", "subtitle": ["customer_name", "status"],
	 "search": ["name", "party_name", "customer_name", "tally_voucher_no"]},
	{"doctype": "Sales Order", "label": "Orders", "kind": "app", "title": "name", "subtitle": ["customer_name", "status"],
	 "search": ["name", "customer", "customer_name", "po_no"]},
	{"doctype": "Purchase Order", "label": "Purchase Orders", "kind": "app", "title": "name", "subtitle": ["supplier_name", "status"],
	 "search": ["name", "supplier", "supplier_name", "tally_voucher_no"]},
	{"doctype": "Pickup Run", "label": "Pickup Runs", "kind": "app", "title": "name", "subtitle": ["supplier", "status"],
	 "search": ["name", "supplier", "vehicle_number"]},
	{"doctype": "Inward Truck", "label": "Inward Trucks", "kind": "app", "title": "vehicle_number", "subtitle": ["supplier", "lr_number", "status"],
	 "search": ["lr_number", "vehicle_number", "supplier", "po_reference"]},
	{"doctype": "Transporter", "label": "Transporters", "kind": "app", "title": "name", "subtitle": ["contact"],
	 "search": ["name", "contact"]},
	{"doctype": "Sample Request", "label": "Sample Requests", "kind": "app", "title": "name", "subtitle": ["dealer", "item", "approval_status"],
	 "search": ["name", "dealer", "item"]},
	{"doctype": "Insurance Claim", "label": "Claims", "kind": "app", "title": "name", "subtitle": ["supplier", "status"],
	 "search": ["name", "supplier", "insurer"]},
	{"doctype": "Sales Invoice", "label": "Sales Invoices", "kind": "app", "roles": INVOICE_READ_ROLES, "title": "name",
	 "subtitle": ["customer_name", "posting_date"],
	 "search": ["name", "customer", "customer_name", "tally_voucher_no", "tally_lr_no", "tally_vehicle_no", "tally_eway_bill_no"]},
	{"doctype": "Purchase Invoice", "label": "Purchase Invoices", "kind": "app", "roles": PURCHASE_INVOICE_READ_ROLES, "title": "name",
	 "subtitle": ["supplier_name", "posting_date"],
	 "search": ["name", "supplier", "supplier_name", "bill_no", "tally_voucher_no", "tally_lr_no", "tally_vehicle_no"]},
	{"doctype": "Payment Entry", "label": "Payments", "kind": "app", "roles": PAYMENT_READ_ROLES, "title": "name",
	 "subtitle": ["party_name", "posting_date"],
	 "search": ["name", "party", "party_name", "reference_no", "tally_voucher_no"]},
	{"doctype": "Journal Entry", "label": "Journal Entries", "kind": "desk", "title": "name", "subtitle": ["title", "posting_date"],
	 "search": ["name", "title", "cheque_no", "tally_voucher_no"]},
	{"doctype": "Delivery Note", "label": "Delivery Notes", "kind": "app", "roles": DELIVERY_NOTE_READ_ROLES, "title": "name",
	 "subtitle": ["customer_name", "posting_date"],
	 "search": ["name", "customer", "customer_name", "vehicle_no", "lr_no", "transporter_name", "tally_voucher_no", "tally_lr_no", "tally_vehicle_no"]},
]


def _existing(meta, fields: list[str]) -> list[str]:
	return [f for f in fields if f == "name" or meta.has_field(f)]


def _visible_sources() -> list[dict]:
	roles = set(frappe.get_roles())
	# One query for which of the doctypes exist on this site, not one `exists` per source (seventeen).
	existing = set(frappe.get_all("DocType", filters={"name": ["in", [s["doctype"] for s in SOURCES]]}, pluck="name"))

	def allowed(s: dict) -> bool:
		if s["kind"] == "desk":
			return frappe.has_permission(s["doctype"], "read")
		return bool(roles & s.get("roles", STAFF_ROLES))

	return [s for s in SOURCES if s["doctype"] in existing and allowed(s)]


def _search_source(source: dict, query: str) -> list[dict]:
	"""One source searched on its own. global_search runs every source in a single query (_search_all); this
	is the same search for one, kept as the reference that query is tested against."""
	meta = frappe.get_meta(source["doctype"])
	search_fields = _existing(meta, source["search"])
	subtitle_fields = _existing(meta, source["subtitle"])
	title_field = source["title"] if source["title"] == "name" or meta.has_field(source["title"]) else "name"
	pattern = f"%{query}%"
	rows = frappe.get_all(
		source["doctype"],
		or_filters={f: ["like", pattern] for f in search_fields},
		fields=list({"name", title_field, *subtitle_fields}),
		order_by="modified desc",
		limit_page_length=RESULTS_PER_DOCTYPE,
	)
	return [
		{
			"doctype": source["doctype"],
			"name": row.name,
			"title": str(row.get(title_field) or row.name),
			"subtitle": " · ".join(str(row.get(f)) for f in subtitle_fields if row.get(f)),
		}
		for row in rows
	]


def _search_all(sources: list[dict], query: str) -> dict[str, list[dict]]:
	"""Every source's matches ({doctype: [result, ...]}) from ONE query, a UNION ALL of the per-source
	searches. Each branch is _search_source's own: the same LIKE over the same fields, newest first, the first
	RESULTS_PER_DOCTYPE. Seventeen sources were seventeen round trips to the database for one keystroke.
	Field names are never user input (they come from SOURCES, checked against the doctype's meta); the
	search text is a bound parameter."""
	plans, branches = [], []
	for source in sources:
		meta = frappe.get_meta(source["doctype"])
		subtitle = _existing(meta, source["subtitle"])
		title = source["title"] if source["title"] == "name" or meta.has_field(source["title"]) else "name"
		search_fields = _existing(meta, source["search"])
		if search_fields:  # a source this site has none of the search fields for has nothing to match
			plans.append((source, title, subtitle, search_fields))
	width = max((len(subtitle) for _s, _t, subtitle, _f in plans), default=0)
	for index, (source, title, subtitle, search_fields) in enumerate(plans):
		matches = " or ".join(f"`{f}` like %(pattern)s" for f in search_fields)
		columns = [f"`{f}`" for f in subtitle] + ["null"] * (width - len(subtitle))
		select = ", ".join([f"{index} as src", "`name`", f"`{title}` as title_", *(f"{c} as s{k}" for k, c in enumerate(columns)), "`modified`"])
		branches.append(
			f"(select {select} from `tab{source['doctype']}` where {matches} order by `modified` desc limit {int(RESULTS_PER_DOCTYPE)})"
		)
	out: dict[str, list[dict]] = {}
	if not branches:
		return out
	rows = frappe.db.sql(
		f"select * from ({' union all '.join(branches)}) matched order by src, modified desc",
		{"pattern": f"%{query}%"},
		as_dict=True,
	)
	for row in rows:
		source, _title, subtitle, _fields = plans[row.src]
		out.setdefault(source["doctype"], []).append(
			{
				"doctype": source["doctype"],
				"name": row.name,
				"title": str(row.title_ or row.name),
				"subtitle": " · ".join(str(row[f"s{k}"]) for k in range(len(subtitle)) if row[f"s{k}"]),
			}
		)
	return out


def _add_items_by_dealer_code(found: dict[str, list[dict]], query: str) -> None:
	"""A dealer reads their own code (7SP-0001) off a catalogue or an order, so staff type that, not our item
	code. The code sits in the Item's Customer Items table, which the same-doctype search above cannot reach,
	so it is looked up on its own and folded into the Items group (after the direct matches, not past the limit)."""
	have = found.setdefault("Item", [])
	room = RESULTS_PER_DOCTYPE - len(have)
	if room <= 0:
		return
	rows = frappe.db.sql(
		"""select i.name, i.item_name, d.ref_code, d.customer_name from `tabItem Customer Detail` d
		join `tabItem` i on i.name = d.parent
		where d.parenttype = 'Item' and d.ref_code like %(pattern)s
		order by i.modified desc limit 20""",
		{"pattern": f"%{query}%"},
		as_dict=True,
	)
	seen = {r["name"] for r in have}
	for row in rows:
		if row.name in seen or room <= 0:
			continue
		seen.add(row.name)
		room -= 1
		dealer = f" · {row.customer_name}" if row.customer_name else ""
		have.append({"doctype": "Item", "name": row.name, "title": str(row.item_name or row.name), "subtitle": f"Dealer code {row.ref_code}{dealer}"})
	if not have:
		found.pop("Item")


@frappe.whitelist(methods=["GET"])
def global_search(query: str):
	if not set(frappe.get_roles()) & STAFF_ROLES and not any(
		frappe.has_permission(s["doctype"], "read") for s in SOURCES if s["kind"] == "desk"
	):
		frappe.throw(_("Search is only available to staff."), frappe.PermissionError)

	query = (query or "").strip()
	sources = _visible_sources()
	lowered = query.lower()
	doctypes = [
		{"doctype": s["doctype"], "label": s["label"], "kind": s["kind"]}
		for s in sources
		if lowered and (lowered in s["label"].lower() or lowered in s["doctype"].lower())
	]
	if len(query) < MIN_QUERY_LENGTH:
		return {"doctypes": doctypes, "groups": []}

	found = _search_all(sources, query)
	if any(s["doctype"] == "Item" for s in sources):
		_add_items_by_dealer_code(found, query)
	groups = [
		{"doctype": s["doctype"], "label": s["label"], "kind": s["kind"], "results": found[s["doctype"]]}
		for s in sources
		if found.get(s["doctype"])
	]
	return {"doctypes": doctypes, "groups": groups}
