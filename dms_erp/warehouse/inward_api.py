"""Inward truck / gate queue (BRD §14). No ERPNext doctype models "a truck en route
with an LR number working through Scheduled → At Gate → Unloading → Put-away" — the
actual stock effect happens later, when Bay Allocation confirms and posts a Purchase
Receipt (see allocation_api.create_allocation).

One entry is one vehicle's load from one supplier, however many items and Purchase Orders it
carries: the gate sees a truck once, so it is marked, unloaded and received once. A second
supplier on the same truck gets its own entry, because each supplier needs its own receipt.
"""

import frappe
from frappe import _
from frappe.utils import get_datetime

from dms_erp.catalog.utils import (
	item_pieces_per_box,
	item_sqft_per_box,
	item_sqm_per_box,
	item_weight_per_box_kg,
)
from dms_erp.pagination import clamp, date_range_filter
from dms_erp.warehouse.utils import ensure_batch

INWARD_WRITE_ROLES = {"DMS Warehouse", "DMS Purchase", "DMS Management", "System Manager"}
TRUCK_FLOW = ["Scheduled", "At Gate", "Unloading", "Put-away"]


def _assert_can_manage_inward():
	if not set(frappe.get_roles(frappe.session.user)) & INWARD_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Purchase can manage inward trucks."), frappe.PermissionError)


def _arrival_time(value):
	if not value:
		return None
	try:
		return get_datetime(value)
	except Exception:
		frappe.throw(
			_('eta must be a valid date/time (e.g. "2026-09-05 10:00:00"), not "{0}".').format(value),
			frappe.ValidationError,
		)


def _weight_per_box_kg(item: str, batch_no: str | None) -> float | None:
	# A confirmed batch's own weight (which can differ from the Item's standard
	# weight, BRD C.1.3/C.6.1) is preferred once allocation has assigned one;
	# before that, the Item's standard weight is the best available estimate.
	if batch_no:
		batch_weight = frappe.db.get_value("Batch", batch_no, "custom_batch_weight_kg")
		if batch_weight is not None:
			return batch_weight
	return item_weight_per_box_kg(item)


def _total(rows: list[dict], key: str) -> float | None:
	"""None as soon as one item's figure is unknown: a partial total would read as the whole load."""
	values = [row[key] for row in rows]
	return None if not values or None in values else round(sum(values), 4)


def _serialize_item(row) -> dict:
	weight_per_box_kg = _weight_per_box_kg(row.item, row.batch_no)
	pieces_per_box = item_pieces_per_box(row.item)
	sqft_per_box = item_sqft_per_box(row.item)
	sqm_per_box = item_sqm_per_box(row.item)
	return {
		"id": row.name,
		"item": row.item,
		"boxes": row.boxes,
		"batchNumber": row.batch_no,
		"poId": row.purchase_order,
		"poLineId": row.purchase_order_item,
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * row.boxes if weight_per_box_kg is not None else None,
		"piecesPerBox": pieces_per_box,
		"totalPieces": (pieces_per_box or 0) * row.boxes if pieces_per_box is not None else None,
		"sqftPerBox": sqft_per_box,
		"totalSqft": (sqft_per_box or 0) * row.boxes if sqft_per_box is not None else None,
		"sqmPerBox": sqm_per_box,
		"totalSqm": round((sqm_per_box or 0) * row.boxes, 4) if sqm_per_box is not None else None,
	}


# Filled at the top level only when the truck carries a single item; null otherwise.
_SINGLE_ITEM_KEYS = ("item", "batchNumber", "poId", "poLineId", "weightPerBoxKg", "piecesPerBox", "sqftPerBox", "sqmPerBox")


