"""Freight on a quotation, sales order, delivery note and sales invoice.

The `custom_freight` field is the amount staff type, before GST. It used to be only that field, which
ERPNext's totals never saw, so a dealer was quoted freight and then billed without it. On save it is
now kept as one charge row at the top of the taxes table, posted to the account set in DMS Sales
Settings, and the GST rows are pointed at it so GST is charged on goods plus freight -- how Pacific's
existing invoices bill it, and what india_compliance reads into each line's taxable value.

Only the row marked `custom_dms_freight` is ever touched: a freight charge typed straight into the
taxes table, or imported from Tally, is left alone.

An order billed or dispatched in parts shares its freight by the value of goods in each part, the last
part taking what is left. ERPNext's own mapper would copy the whole charge onto every part.
"""

import frappe
from frappe import _
from frappe.utils import flt

# doctype -> the item field naming the sales order it came from
_ORDER_LINK = {"Delivery Note": "against_sales_order", "Sales Invoice": "sales_order"}


def before_validate(doc, method=None):
	# A submitted document's totals are fixed; only a draft being saved or submitted is worked on.
	if not doc.meta.has_field("custom_freight") or doc.get("_action") in ("cancel", "update_after_submit"):
		return
	# Worked out once, when the part is first saved; staff may then change it. An amendment keeps
	# the figure it is amending.
	if doc.is_new() and doc.doctype in _ORDER_LINK and not doc.get("amended_from"):
		_take_share(doc)
	_sync_charge(doc)


def charged(doc) -> float:
	"""The freight already inside doc's grand total. 0 for a document saved before freight was
	carried as a charge, whose total does not include its custom_freight."""
	return sum(flt(row.tax_amount) for row in doc.get("taxes") or [] if row.get("custom_dms_freight"))


def tax_rows(doc) -> list:
	"""The tax rows without the freight charge, for screens that show freight on its own line."""
	return [row for row in doc.get("taxes") or [] if not row.get("custom_dms_freight")]


def _take_share(doc):
	if doc.get("is_return"):
		# Goods coming back do not by themselves refund the transport; staff enter it if it does.
		if flt(doc.custom_freight) > 0:
			doc.custom_freight = 0
		return

	link = _ORDER_LINK[doc.doctype]
	orders = list(dict.fromkeys(row.get(link) for row in doc.items if row.get(link)))
	if not orders:
		return
	freights = {
		name: flt(frappe.db.get_value("Sales Order", name, "custom_freight")) for name in orders
	}
	if not any(freights.values()):
		return

	share = 0.0
	for order, freight in freights.items():
		if not freight:
			continue
		total = _value(frappe.get_all("Sales Order Item", filters={"parent": order}, fields=["qty", "rate"]))
		this = _value([row for row in doc.items if row.get(link) == order])
		before = _value(
			frappe.get_all(
				f"{doc.doctype} Item",
				filters={link: order, "docstatus": ["<", 2], "qty": [">", 0], "parent": ["!=", doc.name or ""]},
				fields=["qty", "rate"],
			)
		)
		if not total:
			share += freight if not before else 0
		elif before + this >= total - 0.01:
			share += freight - flt(freight * min(before, total) / total, 2)
		else:
			share += flt(freight * this / total, 2)
	doc.custom_freight = flt(max(share, 0), 2)


def _value(rows) -> float:
	return sum(flt(row.get("qty")) * flt(row.get("rate")) for row in rows)


def _sync_charge(doc):
	freight = flt(doc.custom_freight)
	if freight < 0 and not doc.get("is_return"):
		frappe.throw(_("Freight cannot be negative."), frappe.ValidationError)
	if not freight and not any(row.get("custom_dms_freight") for row in doc.get("taxes") or []):
		return

	_load_template_rows(doc)
	_remove_charge(doc)
	if freight:
		_add_charge(doc, freight)


def _load_template_rows(doc):
	"""ERPNext fills a chosen tax template only into an empty table, and the freight row would make
	it look filled."""
	if doc.get("taxes_and_charges") and not tax_rows(doc):
		from erpnext.controllers.accounts_controller import get_taxes_and_charges

		for row in get_taxes_and_charges("Sales Taxes and Charges Template", doc.taxes_and_charges) or []:
			doc.append("taxes", row)


def _remove_charge(doc):
	rows = list(doc.get("taxes") or [])
	for position in sorted((i for i, row in enumerate(rows, 1) if row.get("custom_dms_freight")), reverse=True):
		del rows[position - 1]
		for row in rows:
			ref = int(row.row_id or 0)
			if ref == position:
				row.charge_type, row.row_id = "On Net Total", None
			elif ref > position:
				row.row_id = str(ref - 1)
	_set_rows(doc, rows)


def _add_charge(doc, freight: float):
	account = frappe.db.get_single_value("DMS Sales Settings", "freight_account")
	if not account or frappe.get_cached_value("Account", account, "company") != doc.company:
		frappe.throw(
			_("Set the Freight Account for {0} in DMS Sales Settings before adding freight.").format(doc.company),
			frappe.ValidationError,
		)
	rows = list(doc.get("taxes") or [])
	for row in rows:
		if row.row_id:
			row.row_id = str(int(row.row_id) + 1)
		elif row.charge_type == "On Net Total":
			row.charge_type, row.row_id = "On Previous Row Total", "1"
	charge = doc.append(
		"taxes",
		{
			"charge_type": "Actual",
			"account_head": account,
			"description": "Freight",
			"tax_amount": freight,
			"cost_center": frappe.get_cached_value("Company", doc.company, "cost_center"),
			"custom_dms_freight": 1,
		},
	)
	_set_rows(doc, [charge, *rows])


def _set_rows(doc, rows: list):
	doc.set("taxes", rows)
	for index, row in enumerate(doc.get("taxes"), start=1):
		row.idx = index
