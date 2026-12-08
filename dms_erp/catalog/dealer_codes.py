"""A dealer's own code for an item, kept in ERPNext's Customer Items table on the Item
(Item Customer Detail), so ERPNext also fills it onto that dealer's quotation, order and invoice lines.

That table may also hold rows for a Customer Group rather than one customer. Those are ERPNext users'
own and are not dealer codes: they are never listed here and are kept when a dealer's rows are
rewritten."""

import frappe
from frappe import _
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