def _serialize(doc) -> dict:
	items = [_serialize_item(row) for row in doc.items]
	only = items[0] if len(items) == 1 else {}
	return {
		"id": doc.name,
		"lr": doc.lr_number,
		"createdAt": doc.creation,
		"supplier": doc.supplier,
		"vehicleType": doc.vehicle_type,
		"vehicle": doc.vehicle_number,
		"eta": doc.eta,
		"status": doc.status,
		"items": items,
		**{key: only.get(key) for key in _SINGLE_ITEM_KEYS},
		"boxes": doc.boxes,
		"totalWeightKg": _total(items, "totalWeightKg"),
		"totalPieces": _total(items, "totalPieces"),
		"totalSqft": _total(items, "totalSqft"),
		"totalSqm": _total(items, "totalSqm"),
		"poReference": doc.po_reference,
		"allocationSlip": doc.allocation_slip,
		"pickupRun": doc.pickup_run,
		"routePlan": doc.route_plan,
	}


def list_all_trucks() -> list[dict]:
	"""Unpaginated — for internal callers (dashboard) that need the full result set,
	not a page of it. list_trucks (the whitelisted endpoint) is the paginated one."""
	names = frappe.get_all("Inward Truck", pluck="name", order_by="creation desc")
	return [_serialize(frappe.get_doc("Inward Truck", name)) for name in names]


