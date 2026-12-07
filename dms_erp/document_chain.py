"""Where a document came from and what it became, across the whole sales and buying chain.

Sales: Inquiry -> (Dealer PO) -> Quotation -> Sales Order -> Delivery Note -> Sales Invoice -> Payment.
Buying: Purchase Requirement -> Purchase Order -> Purchase Receipt -> Purchase Invoice -> Payment.

ERPNext's own "Connections" tab shows only one step either side, so staff had to open each record
to find the next. This follows every step, upwards and downwards separately: a payment shows the
order and inquiry behind it, but not the other payments of that order, which are not part of its
own story.

Named queries on the link fields rather than Frappe's generic linked-document walk, for the same
reason document_api._blockers does: that walk scans every dynamic link on the site.
"""

import frappe
from frappe import _

# A safety stop, not a page size: a chain this long is a data problem, not something to render.
MAX_DOCUMENTS = 120

_SALES_ROLES = {"DMS Sales", "DMS Finance", "DMS Management", "System Manager", "Accounts User", "Accounts Manager"}
_PURCHASE_ROLES = {"DMS Purchase", "DMS Finance", "DMS Management", "System Manager", "Accounts User", "Accounts Manager"}
_STAFF_ROLES = _SALES_ROLES | _PURCHASE_ROLES | {"DMS Warehouse"}

# doctype -> (stage, side, date field, amount field)
_KINDS = {
	"Inquiry": ("inquiry", "sales", "date", None),
	"Dealer Purchase Order": ("dealerPo", "sales", "po_date", None),
	"Quotation": ("quotation", "sales", "transaction_date", "grand_total"),
	"Sales Order": ("salesOrder", "sales", "transaction_date", "grand_total"),
	"Delivery Note": ("deliveryNote", "sales", "posting_date", "grand_total"),
	"Sales Invoice": ("salesInvoice", "sales", "posting_date", "grand_total"),
	"Material Request": ("requirement", "purchase", "transaction_date", None),
	"Purchase Order": ("purchaseOrder", "purchase", "transaction_date", "grand_total"),
	"Purchase Receipt": ("purchaseReceipt", "purchase", "posting_date", "grand_total"),
	"Purchase Invoice": ("purchaseInvoice", "purchase", "posting_date", "grand_total"),
	# Which side a payment is on depends on the payment itself.
	"Payment Entry": ("payment", None, "posting_date", "paid_amount"),
}


def _rows(doctype: str, filters: dict, field: str) -> set:
	return {value for value in frappe.get_all(doctype, filters=filters, pluck=field, order_by=None) if value}


def _linked(target: str, doctype: str, filters: dict, field: str = "parent") -> set:
	return {(target, name) for name in _rows(doctype, filters, field)}


def _value(doctype: str, name: str, field: str, target: str) -> set:
	value = frappe.db.get_value(doctype, name, field)
	return {(target, value)} if value else set()


def _payments(doctype: str, name: str) -> set:
	return _linked("Payment Entry", "Payment Entry Reference", {"reference_doctype": doctype, "reference_name": name})


