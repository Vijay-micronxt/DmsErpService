"""Picking — a genuine custom doctype (Pick Task). ERPNext's native Pick List exists
but is a coarser, all-or-nothing document per pick run; Pacific wants one row per
order line with a suggested bay, a partially-allocatable qty, a named picker and a
simple Pending/Allocated/Picked status, which Pick List doesn't model at that
granularity. Auto-allocation reads live stock from warehouse/utils.py — nothing here
owns its own view of what's on hand.

Marking a task Picked is what order_api._assert_lines_ready_for_delivery checks before
letting an order move to Dispatched — the actual stock movement happens there, against
every line's own `suggested_bay`/`batch_no`, not here (a task being Picked records that
staff physically did it; the Delivery Note is posted once, for the whole order, at the
moment that movement is real).
"""

import frappe
from frappe import _

from dms_erp.pagination import clamp
from dms_erp.warehouse.utils import available_for_item, suggest_bays

PICKING_WRITE_ROLES = {"DMS Warehouse", "DMS Management", "System Manager"}


def _assert_can_manage_picking():
	if not set(frappe.get_roles(frappe.session.user)) & PICKING_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can manage picking."), frappe.PermissionError)


def _serialize(doc) -> dict:
	return {
		"id": doc.name,
		"orderNumber": doc.sales_order,
		"itemCode": doc.item,
		"batchNumber": doc.batch_no,
		"damagedStock": bool(doc.get("damaged_stock")),
		"qty": doc.qty,
		"allocated": doc.allocated_qty,
		"suggestedBayId": doc.suggested_bay,
		"picker": doc.picker,
		"status": doc.status,
		# When it last changed: for a Picked task that is when it was picked (nothing edits it afterwards).
		"updatedAt": str(doc.modified),
	}


def list_all_pick_tasks(order: str | None = None) -> list[dict]:
	"""Unpaginated — for internal callers (dashboard) that need the full result set,
	not a page of it. list_pick_tasks (the whitelisted endpoint) is the paginated one."""
	filters = {"sales_order": order} if order else {}
	names = frappe.get_all("Pick Task", filters=filters, pluck="name", order_by="creation asc")
	return [_serialize(frappe.get_doc("Pick Task", name)) for name in names]


@frappe.whitelist(methods=["GET"])
def list_pick_tasks(
	order: str | None = None, search: str | None = None, status: str | None = None, limit: int = 20, offset: int = 0
):
	limit, offset = clamp(limit, offset)
	# Pick Task's own name is a random hash (autoname: hash), not something a user
	# would ever type — item code is the human-facing identifier on this screen.
	filters = {"sales_order": order} if order else {}
	if search:
		filters["item"] = ["like", f"%{search}%"]
	if status:
		filters["status"] = status
	total = frappe.db.count("Pick Task", filters=filters)
	# Asking for one status is how a "recently picked" history is read: newest first. Without it the list
	# stays oldest first, as every existing caller expects.
	names = frappe.get_all(
		"Pick Task",
		filters=filters,
		pluck="name",
		order_by="modified desc" if status else "creation asc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return {
		"items": [_serialize(frappe.get_doc("Pick Task", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


def ensure_pick_tasks(order: str):
	"""Create one Pick Task per Sales Order line, skipping lines that already have
	one. Called when an order enters the Picking stage (see order_api.advance_order_stage)."""
	so = frappe.get_doc("Sales Order", order)
	existing = set(frappe.get_all("Pick Task", filters={"sales_order": order}, pluck="sales_order_item"))

	created = []
	for row in so.items:
		# A line the supplier delivers to the dealer is never picked from our bays.
		if row.name in existing or row.delivered_by_supplier:
			continue
		item_group = frappe.get_cached_value("Item", row.item_code, "item_group")
		# ISS-2026-00678 -- a line the dealer explicitly asked for against damaged/
		# insurance-claim stock (custom_damaged_stock, carried from the source
		# Inquiry/Quotation line) must be picked from a Damages Bay specifically, not
		# suggested a normal "main" bay -- suggest_bays already supports this via `kind`.
		kind = "damage" if row.get("custom_damaged_stock") else "normal"
		suggestion = suggest_bays(item_group, row.qty, kind=kind)["main"]
		suggested_bay = suggestion[0]["bay"]["id"] if suggestion else None

		doc = frappe.get_doc(
			{
				"doctype": "Pick Task",
				"sales_order": order,
				"sales_order_item": row.name,
				"item": row.item_code,
				"damaged_stock": kind == "damage",
				"qty": row.qty,
				"suggested_bay": suggested_bay,
				"status": "Pending",
			}
		)
		doc.insert(ignore_permissions=True)
		created.append(_serialize(doc))
	return created


@frappe.whitelist(methods=["POST"])
def auto_allocate(task: str):
	_assert_can_manage_picking()

	doc = frappe.get_doc("Pick Task", task)
	available = available_for_item(doc.item)
	allocated = min(doc.qty, available)

	doc.allocated_qty = allocated
	doc.status = "Allocated" if allocated > 0 else "Pending"
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def patch_task(task: str, patch: dict | str):
	_assert_can_manage_picking()
	patch = frappe.parse_json(patch)

	field_map = {"picker": "picker", "status": "status", "allocated": "allocated_qty", "batchNumber": "batch_no", "suggestedBayId": "suggested_bay"}

	doc = frappe.get_doc("Pick Task", task)
	for key, value in patch.items():
		fieldname = field_map.get(key)
		if fieldname:
			doc.set(fieldname, value)
	doc.save(ignore_permissions=True)
	return _serialize(doc)
