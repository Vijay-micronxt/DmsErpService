"""Pickup Run — groups supplier-confirmed-ready PO lines onto one truck, with
capacity checked against a Vehicle Type before booking. No GPS/address/route
calculation and no multi-supplier runs are modeled — a run is scoped to a
single supplier, and the truck itself stays a free-text plate number
(`vehicle_number`) same as Inward Truck already does; only the *type* of
vehicle (and its box capacity) is a real linked master.

Dispatching a run doesn't replace Inward Truck's own gate/unloading/put-away
flow — it creates one Inward Truck for the run (via the same `inward_api.add_truck`
every direct truck booking already goes through), tagged back to the run via
Inward Truck's new `pickup_run` field. Everything downstream of that point
(list_materials_ready_for_pickup's netting, the gate queue, put-away) is
unaffected and untouched.
"""

import frappe
from frappe import _
from frappe.utils import cint, date_diff, today

from dms_erp.catalog.utils import (
	item_pieces_per_box,
	item_sqft_per_box,
	item_sqm_per_box,
	item_weight_per_box_kg,
)
from dms_erp.pagination import clamp, date_range_filter
from dms_erp.purchase import pickup_combos
from dms_erp.purchase.po_api import (
	list_materials_ready_for_pickup,
	remaining_ready_qty_for_line,
)
from dms_erp.warehouse import inward_api

PICKUP_RUN_WRITE_ROLES = {"DMS Purchase", "DMS Warehouse", "DMS Management", "System Manager"}
PICKUP_RUN_TRANSITIONS = {
	"Draft": {"Dispatched", "Cancelled"},
	"Dispatched": {"Completed"},
}


def _assert_can_manage_pickup_runs():
	if not set(frappe.get_roles(frappe.session.user)) & PICKUP_RUN_WRITE_ROLES:
		frappe.throw(_("Only Purchase, Warehouse, or Management can manage pickup runs."), frappe.PermissionError)


def _serialize_vehicle_type(doc) -> dict:
	return {
		"id": doc.name,
		"name": doc.vehicle_type_name,
		"capacityBoxes": doc.capacity_boxes or None,
		"capacityTonnes": doc.get("capacity_tonnes") or None,
		"mode": doc.get("mode") or None,
	}


def _serialize_line(row) -> dict:
	weight_per_box_kg = item_weight_per_box_kg(row.item)
	pieces_per_box = item_pieces_per_box(row.item)
	sqft_per_box = item_sqft_per_box(row.item)
	sqm_per_box = item_sqm_per_box(row.item)
	return {
		"id": row.name,
		"purchaseOrder": row.purchase_order,
		"purchaseOrderItem": row.purchase_order_item,
		"item": row.item,
		"qty": row.qty,
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * row.qty if weight_per_box_kg is not None else None,
		"piecesPerBox": pieces_per_box,
		"totalPieces": (pieces_per_box or 0) * row.qty if pieces_per_box is not None else None,
		"sqftPerBox": sqft_per_box,
		"totalSqft": (sqft_per_box or 0) * row.qty if sqft_per_box is not None else None,
		"sqmPerBox": sqm_per_box,
		"totalSqm": round((sqm_per_box or 0) * row.qty, 4) if sqm_per_box is not None else None,
	}


def _serialize(doc) -> dict:
	return {
		"id": doc.name,
		"supplier": doc.supplier,
		"vehicleType": doc.vehicle_type,
		"transporterVehicle": doc.get("transporter_vehicle") or None,
		"vehicleNumber": doc.vehicle_number,
		"driver": doc.get("driver") or None,
		"scheduledDate": doc.scheduled_date,
		"createdAt": doc.creation,
		"status": doc.status,
		"totalBoxes": doc.total_boxes,
		"lines": [_serialize_line(row) for row in doc.lines],
	}