def _children(doctype: str, name: str) -> set:
	"""The documents made from this one. Where ERPNext lets two be made in either order (invoice
	then delivery note, invoice then receipt), the goods document is treated as the earlier step so
	the chain reads the same way every time."""
	if doctype == "Inquiry":
		return (
			_value("Inquiry", name, "linked_quotation", "Quotation")
			| _value("Inquiry", name, "linked_sales_order", "Sales Order")
			| _linked("Quotation", "Quotation", {"custom_inquiry": name}, "name")
			| _linked("Dealer Purchase Order", "Dealer Purchase Order", {"inquiry": name}, "name")
			| _linked("Material Request", "Material Request", {"custom_source_inquiry": name}, "name")
			| _linked("Purchase Order", "Purchase Order", {"custom_source_inquiry": name}, "name")
		)
	if doctype == "Dealer Purchase Order":
		return _value(doctype, name, "quotation", "Quotation") | _value(doctype, name, "sales_order", "Sales Order")
	if doctype == "Quotation":
		return _linked("Sales Order", "Sales Order Item", {"prevdoc_docname": name})
	if doctype == "Sales Order":
		return (
			_linked("Delivery Note", "Delivery Note Item", {"against_sales_order": name})
			| _linked("Sales Invoice", "Sales Invoice Item", {"sales_order": name})
			| _linked("Material Request", "Material Request Item", {"sales_order": name})
			| _linked("Purchase Order", "Purchase Order", {"custom_drop_ship_sales_order": name}, "name")
			| _linked("Purchase Order", "Purchase Order Item", {"sales_order": name})
			| _payments(doctype, name)
		)
	if doctype == "Delivery Note":
		return _linked("Sales Invoice", "Sales Invoice Item", {"delivery_note": name}) | _linked(
			"Sales Invoice", "Delivery Note Item", {"parent": name}, "against_sales_invoice"
		)
	if doctype == "Material Request":
		return _linked("Purchase Order", "Purchase Order Item", {"material_request": name})
	if doctype == "Purchase Order":
		return (
			_linked("Purchase Receipt", "Purchase Receipt Item", {"purchase_order": name})
			| _linked("Purchase Invoice", "Purchase Invoice Item", {"purchase_order": name})
			| _payments(doctype, name)
		)
	if doctype == "Purchase Receipt":
		return _linked("Purchase Invoice", "Purchase Invoice Item", {"purchase_receipt": name}) | _linked(
			"Purchase Invoice", "Purchase Receipt Item", {"parent": name}, "purchase_invoice"
		)
	if doctype in ("Sales Invoice", "Purchase Invoice"):
		return _payments(doctype, name)
	return set()


def _parents(doctype: str, name: str) -> set:
	"""The documents this one was made from: _children read the other way round."""
	if doctype == "Dealer Purchase Order":
		return _value(doctype, name, "inquiry", "Inquiry")
	if doctype == "Quotation":
		return (
			_value("Quotation", name, "custom_inquiry", "Inquiry")
			| _linked("Inquiry", "Inquiry", {"linked_quotation": name}, "name")
			| _linked("Dealer Purchase Order", "Dealer Purchase Order", {"quotation": name}, "name")
		)
	if doctype == "Sales Order":
		return (
			_linked("Quotation", "Sales Order Item", {"parent": name}, "prevdoc_docname")
			| _linked("Inquiry", "Inquiry", {"linked_sales_order": name}, "name")
			| _linked("Dealer Purchase Order", "Dealer Purchase Order", {"sales_order": name}, "name")
		)
	if doctype == "Delivery Note":
		return _linked("Sales Order", "Delivery Note Item", {"parent": name}, "against_sales_order")
	if doctype == "Sales Invoice":
		return (
			_linked("Sales Order", "Sales Invoice Item", {"parent": name}, "sales_order")
			| _linked("Delivery Note", "Sales Invoice Item", {"parent": name}, "delivery_note")
			| _linked("Delivery Note", "Delivery Note Item", {"against_sales_invoice": name})
		)
	if doctype == "Material Request":
		return _value(doctype, name, "custom_source_inquiry", "Inquiry") | _linked(
			"Sales Order", "Material Request Item", {"parent": name}, "sales_order"
		)
	if doctype == "Purchase Order":
		return (
			_linked("Material Request", "Purchase Order Item", {"parent": name}, "material_request")
			| _value(doctype, name, "custom_source_inquiry", "Inquiry")
			| _value(doctype, name, "custom_drop_ship_sales_order", "Sales Order")
			| _linked("Sales Order", "Purchase Order Item", {"parent": name}, "sales_order")
		)
	if doctype == "Purchase Receipt":
		return _linked("Purchase Order", "Purchase Receipt Item", {"parent": name}, "purchase_order")
	if doctype == "Purchase Invoice":
		return (
			_linked("Purchase Order", "Purchase Invoice Item", {"parent": name}, "purchase_order")
			| _linked("Purchase Receipt", "Purchase Invoice Item", {"parent": name}, "purchase_receipt")
			| _linked("Purchase Receipt", "Purchase Receipt Item", {"purchase_invoice": name})
		)
	if doctype == "Payment Entry":
		return {
			(row.reference_doctype, row.reference_name)
			for row in frappe.get_all(
				"Payment Entry Reference", filters={"parent": name}, fields=["reference_doctype", "reference_name"], order_by=None
			)
			if row.reference_doctype in _KINDS
		}
	return set()


