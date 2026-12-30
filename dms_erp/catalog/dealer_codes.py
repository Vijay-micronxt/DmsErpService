"""A dealer's own code for an item, kept in ERPNext's Customer Items table on the Item
(Item Customer Detail), so ERPNext also fills it onto that dealer's quotation, order and invoice lines.

That table may also hold rows for a Customer Group rather than one customer. Those are ERPNext users'
own and are not dealer codes: they are never listed here and are kept when a dealer's rows are
rewritten."""

import re

import frappe
from frappe import _
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.utils import cint

TABLE = "Item Customer Detail"


def serialize(row) -> dict:
	return {"dealer": row.customer_name, "customerItemCode": row.ref_code, "sampleIssued": bool(row.get("custom_sample_issued"))}


def of_item(item_doc) -> list[dict]:
	return [serialize(row) for row in item_doc.customer_items if row.customer_name]


def of_items(items: list[str]) -> dict[str, list[dict]]:
	"""One query for a whole page of products."""
	found: dict[str, list[dict]] = {}
	for row in frappe.get_all(
		TABLE,
		filters={"parent": ["in", items], "parenttype": "Item", "customer_name": ["is", "set"]},
		fields=["parent", "customer_name", "ref_code", "custom_sample_issued"],
		order_by="idx asc",
	):
		found.setdefault(row.parent, []).append(serialize(row))
	return found


def item_for(dealer: str, code: str) -> str | None:
	if not dealer or not code:
		return None
	return frappe.db.get_value(TABLE, {"customer_name": dealer, "ref_code": code, "parenttype": "Item"}, "parent")


def codes_for(dealer: str, items: list[str]) -> dict[str, str]:
	"""item -> this dealer's code for it."""
	rows = frappe.get_all(
		TABLE, filters={"parent": ["in", items], "parenttype": "Item", "customer_name": dealer}, fields=["parent", "ref_code"]
	)
	return {row.parent: row.ref_code for row in rows}


def row_for(item_doc, dealer: str):
	return next((row for row in item_doc.customer_items if row.customer_name == dealer), None)


def replace(item_doc, rows: list[dict]):
	"""The product form sends the whole list of dealer codes as {dealer, customer_item_code,
	sample_issued}. The date a sample was issued is not on that form, so it is carried over."""
	dates = {row.customer_name: row.get("custom_sample_issued_date") for row in item_doc.customer_items if row.customer_name}
	kept = [row for row in item_doc.customer_items if not row.customer_name]
	item_doc.set("customer_items", kept)
	for row in rows or []:
		dealer, code = row.get("dealer"), (row.get("customer_item_code") or "").strip()
		if not dealer or not code:
			frappe.throw(_("Each dealer code needs a dealer and a code."), frappe.ValidationError)
		item_doc.append(
			"customer_items",
			{
				"customer_name": dealer,
				"ref_code": code,
				"custom_sample_issued": cint(row.get("sample_issued")),
				"custom_sample_issued_date": dates.get(dealer),
			},
		)


LINE_DOCTYPES = ("Inquiry Item", "Quotation Item", "Sales Order Item", "Delivery Note Item", "Sales Invoice Item")


def shown() -> bool:
	"""Whether this client uses dealer item codes at all (DMS Sales Settings "Generate Dealer Code", off
	by default). One switch for both halves, because a code nobody sees is clutter and a code shown
	without being generated is a blank: off means no code is made and only the item name shows (in
	ERP Desk, the staff app, the dealer portal, print formats and the catalog export); on makes a code
	for every item a dealer can order and shows it."""
	return bool(frappe.utils.cint(frappe.db.get_single_value("DMS Sales Settings", "show_dealer_item_code")))


def dealer_code_shown() -> bool:
	"""`shown`, under the name print formats call it by."""
	return shown()


def apply_visibility(show: bool):
	"""Show or hide the "Customer's Item Code" column on every sales line in ERP Desk."""
	for doctype in LINE_DOCTYPES:
		make_property_setter(doctype, "customer_item_code", "hidden", int(not show), "Check", validate_fields_for_doctype=False)
		make_property_setter(doctype, "customer_item_code", "in_list_view", int(show), "Check", validate_fields_for_doctype=False)
		frappe.clear_cache(doctype=doctype)