def _validate_lines(
	supplier: str,
	vehicle_type: str,
	lines: list[dict],
	exclude_pickup_run: str | None = None,
	transporter_vehicle: str | None = None,
) -> tuple[int, list[dict]]:
	"""Validates and enriches a proposed set of {purchase_order_item, qty} lines
	against both checks: the PO line's own remaining ready-for-pickup qty (per
	line, netting out other Draft runs' reservations for that same line), and
	the vehicle type's total box capacity (across all lines together). Returns
	(total_boxes, enriched lines with po/item filled in) for the caller to
	build/overwrite the doc's child table from. `exclude_pickup_run` should be
	the run's own name when re-validating an existing run's lines, so its own
	already-saved reservation isn't double-counted against itself."""
	if transporter_vehicle:
		vehicles = frappe.get_all(
			"Transporter Vehicle",
			filters={"name": transporter_vehicle},
			fields=["name", "vehicle_type", "vehicle_number", "capacity_tonnes"],
			limit_page_length=1,
		)
		if not vehicles:
			frappe.throw(_("The selected registered vehicle no longer exists."), frappe.ValidationError)
		vehicle = vehicles[0]
		vt = frappe._dict(
			{
				"name": vehicle.name,
				"vehicle_type_name": vehicle.vehicle_type,
				"capacity_boxes": 0,
				"capacity_tonnes": vehicle.capacity_tonnes,
			}
		)
	else:
		vt = frappe.get_doc("Vehicle Type", vehicle_type)

	for line in lines:
		if not line.get("purchase_order_item"):
			frappe.throw(
				_(
					"Each pickup run line needs a purchase_order_item (the specific Purchase Order line, "
					"not the Purchase Order's own name)."
				),
				frappe.ValidationError,
			)
		if not line.get("qty"):
			frappe.throw(_("Each pickup run line needs a qty."), frappe.ValidationError)

	# Two lines in the same request can name the same PO line item (e.g. a
	# duplicate submission) -- validating each in isolation would let both pass
	# against the same unreduced "remaining" figure and together over-book the
	# line. Requested qty is summed per PO line item first, and each unique line
	# is checked once against that combined total.
	requested_by_po_item: dict[str, int] = {}
	for line in lines:
		po_item_name = line["purchase_order_item"]
		requested_by_po_item[po_item_name] = requested_by_po_item.get(po_item_name, 0) + int(line["qty"])

	enriched = []
	total_boxes = 0
	checked_po_items: set[str] = set()
	for line in lines:
		po_item_name = line["purchase_order_item"]
		po_item = frappe.get_doc("Purchase Order Item", po_item_name)
		po = frappe.db.get_value("Purchase Order", po_item.parent, ["supplier", "custom_drop_ship_sales_order"], as_dict=True)
		if po.supplier != supplier:
			frappe.throw(
				_("Purchase Order Item {0} belongs to supplier {1}, not {2} — a Pickup Run can only cover one supplier.").format(
					po_item_name, po.supplier, supplier
				),
				frappe.ValidationError,
			)
		if po.custom_drop_ship_sales_order:
			# BRD C.3.3 -- a drop-ship PO ships straight from the supplier to the
			# end customer and never passes through this app's own pickup flow.
			frappe.throw(
				_("Purchase Order Item {0} is on a drop-ship Purchase Order ({1}) and cannot be booked onto a Pickup Run.").format(
					po_item_name, po_item.parent
				),
				frappe.ValidationError,
			)

		qty = int(line["qty"])
		if po_item_name not in checked_po_items:
			checked_po_items.add(po_item_name)
			remaining = remaining_ready_qty_for_line(po_item_name, exclude_pickup_run=exclude_pickup_run)
			requested = requested_by_po_item[po_item_name]
			if requested > remaining:
				frappe.throw(
					_("Only {0} boxes of {1} are still available for pickup on line {2} (already booked or reserved elsewhere).").format(
						remaining, po_item.item_code, po_item_name
					),
					frappe.ValidationError,
				)

		total_boxes += qty
		enriched.append({"purchase_order": po_item.parent, "purchase_order_item": po_item_name, "item": po_item.item_code, "qty": qty})

	if vt.capacity_boxes and total_boxes > vt.capacity_boxes:
		frappe.throw(
			_("{0} has only {1} boxes of capacity — this run totals {2} boxes.").format(vt.vehicle_type_name, round(vt.capacity_boxes), round(total_boxes)),
			frappe.ValidationError,
		)
	_check_weight_capacity(vt, enriched)

	return total_boxes, enriched


