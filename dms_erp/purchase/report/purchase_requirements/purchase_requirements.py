"""The staff app's Purchase Requirements table, in Desk.

Nothing here is stored: the suggestions are worked out when the report runs, from stock, open orders,
inquiries and recent sales, by the same `reorder_suggestions` the staff app calls. A second formula in
a report would drift from the screen the buyers actually use, so this only reshapes its rows. Turning a
suggestion into a requirement still happens through Material Request (see requirement_api)."""

import frappe
from frappe import _

from dms_erp.purchase.reorder_api import reorder_suggestions


def execute(filters=None):
	filters = frappe._dict(filters or {})
	rows = reorder_suggestions(include_healthy=not filters.get("only_needs_attention"))

	if filters.get("urgency"):
		rows = [r for r in rows if r["urgency"] == filters.urgency]
	if filters.get("supplier"):
		rows = [r for r in rows if r["defaultSupplier"] == filters.supplier]

	groups = {i.name: i.item_group for i in frappe.get_all("Item", filters={"name": ["in", [r["productId"] for r in rows]]}, fields=["name", "item_group"])}
	if filters.get("item_group"):
		rows = [r for r in rows if groups.get(r["productId"]) == filters.item_group]

	data = [
		{
			"item": r["productId"],
			"item_group": groups.get(r["productId"]),
			"supplier": r["defaultSupplier"],
			"available": r["availableQty"],
			"on_order": r["openPurchaseOrderQty"],
			"avg_sales": r["avgMonthlySales"],
			"missed_demand": r["missedDemandQty"],
			"pending_inquiries": r["pendingInquiryQty"],
			"moq": r["moq"],
			"urgency": r["urgency"],
			"suggested": r["suggestedQty"],
			"why": "; ".join(r["reasons"]),
			"material_request": r["openRequirement"],
			"draft_po": r["draftPurchaseOrder"],
		}
		for r in rows
	]
	return _columns(), data


def _columns():
	columns = [
		{"fieldname": "item", "label": _("Item"), "fieldtype": "Link", "options": "Item", "width": 320},
		{"fieldname": "item_group", "label": _("Item Group"), "fieldtype": "Link", "options": "Item Group", "width": 130},
		{"fieldname": "supplier", "label": _("Default Supplier"), "fieldtype": "Link", "options": "Supplier", "width": 180},
		{"fieldname": "available", "label": _("Available (Boxes)"), "fieldtype": "Float", "width": 120},
		{"fieldname": "on_order", "label": _("On Order (Boxes)"), "fieldtype": "Float", "width": 120},
		{"fieldname": "avg_sales", "label": _("Avg Sales / Month"), "fieldtype": "Float", "width": 120},
		{"fieldname": "missed_demand", "label": _("Missed Demand"), "fieldtype": "Float", "width": 110},
		{"fieldname": "pending_inquiries", "label": _("Pending Inquiries"), "fieldtype": "Float", "width": 120},
		{"fieldname": "moq", "label": _("MOQ"), "fieldtype": "Float", "width": 80},
		{"fieldname": "urgency", "label": _("Urgency"), "fieldtype": "Data", "width": 90},
		{"fieldname": "suggested", "label": _("Suggested (Boxes)"), "fieldtype": "Float", "width": 120},
		{"fieldname": "why", "label": _("Why"), "fieldtype": "Data", "width": 420},
		{"fieldname": "material_request", "label": _("Open Material Request"), "fieldtype": "Link", "options": "Material Request", "width": 160},
		{"fieldname": "draft_po", "label": _("Draft Purchase Order"), "fieldtype": "Link", "options": "Purchase Order", "width": 160},
	]
	# Desk applies the reader's record permissions to every Link column and refuses the whole report
	# when they cannot read that doctype -- a purchase user without Purchase Order access would see
	# nothing at all. The figures are what they came for, so such a column is shown as plain text.
	for column in columns:
		if column["fieldtype"] == "Link" and not frappe.has_permission(column["options"], "read"):
			column["fieldtype"] = "Data"
			del column["options"]
	return columns