def fill_lines(doc, method=None):
	"""ERPNext keeps the dealer's code in a "Customer's Item Code" field on every sales line but fills
	it only from its own item form, so a document made from the staff app, the dealer portal or an
	import carried none. This fills it on every save, which is what lets ERP Desk show it.

	A code equal to the item's own is an old placeholder from before codes were generated, not a code,
	so it is left blank."""
	if doc.docstatus == 2:
		return
	# An Inquiry names its dealer and its line's item differently from ERPNext's own documents.
	dealer = (
		doc.get("customer")
		or (doc.get("party_name") if doc.get("quotation_to") == "Customer" else None)
		or doc.get("dealer")
	)
	items = list({row.get("item_code") or row.get("item") for row in doc.get("items") or []} - {None, ""})
	if not dealer or not items:
		return
	codes = codes_for(dealer, items)
	for row in doc.get("items"):
		item = row.get("item_code") or row.get("item")
		code = codes.get(item)
		row.customer_item_code = code if code and code != item else None


def dealer_prefix(dealer: str) -> str:
	"""The first three letters or digits of the dealer's name, the same prefix their item codes carry
	(7SP-0001), so a sample QR and the dealer's own codes can be read as belonging to one dealer."""
	name = frappe.db.get_value("Customer", dealer, "customer_name") or dealer
	return re.sub(r"[^A-Za-z0-9]", "", name)[:3].upper() or "DLR"


def new_codes(dealer: str, count: int) -> list[str]:
	"""The next `count` codes for this dealer: the first three letters or digits of their name and a
	running number, e.g. 7SP-0001. Numbered per dealer, so two dealers may hold the same code; every
	lookup by code is already scoped to one dealer (item_for)."""
	prefix = dealer_prefix(dealer)
	used = frappe.get_all(
		TABLE, filters={"parenttype": "Item", "customer_name": dealer, "ref_code": ["like", f"{prefix}-%"]}, pluck="ref_code"
	)
	# A code someone typed that merely starts the same way does not move the counter.
	numbers = [int(m.group(1)) for code in used if (m := re.fullmatch(rf"{prefix}-(\d+)", code, re.IGNORECASE))]
	last = max(numbers, default=0)
	return [f"{prefix}-{last + n:04d}" for n in range(1, count + 1)]


def ensure_rows(dealer: str, items: list[str]):
	"""A dealer code for each item, generated the moment the item is enabled for the dealer (client
	requirement). A code already there is never changed, whether generated earlier or typed in as the
	dealer's own, so switching an item off and on again keeps it. A row still holding the item's own
	code (the old placeholder) gets a real one.

	Rows are written directly rather than by saving the Item: an Item save re-runs every validation
	(HSN, naming) for a change to a child row, and a category switch adds hundreds.

	Does nothing while the "Generate Dealer Code" setting is off (see `shown`); ticking it later runs
	generate_for_all_dealers, which fills in what was skipped."""
	if not items or not shown():
		return
	rows = frappe.get_all(
		TABLE,
		filters={"parenttype": "Item", "customer_name": dealer, "parent": ["in", items]},
		fields=["name", "parent", "ref_code"],
	)
	have = {row.parent: row for row in rows}
	need = [item for item in items if item not in have or have[item].ref_code == item]
	for item, code in zip(need, new_codes(dealer, len(need))):
		if item in have:
			frappe.db.set_value(TABLE, have[item].name, "ref_code", code)
		else:
			count = frappe.db.count(TABLE, {"parent": item, "parenttype": "Item", "parentfield": "customer_items"})
			frappe.get_doc(
				{
					"doctype": TABLE,
					"parent": item,
					"parenttype": "Item",
					"parentfield": "customer_items",
					"customer_name": dealer,
					"ref_code": code,
					"idx": count + 1,
				}
			).db_insert()
		frappe.clear_document_cache("Item", item)


def generate_for_all_dealers(dealers: list[str] | None = None):
	"""Makes the code for every item already enabled for a dealer. Run in the background when the
	"Generate Dealer Code" setting is ticked, because with every item enabled for every dealer that is
	one row per dealer per item: far too many for the request that saved the setting. It is safe to
	run again (a code already there is never changed), so one interrupted part-way is finished by
	saving the setting off and on, or by calling this directly. Committed per dealer for the same
	reason: a failure late on keeps the dealers already done. `dealers` limits it to some."""
	for dealer in dealers or frappe.get_all("Dealer Catalog", pluck="name"):
		items = frappe.get_all("Dealer Catalog Item", filters={"parent": dealer}, pluck="item")
		ensure_rows(dealer, sorted(items))
		frappe.db.commit()