def _walk(start: tuple, step) -> set:
	seen, queue = set(), [start]
	while queue and len(seen) < MAX_DOCUMENTS:
		for found in step(*queue.pop(0)):
			if found != start and found not in seen:
				seen.add(found)
				queue.append(found)
	return seen


# order -> (its goods document, its invoice)
_ORDER_BRANCHES = {
	"Sales Order": ("Delivery Note", "Sales Invoice"),
	"Purchase Order": ("Purchase Receipt", "Purchase Invoice"),
}


def _other_branch(start: tuple, before: set, after: set) -> tuple[set, set]:
	"""Goods and invoice are usually made side by side from one order, so neither is upstream of the
	other: read strictly, an invoice would show no delivery note although the order has been
	delivered. Reading an invoice or payment, the order's goods documents are added as earlier steps;
	reading a delivery note or receipt, its invoices and their payments as later ones."""
	doctype = start[0]
	earlier, later = set(), set()
	for order in before:
		if order[0] not in _ORDER_BRANCHES:
			continue
		goods, invoice = _ORDER_BRANCHES[order[0]]
		if doctype in (invoice, "Payment Entry"):
			earlier |= {found for found in _children(*order) if found[0] == goods}
		elif doctype == goods:
			for found in _children(*order):
				if found[0] == invoice:
					later |= {found} | _walk(found, _children)
	return before | earlier, (after | later) - before - earlier - {start}


def _describe(keys: set, roles: set) -> list[dict]:
	by_doctype: dict[str, list] = {}
	for doctype, name in keys:
		by_doctype.setdefault(doctype, []).append(name)

	described = []
	for doctype, names in by_doctype.items():
		stage, side, date_field, amount_field = _KINDS[doctype]
		fields = ["name", f"{date_field} as date"]
		if amount_field:
			fields.append(f"{amount_field} as amount")
		meta = frappe.get_meta(doctype)
		if meta.is_submittable:
			fields.append("docstatus")
		if meta.has_field("status"):
			fields.append("status")
		if doctype == "Payment Entry":
			fields.append("payment_type")
		if doctype == "Dealer Purchase Order":
			fields.append("customer_po_number")

		for row in frappe.get_all(doctype, filters={"name": ["in", names]}, fields=fields, order_by=None):
			row_stage, row_side = stage, side
			if doctype == "Payment Entry":
				row_side = "sales" if row.payment_type == "Receive" else "purchase"
				row_stage = "customerPayment" if row_side == "sales" else "supplierPayment"
			docstatus = row.get("docstatus") or 0
			if meta.is_submittable and docstatus != 1:
				status = "Cancelled" if docstatus == 2 else "Draft"
			else:
				status = row.get("status") or ("Submitted" if meta.is_submittable else "")
			may_see_money = bool(roles & (_SALES_ROLES if row_side == "sales" else _PURCHASE_ROLES))
			described.append(
				{
					"doctype": doctype,
					"name": row.name,
					"stage": row_stage,
					"side": row_side,
					"status": status,
					"cancelled": docstatus == 2,
					"date": str(row.date) if row.date else None,
					"amount": row.get("amount") if may_see_money else None,
					"reference": row.get("customer_po_number"),
				}
			)
	return sorted(described, key=lambda d: (d["date"] or "", d["name"]))


@frappe.whitelist(methods=["GET"])
def get_document_chain(doctype: str, name: str) -> dict:
	roles = set(frappe.get_roles(frappe.session.user))
	if not roles & _STAFF_ROLES:
		frappe.throw(_("Only staff can see how documents are connected."), frappe.PermissionError)
	if doctype not in _KINDS:
		frappe.throw(_("{0} is not part of the document chain.").format(doctype), frappe.ValidationError)
	if not frappe.db.exists(doctype, name):
		frappe.throw(_("{0} {1} was not found.").format(doctype, name), frappe.DoesNotExistError)

	start = (doctype, name)
	before = _walk(start, _parents)
	after = _walk(start, _children) - before
	before, after = _other_branch(start, before, after)
	documents = _describe(before | after | {start}, roles)
	for document in documents:
		key = (document["doctype"], document["name"])
		document["relation"] = "current" if key == start else "before" if key in before else "after"
	return {"doctype": doctype, "name": name, "documents": documents}