@frappe.whitelist(methods=["GET"])
def list_trucks(
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	item: str | None = None,
):
	"""One page of inward trucks: status, expected-arrival date range and search (LR number or
	vehicle number) all applied here."""
	limit, offset = clamp(limit, offset)
	# Inward Truck's own name is a random hash (autoname: hash), not something a user
	# would ever type. ISS-2026-00630 / BRD §C.12: LR Number is the primary search key
	# for an inward shipment, vehicle number the secondary -- one search box matching
	# either. Resolved to an explicit id list (same pattern as catalog.api's dealer/
	# supplier restrictions) rather than frappe.db.count's or_filters, which it doesn't
	# accept, only filters does.
	if search:
		pattern = ["like", f"%{search}%"]
		matches = set(frappe.get_all("Inward Truck", filters={"lr_number": pattern}, pluck="name")) | set(
			frappe.get_all("Inward Truck", filters={"vehicle_number": pattern}, pluck="name")
		)
		filters = {"name": ["in", list(matches) or [""]]}
	else:
		filters = {}
	if status:
		filters["status"] = status
	if item:
		with_item = set(frappe.get_all("Inward Truck Item", filters={"parenttype": "Inward Truck", "item": item}, pluck="parent"))
		if "name" in filters:
			with_item &= set(filters["name"][1])
		filters["name"] = ["in", list(with_item) or [""]]
	date_range_filter(filters, "eta", from_date, to_date)
	total = frappe.db.count("Inward Truck", filters=filters)
	names = frappe.get_all(
		"Inward Truck", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize(frappe.get_doc("Inward Truck", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_truck(truck: str):
	"""One truck, for its own screen: the list is paged, so an older truck may not be in it."""
	return _serialize(frappe.get_doc("Inward Truck", truck))


@frappe.whitelist(methods=["POST"])
def add_truck(
	supplier: str,
	item: str | None = None,
	boxes: int | None = None,
	lr_number: str | None = None,
	vehicle_type: str | None = None,
	vehicle_number: str | None = None,
	eta=None,
	purchase_order: str | None = None,
	purchase_order_item: str | None = None,
	po_reference: str | None = None,
	pickup_run: str | None = None,
	route_plan: str | None = None,
	batch_no: str | None = None,
	items: list | str | None = None,
):
	"""`items` is the load: {item, boxes, batch_no?, purchase_order?, purchase_order_item?} each.
	A one-item load may still be given as item/boxes/purchase_order/... directly.

	7.11 -- "batch no ... should be added while purchase of that item," not
	invented for the first time at Bay Allocation (a separate, later, purely
	internal warehouse-placement step). `batch_no` here is the earliest point
	it can be captured: as soon as a truck is logged, if the supplier's
	batch/lot is already known (e.g. printed on the delivery challan). Optional
	-- still frequently not known this early -- see update_truck_batch for
	recording it once it becomes known, and allocation_api.create_allocation,
	which now prefers whatever was captured here over asking again."""
	_assert_can_manage_inward()

	eta = _arrival_time(eta)

	rows = frappe.parse_json(items) or [
		{"item": item, "boxes": boxes, "batch_no": batch_no, "purchase_order": purchase_order, "purchase_order_item": purchase_order_item}
	]
	if any(not row.get("item") or not row.get("boxes") for row in rows):
		frappe.throw(_("Each item on the truck needs an item and its boxes."), frappe.ValidationError)

	# batch_no is a Link to the real ERPNext Batch doctype -- same as
	# allocation_api.create_allocation always had to, this must exist before
	# it can be set on any document, including here now that it's the
	# preferred earlier capture point.
	for row in rows:
		if row.get("batch_no"):
			ensure_batch(row["item"], row["batch_no"])

	truck = frappe.get_doc(
		{
			"doctype": "Inward Truck",
			"lr_number": lr_number or f"LR-PENDING-{frappe.generate_hash(length=6).upper()}",
			"supplier": supplier,
			"vehicle_type": vehicle_type,
			"vehicle_number": vehicle_number,
			"eta": eta,
			"status": "Scheduled",
			"po_reference": po_reference,
			"pickup_run": pickup_run,
			"route_plan": route_plan,
			"items": [
				{key: row.get(key) for key in ("item", "boxes", "batch_no", "purchase_order", "purchase_order_item")} for row in rows
			],
		}
	)
	truck.insert(ignore_permissions=True)
	return _serialize(truck)


@frappe.whitelist(methods=["POST", "PUT"])
def update_truck_details(truck: str, lr_number: str | None = None, vehicle_number: str | None = None, eta: str | None = None):
	"""The LR, vehicle and arrival time are often only known after the truck is logged -- one raised
	from a dispatch starts as LR-PENDING-xxxx. Open at every status, since the LR is paperwork that
	can turn up after unloading and changes no stock.

	An argument left out keeps its value. A blank vehicle or arrival time clears it; a truck keeps an
	LR, so a blank one is refused."""
	_assert_can_manage_inward()

	doc = frappe.get_doc("Inward Truck", truck)
	if lr_number is not None:
		if not lr_number.strip():
			frappe.throw(_("Enter the LR number."), frappe.ValidationError)
		doc.lr_number = lr_number.strip()
	if vehicle_number is not None:
		doc.vehicle_number = vehicle_number.strip() or None
	if eta is not None:
		doc.eta = _arrival_time(eta)
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def advance_truck(truck: str, next_status: str):
	_assert_can_manage_inward()

	if next_status not in TRUCK_FLOW:
		frappe.throw(_("Invalid status: {0}").format(next_status), frappe.ValidationError)

	doc = frappe.get_doc("Inward Truck", truck)
	doc.status = next_status
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_truck_batch(truck: str, batch_no: str, row: str | None = None):
	"""Records the batch/lot once it becomes known, any time between the truck
	being logged and Bay Allocation actually confirming (allocation_api.
	create_allocation) -- e.g. scheduled ahead of arrival, then read off the
	delivery challan at the gate. Once an allocation has already been
	confirmed against this truck, its own batch_no (set at that moment) is
	the real record; correcting it there is out of this function's scope.

	`row` is the item's id on the truck, needed when it carries more than one."""
	_assert_can_manage_inward()

	doc = frappe.get_doc("Inward Truck", truck)
	if doc.allocation_slip:
		frappe.throw(
			_("{0} is already allocated (as {1}) -- its batch is fixed by that Bay Allocation now.").format(
				truck, doc.allocation_slip
			),
			frappe.ValidationError,
		)
	if row:
		target = next((r for r in doc.items if r.name == row), None)
	else:
		target = doc.items[0] if len(doc.items) == 1 else None
	if not target:
		frappe.throw(_("Say which item on the truck this batch is for."), frappe.ValidationError)
	ensure_batch(target.item, batch_no)
	target.batch_no = batch_no
	doc.save(ignore_permissions=True)
	return _serialize(doc)
