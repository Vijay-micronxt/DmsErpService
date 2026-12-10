"""A dealer's own code for an item, kept in ERPNext's Customer Items table on the Item
(Item Customer Detail), so ERPNext also fills it onto that dealer's quotation, order and invoice lines.

That table may also hold rows for a Customer Group rather than one customer. Those are ERPNext users'
own and are not dealer codes: they are never listed here and are kept when a dealer's rows are
rewritten."""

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
	"""Whether this client wants dealer item codes on sales documents (DMS Sales Settings, off by default)."""
	return bool(frappe.utils.cint(frappe.db.get_single_value("DMS Sales Settings", "show_dealer_item_code")))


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

	A code equal to the item's own is the stand-in made when a sample is issued before the dealer's code
	is known (sample_api._grant_dealer_item_sample), not a name the dealer uses, so it is left blank."""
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


def ensure_rows(dealer: str, items: list[str]):
	"""A dealer-code row for each item, made the moment the item is enabled for the dealer, so every
	item a dealer can see has one to type their own code into. Pacific does not make up a dealer's
	code: the row holds Pacific's own item code until someone enters the dealer's (and screens hide a
	code equal to the item's own, see the staff app's dealerCodeFor).

	Rows are written directly rather than by saving the Item: an Item save re-runs every validation
	(HSN, naming) for a change to a child row, and a category switch adds hundreds."""
	if not items:
		return
	have = set(
		frappe.get_all(TABLE, filters={"parenttype": "Item", "customer_name": dealer, "parent": ["in", items]}, pluck="parent")
	)
	for item in items:
		if item in have:
			continue
		count = frappe.db.count(TABLE, {"parent": item, "parenttype": "Item", "parentfield": "customer_items"})
		frappe.get_doc(
			{
				"doctype": TABLE,
				"parent": item,
				"parenttype": "Item",
				"parentfield": "customer_items",
				"customer_name": dealer,
				"ref_code": item,
				"idx": count + 1,
			}
		).db_insert()
		frappe.clear_document_cache("Item", item)


def drop_stand_ins(dealer: str, items: list[str]):
	"""The reverse, when an item is switched off for the dealer: only the stand-in rows go (the code is
	still Pacific's own and no sample is out). A code the dealer really gave is kept, so switching an
	item off and on again does not lose it."""
	for item in items:
		frappe.db.delete(
			TABLE,
			{"parent": item, "parenttype": "Item", "customer_name": dealer, "ref_code": item, "custom_sample_issued": 0},
		)
		frappe.clear_document_cache("Item", item)
