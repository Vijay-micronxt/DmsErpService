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
from frappe.utils import flt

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
		"itemGroup": frappe.get_cached_value("Item", doc.item, "item_group"),
		"batchNumber": doc.batch_no,
		"damagedStock": bool(doc.get("damaged_stock")),
		"qty": doc.qty,
		"allocated": doc.allocated_qty,
		"suggestedBayId": doc.suggested_bay,
		"picker": doc.picker,
		"status": doc.status,
		"createdAt": str(doc.creation),
		# Whether the box was scanned when the pick was confirmed -- the server cannot see a scan
		# itself, so this is the floor screen's own word for it, kept so a hand-confirmed pick is
		# visible afterwards instead of looking the same as a scanned one.
		"scanned": bool(doc.get("confirmed_by_scan")),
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
	order: str | None = None,
	search: str | None = None,
	status: str | None = None,
	bay: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int = 20,
	offset: int = 0,
	pending_first: bool = False,
):
	limit, offset = clamp(limit, offset)
	# Pick Task's own name is a random hash (autoname: hash), not something a user
	# would ever type — item code is the human-facing identifier on this screen.
	filters = {"sales_order": order} if order else {}
	if bay:
		filters["suggested_bay"] = bay
	if from_date and to_date:
		filters["creation"] = ["between", [f"{from_date} 00:00:00", f"{to_date} 23:59:59"]]
	elif from_date:
		filters["creation"] = [">=", f"{from_date} 00:00:00"]
	elif to_date:
		filters["creation"] = ["<=", f"{to_date} 23:59:59"]
	# An order number is as likely to be typed as an item code, so the search takes either.
	or_filters = [["item", "like", f"%{search}%"], ["sales_order", "like", f"%{search}%"]] if search else None
	if status:
		filters["status"] = status
	total = len(frappe.get_all("Pick Task", filters=filters, or_filters=or_filters, pluck="name")) if or_filters else frappe.db.count("Pick Task", filters=filters)
	if pending_first and not status:
		return {
			"items": [_serialize(frappe.get_doc("Pick Task", name)) for name in _names_pending_first(filters, offset, limit, or_filters)],
			"total": total,
			"limit": limit,
			"offset": offset,
		}
	# Asking for one status is how a "recently picked" history is read: newest first. Without it the list
	# stays oldest first, as every existing caller expects.
	names = frappe.get_all(
		"Pick Task",
		filters=filters,
		or_filters=or_filters,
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


def _names_pending_first(filters: dict, offset: int, limit: int, or_filters: list | None = None) -> list[str]:
	"""Work still to do, oldest first, then finished picks, newest first, as one list that pages
	normally. A picker opening this on a phone should not scroll past a day of finished picks to
	reach the task that needs them. Done as two reads rather than one ORDER BY on status, because
	"Pending, Allocated, Picked" is not alphabetical and Frappe will not take a CASE expression there."""
	to_do = {**filters, "status": ["!=", "Picked"]}
	to_do_count = len(frappe.get_all("Pick Task", filters=to_do, or_filters=or_filters, pluck="name"))
	names = []
	if offset < to_do_count:
		names = frappe.get_all(
			"Pick Task", filters=to_do, or_filters=or_filters, pluck="name", order_by="creation asc", limit_start=offset, limit_page_length=limit
		)
	if len(names) < limit:
		names += frappe.get_all(
			"Pick Task",
			filters={**filters, "status": "Picked"},
			or_filters=or_filters,
			pluck="name",
			order_by="modified desc",
			limit_start=max(0, offset - to_do_count),
			limit_page_length=limit - len(names),
		)
	return names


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
		# Where the boxes actually are comes first. suggest_bays answers "where would new stock of this
		# category go", so it pointed at an empty sample bay for an item whose 66 boxes sat in C2 and the
		# picker was sent to a shelf with nothing on it.
		suggested_bay = _bay_holding_stock(row.item_code, kind == "damage")
		if not suggested_bay:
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
	if patch.get("status") == "Picked":
		doc.confirmed_by_scan = 1 if patch.get("scanned") else 0
	doc.save(ignore_permissions=True)
	return _serialize(doc)


def assert_allocation_is_sane(doc) -> None:
	"""The rules the picking screen used to enforce on its own (a disabled button), checked
	on the final state of the task by Pick Task.validate, so every way of saving one -- the
	staff app, the Desk form, a script, a stale tab -- is held to them.

	Picked without anything allocated is the case that mattered: dispatch only checks that a
	task is Picked, so a task ticked off with nothing behind it let the order through as if
	the boxes had been pulled. Over-allocating is refused for the same reason -- more than
	the order asked for is never a real pick."""
	allocated = flt(doc.allocated_qty)
	if allocated < 0:
		frappe.throw(_("Allocated quantity cannot be negative."), frappe.ValidationError)
	if allocated > flt(doc.qty):
		frappe.throw(
			_("Cannot allocate {0} boxes of {1}: the order only asks for {2}.").format(allocated, doc.item, doc.qty),
			frappe.ValidationError,
		)
	if doc.status == "Picked" and allocated <= 0:
		frappe.throw(
			_("Allocate stock for {0} before marking it picked -- nothing is allocated yet.").format(doc.item),
			frappe.ValidationError,
		)
	# Only at the moment it becomes Picked: stock leaves the bays at dispatch, so a task picked days ago
	# is rightly allowed to be re-saved after the shelf has since emptied. Without this a line of an item
	# with no stock at all was ticked "picked" (the app sends the allocation along with the status, so the
	# check above is satisfied by the number alone) and the order sailed to Ready to Dispatch; it was
	# only the delivery note that finally refused it.
	if doc.status == "Picked" and (doc.is_new() or doc.has_value_changed("status")):
		on_hand = _pickable_stock(doc)
		if allocated > on_hand + 0.0001:
			frappe.throw(
				_("Only {0} boxes of {1} are in stock to pick, but {2} are marked picked. Receive the stock first.").format(
					flt(on_hand), doc.item, allocated
				),
				frappe.ValidationError,
			)


def _bay_holding_stock(item: str, damaged: bool) -> str | None:
	"""The bay with the most of `item` in it (ordinary bays, or damage/claim bays for damaged stock),
	or None when there is none -- the caller then falls back to where new stock would go."""
	from dms_erp.warehouse.utils import (
		DAMAGE_BAY_TYPES,
		EXCLUDED_FROM_DEALER_STOCK_BAY_TYPES,
		list_stock_lots,
	)

	best, best_boxes = None, 0.0
	for lot in list_stock_lots(item=item):
		bay_type = frappe.get_cached_value("Warehouse", lot["bayId"], "custom_bay_type")
		wanted = bay_type in DAMAGE_BAY_TYPES if damaged else bay_type not in EXCLUDED_FROM_DEALER_STOCK_BAY_TYPES
		if wanted and lot["boxes"] > best_boxes:
			best, best_boxes = lot["bayId"], lot["boxes"]
	return best


def _pickable_stock(doc) -> float:
	"""What this task may be picked from: ordinary bays, or the damage and claim bays for a line the dealer
	asked for as damaged stock (ISS-2026-00678). Display and blocked bays never count."""
	from dms_erp.warehouse.utils import (
		DAMAGE_BAY_TYPES,
		excluded_stock_for_item,
		sellable_stock_for_item,
	)

	if doc.damaged_stock:
		return sum(r["boxes"] for r in excluded_stock_for_item(doc.item) if r["bayType"] in DAMAGE_BAY_TYPES)
	return sellable_stock_for_item(doc.item)