def _check_weight_capacity(vt, lines: list[dict]) -> None:
	"""BRD C.1.7 / C.5: vehicle capacity is in tonnes and drives the overload check. Only
	checked when every line's item has a weight per box -- with any weight unknown the
	run's real weight can't be told, and blocking on a guess would be worse than not
	checking."""
	capacity_tonnes = vt.get("capacity_tonnes")
	if not capacity_tonnes:
		return
	total_kg = 0.0
	for line in lines:
		weight = item_weight_per_box_kg(line["item"])
		if not weight:
			return
		total_kg += weight * line["qty"]
	if total_kg > capacity_tonnes * 1000:
		frappe.throw(
			_("{0} carries {1} t — this run weighs about {2} t.").format(
				vt.vehicle_type_name, f"{capacity_tonnes:g}", f"{total_kg / 1000:,.2f}"
			),
			frappe.ValidationError,
		)


@frappe.whitelist(methods=["GET"])
def list_vehicle_types(search: str | None = None, limit: int = 20, offset: int = 0):
	limit, offset = clamp(limit, offset)
	filters = {"name": ["like", f"%{search}%"]} if search else {}
	total = frappe.db.count("Vehicle Type", filters=filters)
	names = frappe.get_all(
		"Vehicle Type", filters=filters, pluck="name", order_by="vehicle_type_name", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize_vehicle_type(frappe.get_doc("Vehicle Type", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["POST"])
def create_vehicle_type(
	name: str, capacity_boxes: int | None = None, capacity_tonnes: float | None = None, mode: str | None = None
):
	_assert_can_manage_pickup_runs()
	if not capacity_boxes and not capacity_tonnes:
		frappe.throw(_("Give a capacity in boxes or in tonnes."), frappe.ValidationError)

	doc = frappe.get_doc(
		{
			"doctype": "Vehicle Type",
			"vehicle_type_name": name,
			"capacity_boxes": capacity_boxes or 0,
			"capacity_tonnes": capacity_tonnes or 0,
			"mode": mode or "",
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize_vehicle_type(doc)


def run_filters(supplier=None, status=None, search=None, from_date=None, to_date=None) -> dict:
	filters = {}
	if supplier:
		filters["supplier"] = supplier
	if status:
		filters["status"] = status
	date_range_filter(filters, "scheduled_date", from_date, to_date)
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		matches: set[str] = set()
		for field in ("name", "supplier", "vehicle_type", "vehicle_number", "driver"):
			matches.update(frappe.get_all("Pickup Run", filters={**filters, field: pattern}, pluck="name"))
		filters["name"] = ["in", list(matches) or [""]]
	return filters


@frappe.whitelist(methods=["GET"])
def list_pickup_runs(
	supplier: str | None = None,
	status: str | None = None,
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	from_date: str | None = None,
	to_date: str | None = None,
):
	"""One page of pickup runs: status, scheduled-date range and search (run number, supplier, vehicle
	type, vehicle number or driver) all applied here."""
	limit, offset = clamp(limit, offset)
	filters = run_filters(supplier, status, search, from_date, to_date)
	total = frappe.db.count("Pickup Run", filters=filters)
	names = frappe.get_all(
		"Pickup Run", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize(frappe.get_doc("Pickup Run", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_pickup_run(pickup_run: str):
	return _serialize(frappe.get_doc("Pickup Run", pickup_run))


@frappe.whitelist(methods=["POST"])
def create_pickup_run(
	supplier: str,
	vehicle_type: str,
	lines: list[dict] | str,
	vehicle_number: str | None = None,
	scheduled_date=None,
	transporter_vehicle: str | None = None,
	driver: str | None = None,
):
	_assert_can_manage_pickup_runs()
	lines = frappe.parse_json(lines)  # ERP Desk sends lists as JSON text

	if not lines:
		frappe.throw(_("A Pickup Run needs at least one line."), frappe.ValidationError)

	if transporter_vehicle:
		vehicle = frappe.db.get_value(
			"Transporter Vehicle", transporter_vehicle, ["vehicle_type", "vehicle_number"], as_dict=True
		)
		if not vehicle:
			frappe.throw(_("The selected registered vehicle no longer exists."), frappe.ValidationError)
		vehicle_type = vehicle.vehicle_type
		vehicle_number = vehicle.vehicle_number
	total_boxes, enriched = _validate_lines(supplier, vehicle_type, lines, transporter_vehicle=transporter_vehicle)

	doc = frappe.get_doc(
		{
			"doctype": "Pickup Run",
			"supplier": supplier,
			"vehicle_type": vehicle_type,
			"transporter_vehicle": transporter_vehicle,
			"vehicle_number": vehicle_number,
			"driver": (driver or "").strip() or None,
			"scheduled_date": scheduled_date,
			"status": "Draft",
			"total_boxes": total_boxes,
			"lines": enriched,
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def add_pickup_run_line(pickup_run: str, purchase_order_item: str, qty: int):
	_assert_can_manage_pickup_runs()

	doc = frappe.get_doc("Pickup Run", pickup_run)
	if doc.status != "Draft":
		frappe.throw(_("Can only add lines to a Draft Pickup Run."), frappe.ValidationError)

	proposed = [{"purchase_order_item": row.purchase_order_item, "qty": row.qty} for row in doc.lines]
	proposed.append({"purchase_order_item": purchase_order_item, "qty": qty})

	total_boxes, enriched = _validate_lines(
		doc.supplier,
		doc.vehicle_type,
		proposed,
		exclude_pickup_run=doc.name,
		transporter_vehicle=doc.get("transporter_vehicle"),
	)

	doc.set("lines", enriched)
	doc.total_boxes = total_boxes
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def advance_pickup_run_status(pickup_run: str, next_status: str):
	_assert_can_manage_pickup_runs()

	doc = frappe.get_doc("Pickup Run", pickup_run)
	doc.status = next_status
	doc.save(ignore_permissions=True)  # check_run and book_trucks do the rest
	return _serialize(doc)


def _booking(doc) -> tuple:
	"""What a run books: changing any of it needs the ready quantity and capacity checked again."""
	return (
		doc.supplier,
		doc.vehicle_type,
		doc.get("transporter_vehicle") or None,
		sorted((row.purchase_order_item, cint(row.qty)) for row in doc.lines),
	)


def check_run(doc):
	"""The rules every save of a Pickup Run must pass. Called by the doctype, so a form saved in ERP
	Desk is held to them exactly like one saved from the staff app."""
	before = doc.get_doc_before_save()
	if not before:
		if (doc.status or "Draft") != "Draft":
			frappe.throw(_("A new Pickup Run starts as Draft."), frappe.ValidationError)
	else:
		if doc.status != before.status and doc.status not in PICKUP_RUN_TRANSITIONS.get(before.status, set()):
			frappe.throw(_("Cannot move a {0} Pickup Run to {1}.").format(before.status, doc.status), frappe.ValidationError)
		if before.status != "Draft" and _booking(doc) != _booking(before):
			frappe.throw(_("Only a Draft Pickup Run can be changed."), frappe.ValidationError)

	dispatching = bool(before) and before.status == "Draft" and doc.status == "Dispatched"
	if dispatching and not doc.lines:
		frappe.throw(_("A Pickup Run needs at least one line."), frappe.ValidationError)
	# Checked again at dispatch: something else may have taken the same ready stock since the draft.
	if doc.lines and (dispatching or not before or _booking(doc) != _booking(before)):
		total_boxes, enriched = _validate_lines(
			doc.supplier,
			doc.vehicle_type,
			[{"purchase_order_item": row.purchase_order_item, "qty": row.qty} for row in doc.lines],
			exclude_pickup_run=None if doc.is_new() else doc.name,
			transporter_vehicle=doc.get("transporter_vehicle"),
		)
		for row, values in zip(doc.lines, enriched):
			row.update(values)
		doc.total_boxes = total_boxes


def book_trucks(doc):
	"""Dispatching a run puts its load in the gate queue as one Inward Truck."""
	before = doc.get_doc_before_save()
	if not (before and before.status == "Draft" and doc.status == "Dispatched"):
		return
	inward_api.add_truck(
		supplier=doc.supplier,
		vehicle_number=doc.vehicle_number,
		pickup_run=doc.name,
		items=[
			{"item": row.item, "boxes": row.qty, "purchase_order": row.purchase_order, "purchase_order_item": row.purchase_order_item}
			for row in doc.lines
		],
	)


DEFAULT_URGENT_TRANSPORT_DAYS = 12


def transport_mode_for(days_left: int | None, urgent_days: int) -> str | None:
	"""Truck when the material is needed in fewer than `urgent_days` days (overdue included), a container
	otherwise. None when no date says when it is needed. Pure."""
	if days_left is None:
		return None
	return "Truck" if days_left < urgent_days else "Container"


def _orders_of(groups: list[dict]) -> list[dict]:
	"""The per-supplier groups regrouped by Purchase Order, the unit a full load is made of. An order
	with lines in both the truck and the container group counts as urgent."""
	orders: dict[str, dict] = {}
	for group in groups:
		for line in group["lines"]:
			order = orders.setdefault(
				line["po"],
				{
					"po": line["po"],
					"supplier": group["supplier"],
					"supplierName": group["supplierName"],
					"latitude": group["latitude"],
					"longitude": group["longitude"],
					"mode": None,
					"daysLeft": None,
					"neededBy": None,
					"weightKg": 0.0,
					"lines": [],
				},
			)
			order["lines"].append(line)
			if group["mode"] == "Truck" or order["mode"] is None:
				order["mode"] = group["mode"]
			if line["daysLeft"] is not None and (order["daysLeft"] is None or line["daysLeft"] < order["daysLeft"]):
				order["daysLeft"], order["neededBy"] = line["daysLeft"], line["neededBy"]
			weight = line["weightPerBoxKg"]
			order["weightKg"] = None if order["weightKg"] is None or not weight else order["weightKg"] + weight * line["readyQty"]
	return sorted(orders.values(), key=lambda o: (o["daysLeft"] is None, o["daysLeft"] or 0, o["po"]))


def _load_of(orders: list[dict], urgent_days: int) -> dict:
	"""Some orders shaped like a trip: one stop per supplier, most urgent first."""
	stops: dict[str, dict] = {}
	for order in orders:
		stop = stops.setdefault(
			order["supplier"],
			{
				**{key: order[key] for key in ("supplier", "supplierName", "latitude", "longitude")},
				"daysLeft": None,
				"neededBy": None,
				"boxes": 0,
				"weightKg": 0.0,
				"lines": [],
				"vehicle": None,
			},
		)
		stop["lines"] += order["lines"]
		stop["boxes"] += sum(line["readyQty"] for line in order["lines"])
		stop["weightKg"] += order["weightKg"]
		if order["daysLeft"] is not None and (stop["daysLeft"] is None or order["daysLeft"] < stop["daysLeft"]):
			stop["daysLeft"], stop["neededBy"] = order["daysLeft"], order["neededBy"]
	members = sorted(stops.values(), key=lambda s: (s["daysLeft"] is None, s["daysLeft"] or 0))
	for stop in members:
		stop["mode"] = transport_mode_for(stop["daysLeft"], urgent_days)
	first = members[0]
	return {
		"mode": first["mode"],
		"daysLeft": first["daysLeft"],
		"neededBy": first["neededBy"],
		"boxes": sum(s["boxes"] for s in members),
		"weightKg": sum(s["weightKg"] for s in members),
		"spreadKm": round(max(pickup_combos.distance_km(first, s) for s in members)) if len(members) > 1 else 0,
		"stops": members,
	}


def _full_loads(groups: list[dict], combined: list[dict], options: list[dict], radius_km: float, min_fill: float, urgent_days: int) -> list[dict]:
	"""pickup_combos.fill_registered over the ready orders, leaving out any load that a supplier or
	several-supplier suggestion already offers with the same lines on the same vehicle."""

	def offer(vehicle, lines):
		return (vehicle["transporterVehicle"], frozenset(line["line"] for line in lines)) if vehicle else None

	shown = {offer(g["vehicle"], g["lines"]) for g in groups}
	shown |= {offer(t["vehicle"], [line for s in t["stops"] for line in s["lines"]]) for t in combined}
	loads = []
	for load in pickup_combos.fill_registered(_orders_of(groups), options, radius_km, min_fill):
		lines = [line for order in load["orders"] for line in order["lines"]]
		if offer(load["vehicle"], lines) in shown:
			continue
		loads.append({**_load_of(load["orders"], urgent_days), "vehicle": load["vehicle"], "orders": len(load["orders"])})
	return loads


@frappe.whitelist(methods=["GET"])
def suggest_pickups() -> dict:
	"""Material the suppliers have marked ready and nobody has booked yet, grouped into the pickups it
	suggests: one per supplier and kind of transport, the most urgent first; trips across suppliers
	near each other; and sets of orders that fill a transporter's own vehicle by weight. A suggestion
	only -- nothing is created until someone picks a vehicle and saves the run. "Needed by" is the
	Purchase Order line's Required By date."""
	_assert_can_manage_pickup_runs()
	urgent_days = cint(frappe.db.get_single_value("DMS Purchase Settings", "urgent_transport_days")) or DEFAULT_URGENT_TRANSPORT_DAYS
	ready = list_materials_ready_for_pickup()
	dates = {}
	if ready:
		dates = {
			row.name: row.schedule_date
			for row in frappe.get_all("Purchase Order Item", filters={"name": ["in", [r["line"] for r in ready]]}, fields=["name", "schedule_date"])
		}
	groups: dict[tuple, dict] = {}
	for row in ready:
		needed = dates.get(row["line"])
		days_left = date_diff(needed, today()) if needed else None
		mode = transport_mode_for(days_left, urgent_days)
		group = groups.setdefault(
			(row["supplier"], mode),
			{
				"supplier": row["supplier"],
				"supplierName": frappe.get_cached_value("Supplier", row["supplier"], "supplier_name") or row["supplier"],
				"mode": mode,
				"daysLeft": None,
				"neededBy": None,
				"boxes": 0,
				"weightKg": 0.0,
				"lines": [],
			},
		)
		weight = item_weight_per_box_kg(row["itemCode"])
		# One line of unknown weight leaves the whole load unknown, as _check_weight_capacity treats it.
		group["weightKg"] = None if group["weightKg"] is None or not weight else group["weightKg"] + weight * row["readyQty"]
		group["boxes"] += row["readyQty"]
		if days_left is not None and (group["daysLeft"] is None or days_left < group["daysLeft"]):
			group["daysLeft"], group["neededBy"] = days_left, str(needed)
		group["lines"].append(
			{
				"line": row["line"],
				"po": row["po"],
				"itemCode": row["itemCode"],
				"itemName": frappe.get_cached_value("Item", row["itemCode"], "item_name") or row["itemCode"],
				"weightPerBoxKg": weight or None,
				"readyQty": row["readyQty"],
				"neededBy": str(needed) if needed else None,
				"daysLeft": days_left,
			}
		)
	ordered = sorted(groups.values(), key=lambda g: (g["daysLeft"] is None, g["daysLeft"] or 0, g["supplierName"]))
	options = pickup_combos.vehicle_options()
	for group in ordered:
		location = frappe.db.get_value("Supplier", group["supplier"], ["custom_latitude", "custom_longitude"]) or (None, None)
		group["latitude"], group["longitude"] = (location[0], location[1]) if location[0] and location[1] else (None, None)
		group["vehicle"] = pickup_combos.best_vehicle(options, group["mode"], group["weightKg"], group["boxes"])
	radius_km = cint(frappe.db.get_single_value("DMS Purchase Settings", "combine_suppliers_within_km")) or pickup_combos.DEFAULT_COMBINE_KM
	combined = pickup_combos.combine(ordered, options, radius_km, urgent_days)
	min_fill = cint(frappe.db.get_single_value("DMS Purchase Settings", "full_load_min_fill_pct")) or pickup_combos.DEFAULT_FULL_LOAD_PCT
	return {
		"urgentDays": urgent_days,
		"suggestions": ordered,
		"combineWithinKm": radius_km,
		"combined": combined,
		"fullLoadMinFillPct": min_fill,
		"fullLoads": _full_loads(ordered, combined, options, radius_km, min_fill, urgent_days),
		"withoutLocation": sorted({g["supplierName"] for g in ordered if g["latitude"] is None}),
	}
