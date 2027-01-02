"""Route Plan (BRD C.5) — multi-stop, multi-supplier pickup route planning
across the Morbi->Bengaluru corridor, distinct from the existing single-
supplier `Pickup Run` (pickup_run_api.py), which stays exactly as-is for the
simple "book one truck to one supplier" case. A Route Plan instead groups
several suppliers' ready PO lines into one truck/container run, with each
stop's sequence and leg distance/time computed by `routing_client`
(openrouteservice, or Google Routes) rather than typed in by hand.

Follows the unguarded-core/whitelisted-wrapper split used throughout
`sales/*_api.py` (CLAUDE.md: new mutating endpoints likely to need
approval-gating later should follow it even if not gated yet) -- note this
is NOT matching existing Purchase-module style: neither Pickup Run nor
Reorder Plan use the split today. BRD C.11 trigger #5 (amend/cancel a
submitted document) is a plausible future fit for gating a
Dispatched->Cancelled transition, not built here.

`transporter_vehicle` is a Transporter Vehicle *row name* (Data field, not a
Link -- child-table rows aren't real Link targets in this app, same
convention as Pickup Run Item.purchase_order_item), resolved the same way
transporter_api.py already resolves one. This deliberately links to the real
C.1.7 tonnage/mode fleet master, not Pickup Run's disconnected box-capacity
`Vehicle Type`.

Each Route Plan Stop snapshots its Supplier's GPS at the time it's added
(never a live read) so a later correction to a Supplier's pin never silently
rewrites a dispatched plan's own historical route. Initial sequencing comes
from `optimize_route` (the routing provider picks the order); `resequence_route_stops`
lets staff manually override that order afterward, recomputing legs for the
now-fixed order rather than leaving totals stale.

Dispatching a plan doesn't replace Inward Truck's own gate/unloading/
put-away flow -- same as Pickup Run, it creates one Inward Truck per supplier
(via `inward_api.add_truck`), tagged via Inward Truck's new `route_plan`
field. Overload (total weight over the chosen vehicle's capacity_tonnes) is
a soft warning returned alongside the dispatch response, not a hard block --
BRD says "overload warnings", not "overload prevention".
"""

import hashlib
import json

import frappe
from frappe import _
from frappe.utils import cint, flt

from dms_erp.catalog.utils import item_weight_per_box_kg
from dms_erp.pagination import clamp, date_range_filter
from dms_erp.purchase import pickup_combos, routing_client
from dms_erp.purchase.po_api import list_materials_ready_for_pickup, remaining_ready_qty_for_line
from dms_erp.warehouse import inward_api

ROUTE_PLAN_WRITE_ROLES = {"DMS Purchase", "DMS Warehouse", "DMS Management", "System Manager"}
MAX_PREVIEW_STOPS = 25
PREVIEW_CACHE_SECONDS = 24 * 60 * 60
ROUTE_PLAN_TRANSITIONS = {
	"Draft": {"Dispatched", "Cancelled"},
	"Dispatched": {"Completed"},
}


def _assert_can_manage_route_plans():
	if not set(frappe.get_roles(frappe.session.user)) & ROUTE_PLAN_WRITE_ROLES:
		frappe.throw(_("Only Purchase, Warehouse, or Management can manage route plans."), frappe.PermissionError)


def _resolve_vehicle_row(transporter: str, transporter_vehicle: str):
	t = frappe.get_doc("Transporter", transporter)
	row = next((r for r in t.vehicles if r.name == transporter_vehicle), None)
	if not row:
		frappe.throw(_("Vehicle {0} not found on transporter {1}.").format(transporter_vehicle, transporter), frappe.ValidationError)
	return row


def _route_origin() -> tuple[float, float]:
	settings = frappe.get_single("DMS Purchase Settings")
	# An unset Float reads as 0, so "no location" is 0, 0 as much as it is empty.
	if not settings.route_origin_latitude and not settings.route_origin_longitude:
		frappe.throw(
			_("The route origin (warehouse GPS) isn't configured yet — set it on DMS Purchase Settings."),
			frappe.ValidationError,
		)
	return (settings.route_origin_latitude, settings.route_origin_longitude)


def _origin_info() -> dict | None:
	"""The fixed start point as the screens show it, or None while no location is set. Read live from
	settings rather than copied onto each plan: there is one depot, and correcting its pin should
	correct every plan's map."""
	settings = frappe.get_cached_doc("DMS Purchase Settings")
	latitude, longitude = settings.route_origin_latitude, settings.route_origin_longitude
	if not latitude and not longitude:
		return None
	return {"address": settings.get("route_origin_address") or "", "latitude": latitude, "longitude": longitude}


@frappe.whitelist(methods=["GET"])
def get_route_origin() -> dict | None:
	_assert_can_manage_route_plans()
	return _origin_info()


def _snapshot_stop(supplier: str, sequence_no: int) -> dict:
	lat, lng = frappe.db.get_value("Supplier", supplier, ["custom_latitude", "custom_longitude"]) or (None, None)
	# An unset Float reads as 0: routing to 0, 0 would measure a drive to the Atlantic.
	if not lat or not lng:
		frappe.throw(_("Supplier {0} has no GPS coordinates set — required for route planning.").format(supplier), frappe.ValidationError)
	return {
		"sequence_no": sequence_no,
		"supplier": supplier,
		"latitude": lat,
		"longitude": lng,
		"leg_distance_km": None,
		"leg_duration_minutes": None,
	}


def _build_stops(stops: list[dict]) -> list[dict]:
	if not stops:
		frappe.throw(_("A Route Plan needs at least one stop."), frappe.ValidationError)
	suppliers = [s["supplier"] for s in stops]
	if len(suppliers) != len(set(suppliers)):
		frappe.throw(_("Each supplier can only appear once in a Route Plan's stops."), frappe.ValidationError)
	return [_snapshot_stop(supplier, idx + 1) for idx, supplier in enumerate(suppliers)]


def _validate_lines(stop_suppliers: set[str], lines: list[dict], exclude_route_plan: str | None = None) -> tuple[float, list[dict]]:
	"""Mirrors pickup_run_api._validate_lines's per-PO-line ready-qty check,
	generalized from "must match the run's one supplier" to "must match one of
	this plan's stops" — a Route Plan has no single-supplier constraint. Returns
	(total_weight_kg, enriched lines) rather than a box count, since capacity
	here is tonnage-based (the chosen Transporter Vehicle's capacity_tonnes),
	not box count."""
	for line in lines:
		if not line.get("purchase_order_item"):
			frappe.throw(
				_("Each route plan line needs a purchase_order_item (the specific Purchase Order line, not the Purchase Order's own name)."),
				frappe.ValidationError,
			)
		if not line.get("qty"):
			frappe.throw(_("Each route plan line needs a qty."), frappe.ValidationError)

	# Same double-booking-within-one-request defense as pickup_run_api: sum
	# requested qty per PO line item first, check each unique line once against
	# that combined total.
	requested_by_po_item: dict[str, int] = {}
	for line in lines:
		po_item_name = line["purchase_order_item"]
		requested_by_po_item[po_item_name] = requested_by_po_item.get(po_item_name, 0) + int(line["qty"])

	enriched = []
	total_weight_kg = 0.0
	checked_po_items: set[str] = set()
	for line in lines:
		po_item_name = line["purchase_order_item"]
		po_item = frappe.get_doc("Purchase Order Item", po_item_name)
		po = frappe.db.get_value("Purchase Order", po_item.parent, ["supplier", "custom_drop_ship_sales_order"], as_dict=True)
		po_supplier = po.supplier
		if po_supplier not in stop_suppliers:
			frappe.throw(
				_("Purchase Order Item {0} belongs to supplier {1}, which has no stop on this route.").format(po_item_name, po_supplier),
				frappe.ValidationError,
			)
		if po.custom_drop_ship_sales_order:
			# BRD C.3.3 -- a drop-ship PO ships straight from the supplier to the
			# end customer and never passes through this app's own route plan.
			frappe.throw(
				_("Purchase Order Item {0} is on a drop-ship Purchase Order ({1}) and cannot be booked onto a Route Plan.").format(
					po_item_name, po_item.parent
				),
				frappe.ValidationError,
			)

		qty = int(line["qty"])
		if po_item_name not in checked_po_items:
			checked_po_items.add(po_item_name)
			remaining = remaining_ready_qty_for_line(po_item_name, exclude_route_plan=exclude_route_plan)
			requested = requested_by_po_item[po_item_name]
			if requested > remaining:
				frappe.throw(
					_("Only {0} boxes of {1} are still available for pickup on line {2} (already booked or reserved elsewhere).").format(
						remaining, po_item.item_code, po_item_name
					),
					frappe.ValidationError,
				)

		weight_per_box = item_weight_per_box_kg(po_item.item_code) or 0
		total_weight_kg += weight_per_box * qty
		enriched.append(
			{
				"supplier": po_supplier,
				"purchase_order": po_item.parent,
				"purchase_order_item": po_item_name,
				"item": po_item.item_code,
				"qty": qty,
			}
		)

	return total_weight_kg, enriched


def _vehicle_of(doc) -> dict:
	"""The truck a plan runs on, whichever way it was chosen: a registered transporter vehicle, or a
	vehicle type with the number typed in."""
	if doc.transporter_vehicle:
		row = _resolve_vehicle_row(doc.transporter, doc.transporter_vehicle)
		return {"number": row.vehicle_number, "capacity_tonnes": row.capacity_tonnes or 0, "capacity_boxes": 0}
	capacity = (
		frappe.db.get_value("Vehicle Type", doc.get("vehicle_type"), ["capacity_tonnes", "capacity_boxes"], as_dict=True)
		if doc.get("vehicle_type")
		else None
	) or {}
	return {"number": doc.get("vehicle_number"), "capacity_tonnes": capacity.get("capacity_tonnes") or 0, "capacity_boxes": capacity.get("capacity_boxes") or 0}


def _serialize_line(row) -> dict:
	weight_per_box_kg = item_weight_per_box_kg(row.item)
	return {
		"supplier": row.supplier,
		"purchaseOrder": row.purchase_order,
		"purchaseOrderItem": row.purchase_order_item,
		"item": row.item,
		"qty": row.qty,
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * row.qty if weight_per_box_kg is not None else None,
	}


def _serialize_stop(row) -> dict:
	return {
		"id": row.name,
		"sequenceNo": row.sequence_no,
		"supplier": row.supplier,
		"latitude": row.latitude,
		"longitude": row.longitude,
		"legDistanceKm": row.leg_distance_km,
		"legDurationMinutes": row.leg_duration_minutes,
	}


def _serialize(doc) -> dict:
	"""An overweight draft carries its warning every time it is read, so the planner can still change
	the load or the vehicle. Warning only at dispatch came too late for that."""
	result = {
		"id": doc.name,
		"transporter": doc.transporter or None,
		"transporterVehicle": doc.transporter_vehicle or None,
		"vehicleType": doc.get("vehicle_type") or None,
		"vehicleNumber": doc.get("vehicle_number") or None,
		"driver": doc.get("driver") or None,
		"vehicleKind": doc.vehicle_kind,
		"scheduledDate": doc.scheduled_date,
		"createdAt": doc.creation,
		"status": doc.status,
		"totalDistanceKm": doc.total_distance_km,
		"totalDurationMinutes": doc.total_duration_minutes,
		# Null on a plan measured before the return drive was recorded, or never measured.
		"returnLeg": {"distanceKm": doc.return_leg_distance_km, "durationMinutes": doc.return_leg_duration_minutes}
		if doc.return_leg_distance_km or doc.return_leg_duration_minutes
		else None,
		"totalWeightKg": doc.total_weight_kg,
		# Encoded-polyline string for the real road path -- opaque here, the frontend
		# map decodes it. Null until optimize_route/resequence_route_stops has run at least once.
		"routePolyline": doc.route_polyline,
		"origin": _origin_info(),
		"routingAttribution": routing_client.attribution(),
		"stops": [_serialize_stop(row) for row in sorted(doc.stops, key=lambda r: r.sequence_no)],
		"lines": [_serialize_line(row) for row in doc.lines],
	}
	# A vehicle since removed from its transporter must not stop the plan from opening.
	vehicle_gone = doc.transporter_vehicle and not frappe.db.exists("Transporter Vehicle", doc.transporter_vehicle)
	if doc.status == "Draft" and not vehicle_gone:
		warning = _overload_warning(doc)
		if warning:
			result["overloadWarning"] = warning
	return result


def plan_filters(status=None, search=None, from_date=None, to_date=None, supplier=None) -> dict:
	filters = {}
	# A plan visits several suppliers; it matches if any stop is this one.
	visiting = None
	if supplier:
		visiting = set(
			frappe.get_all("Route Plan Stop", filters={"supplier": supplier, "parenttype": "Route Plan"}, pluck="parent")
		)
		filters["name"] = ["in", list(visiting) or [""]]
	if status:
		filters["status"] = status
	date_range_filter(filters, "scheduled_date", from_date, to_date)
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		matches = (
			set(frappe.get_all("Route Plan", filters={**filters, "name": pattern}, pluck="name"))
			| set(frappe.get_all("Route Plan", filters={**filters, "transporter": pattern}, pluck="name"))
			| set(frappe.get_all("Route Plan", filters={**filters, "transporter_vehicle": pattern}, pluck="name"))
			| set(frappe.get_all("Route Plan", filters={**filters, "vehicle_kind": pattern}, pluck="name"))
			| set(frappe.get_all("Route Plan", filters={**filters, "vehicle_number": pattern}, pluck="name"))
			| set(frappe.get_all("Route Plan", filters={**filters, "driver": pattern}, pluck="name"))
			| set(frappe.get_all("Route Plan Stop", filters={"supplier": pattern, "parenttype": "Route Plan"}, pluck="parent"))
		)
		if visiting is not None:
			matches &= visiting
		filters["name"] = ["in", list(matches) or [""]]
	return filters


@frappe.whitelist(methods=["GET"])
def list_route_plans(
	status: str | None = None,
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	from_date: str | None = None,
	to_date: str | None = None,
):
	"""One page of route plans: status, scheduled-date range and search (plan number, transporter,
	vehicle or a stop's supplier) all applied here."""
	limit, offset = clamp(limit, offset)
	filters = plan_filters(status, search, from_date, to_date)
	total = frappe.db.count("Route Plan", filters=filters)
	names = frappe.get_all("Route Plan", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit)
	return {
		"items": [_serialize(frappe.get_doc("Route Plan", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_route_plan(route_plan: str):
	return _serialize(frappe.get_doc("Route Plan", route_plan))


@frappe.whitelist(methods=["GET"])
def list_available_pickup_lines():
	"""Return PO lines with supplier-ready boxes left after inward bookings and
	Draft Pickup Run/Route Plan reservations, so the route-plan picker matches
	create/dispatch validation instead of showing raw ready_qty."""
	_assert_can_manage_route_plans()
	lines = list_materials_ready_for_pickup()
	# Named, weighed, dated and placed here so the New pickup dialog can list every ready order under
	# its supplier without needing that Purchase Order among the pages the app happens to have loaded.
	rows = {
		row.name: row
		for row in frappe.get_all(
			"Purchase Order Item",
			filters={"name": ["in", [line["line"] for line in lines] or [""]]},
			fields=["name", "item_name", "schedule_date"],
		)
	}
	suppliers = {
		row.name: row
		for row in frappe.get_all(
			"Supplier",
			filters={"name": ["in", [line["supplier"] for line in lines] or [""]]},
			fields=["name", "supplier_name", "custom_latitude", "custom_longitude"],
		)
	}
	for line in lines:
		row, supplier = rows.get(line["line"]), suppliers.get(line["supplier"])
		line["itemName"] = (row and row.item_name) or line["itemCode"]
		line["weightPerBoxKg"] = item_weight_per_box_kg(line["itemCode"])
		line["neededBy"] = str(row.schedule_date) if row and row.schedule_date else None
		line["supplierName"] = (supplier and supplier.supplier_name) or line["supplier"]
		line["hasLocation"] = bool(supplier and supplier.custom_latitude and supplier.custom_longitude)
	return lines


@frappe.whitelist(methods=["POST"])
def preview_route(suppliers: list[str] | str, loads: dict | str | None = None):
	"""The road route a pickup from these suppliers would take, measured without saving anything, for
	the map and distance shown while a pickup is still being put together. Never fails for want of a
	route: whatever is missing is said in `message` and the stops come back unmeasured, so the map
	can still show where they are. `loads` is the kilograms to collect per supplier, used to choose
	which way round the trip goes."""
	_assert_can_manage_route_plans()
	loads = (frappe.parse_json(loads) if isinstance(loads, str) else loads) or {}
	if isinstance(suppliers, str):
		suppliers = frappe.parse_json(suppliers)
	suppliers = sorted(set(suppliers or []))
	if len(suppliers) > MAX_PREVIEW_STOPS:
		frappe.throw(_("A route can be previewed for up to {0} suppliers.").format(MAX_PREVIEW_STOPS), frappe.ValidationError)

	located, without = [], []
	for supplier in suppliers:
		lat, lng = frappe.db.get_value("Supplier", supplier, ["custom_latitude", "custom_longitude"]) or (None, None)
		if lat and lng:
			located.append({"supplier": supplier, "latitude": lat, "longitude": lng})
		else:
			without.append(supplier)
	origin = _origin_info()
	preview = {
		"origin": origin,
		"stops": [_preview_stop(stop, position) for position, stop in enumerate(located)],
		"withoutLocation": without,
		"measured": False,
		"message": None,
		"totalDistanceKm": None,
		"totalDurationMinutes": None,
		"returnLeg": None,
		"routePolyline": None,
		"routingAttribution": routing_client.attribution(),
	}
	if not located:
		preview["message"] = _("No location is set for these suppliers, so there is no route to show.")
		return preview
	if not origin:
		preview["message"] = _("Set the starting point in DMS Purchase Settings to measure the route.")
		return preview

	try:
		result = _best_route(
			(origin["latitude"], origin["longitude"]),
			[(s["latitude"], s["longitude"]) for s in located],
			[flt(loads.get(s["supplier"])) for s in located],
		)
	except routing_client.RouteOptimizationFailed:
		# frappe.throw queued the provider's own text for the screen; the map below says enough.
		frappe.clear_last_message()
		preview["message"] = _("The road route couldn't be measured just now. The map shows where the stops are.")
		return preview

	stops = [_preview_stop(located[index], position, result["legs"][position]) for position, index in enumerate(result["order"])]
	back = result.get("return_leg") or {}
	preview.update(
		{
			"stops": stops,
			"measured": True,
			"returnLeg": {"distanceKm": back.get("distance_km") or 0, "durationMinutes": back.get("duration_minutes") or 0},
			"totalDistanceKm": round(sum(s["legDistanceKm"] for s in stops) + (back.get("distance_km") or 0), 2),
			"totalDurationMinutes": sum(s["legDurationMinutes"] for s in stops) + (back.get("duration_minutes") or 0),
			"routePolyline": result.get("polyline"),
		}
	)
	if without:
		preview["message"] = _("Not on this route, no location set: {0}.").format(", ".join(without))
	return preview


def _preview_stop(stop: dict, position: int, leg: dict | None = None) -> dict:
	return {
		"id": stop["supplier"],
		"sequenceNo": position + 1,
		**stop,
		"legDistanceKm": leg["distance_km"] if leg else None,
		"legDurationMinutes": leg["duration_minutes"] if leg else None,
	}


def _best_route(origin: tuple[float, float], points: list[tuple[float, float]], loads: list[float]) -> dict:
	"""The routing service's order for these places, turned the way homeward_order prefers. One stop
	needs measuring only, which is one call rather than two."""
	if len(points) == 1:
		return _remembered([origin, points], lambda: {"order": [0], **routing_client.compute_fixed_order_legs(origin, points)})
	result = _remembered([origin, points], lambda: routing_client.optimize_waypoints(origin, points))
	order = pickup_combos.homeward_order(origin, points, loads, result["order"])
	if order == result["order"]:
		return result
	turned = [points[i] for i in order]
	return {"order": order, **_remembered(["fixed", origin, turned], lambda: routing_client.compute_fixed_order_legs(origin, turned))}


def _remembered(parts: list, ask) -> dict:
	"""A routing answer kept for a day: the suggestion list asks for the same routes every time it is
	opened, and the routing service allows only so many calls."""
	key = "dms_erp:route_preview:" + hashlib.sha1(json.dumps([routing_client.attribution(), *parts]).encode()).hexdigest()
	result = frappe.cache.get_value(key, expires=True)
	if not result:
		result = ask()
		frappe.cache.set_value(key, result, expires_in_sec=PREVIEW_CACHE_SECONDS)
	return result


@frappe.whitelist(methods=["POST"])
def create_route_plan(
	stops: list[dict] | str,
	lines: list[dict] | str,
	transporter: str | None = None,
	transporter_vehicle: str | None = None,
	scheduled_date=None,
	vehicle_type: str | None = None,
	vehicle_number: str | None = None,
	driver: str | None = None,
):
	"""The truck is either a transporter's registered vehicle (`transporter` + `transporter_vehicle`)
	or a `vehicle_type` with its `vehicle_number` typed in, the same two ways a Pickup Run takes it."""
	_assert_can_manage_route_plans()
	# ERP Desk sends lists as JSON text.
	stops, lines = frappe.parse_json(stops), frappe.parse_json(lines)
	return _create_route_plan(stops, lines, transporter, transporter_vehicle, scheduled_date, vehicle_type, vehicle_number, driver)


def _create_route_plan(
	stops: list[dict],
	lines: list[dict],
	transporter: str | None = None,
	transporter_vehicle: str | None = None,
	scheduled_date=None,
	vehicle_type: str | None = None,
	vehicle_number: str | None = None,
	driver: str | None = None,
) -> dict:
	if not lines:
		frappe.throw(_("A Route Plan needs at least one line."), frappe.ValidationError)

	if transporter_vehicle:
		vehicle_row = _resolve_vehicle_row(transporter, transporter_vehicle)
		vehicle_type, kind, vehicle_number = None, vehicle_row.vehicle_type, vehicle_row.vehicle_number
	else:
		vehicle_number = (vehicle_number or "").strip()
		if not vehicle_type or not vehicle_number:
			frappe.throw(_("Choose a registered vehicle, or give a vehicle type and the vehicle number."), frappe.ValidationError)
		kind = frappe.db.get_value("Vehicle Type", vehicle_type, "vehicle_type_name")
		if not kind:
			frappe.throw(_("Vehicle type {0} does not exist.").format(vehicle_type), frappe.ValidationError)
		transporter = None
	built_stops = _build_stops(stops)
	stop_suppliers = {s["supplier"] for s in built_stops}
	total_weight_kg, enriched_lines = _validate_lines(stop_suppliers, lines)

	doc = frappe.get_doc(
		{
			"doctype": "Route Plan",
			"transporter": transporter,
			"transporter_vehicle": transporter_vehicle,
			"vehicle_kind": kind,
			"vehicle_type": vehicle_type,
			"vehicle_number": vehicle_number,
			"driver": (driver or "").strip() or None,
			"scheduled_date": scheduled_date,
			"status": "Draft",
			"total_weight_kg": total_weight_kg,
			"total_distance_km": 0,
			"total_duration_minutes": 0,
			"stops": built_stops,
			"lines": enriched_lines,
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def add_route_plan_stop(route_plan: str, supplier: str):
	_assert_can_manage_route_plans()
	return _add_route_plan_stop(route_plan, supplier)


def _add_route_plan_stop(route_plan: str, supplier: str) -> dict:
	doc = frappe.get_doc("Route Plan", route_plan)
	if doc.status != "Draft":
		frappe.throw(_("Can only add stops to a Draft Route Plan."), frappe.ValidationError)
	if supplier in {row.supplier for row in doc.stops}:
		frappe.throw(_("{0} already has a stop on this route.").format(supplier), frappe.ValidationError)

	doc.append("stops", _snapshot_stop(supplier, len(doc.stops) + 1))
	# Every distance on the plan, the return drive included, describes the run without this stop.
	_clear_measurements(doc)
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def add_route_plan_line(route_plan: str, purchase_order_item: str, qty: int):
	_assert_can_manage_route_plans()
	return _add_route_plan_line(route_plan, purchase_order_item, qty)


def _add_route_plan_line(route_plan: str, purchase_order_item: str, qty: int) -> dict:
	doc = frappe.get_doc("Route Plan", route_plan)
	if doc.status != "Draft":
		frappe.throw(_("Can only add lines to a Draft Route Plan."), frappe.ValidationError)

	stop_suppliers = {row.supplier for row in doc.stops}
	proposed = [{"purchase_order_item": row.purchase_order_item, "qty": row.qty} for row in doc.lines]
	proposed.append({"purchase_order_item": purchase_order_item, "qty": qty})

	total_weight_kg, enriched = _validate_lines(stop_suppliers, proposed, exclude_route_plan=doc.name)

	doc.set("lines", enriched)
	doc.total_weight_kg = total_weight_kg
	doc.save(ignore_permissions=True)
	return _serialize(doc)


def _apply_measurements(doc, result: dict):
	"""Totals cover the whole round trip, since that is what the truck drives and what the stop
	order was chosen to shorten."""
	back = result.get("return_leg") or {}
	doc.return_leg_distance_km = back.get("distance_km") or 0
	doc.return_leg_duration_minutes = back.get("duration_minutes") or 0
	doc.total_distance_km = round(sum(row.leg_distance_km for row in doc.stops) + doc.return_leg_distance_km, 2)
	doc.total_duration_minutes = sum(row.leg_duration_minutes for row in doc.stops) + doc.return_leg_duration_minutes
	doc.route_polyline = result.get("polyline")


def _clear_measurements(doc):
	for row in doc.stops:
		row.leg_distance_km = 0
		row.leg_duration_minutes = 0
	doc.return_leg_distance_km = 0
	doc.return_leg_duration_minutes = 0
	doc.total_distance_km = 0
	doc.total_duration_minutes = 0
	doc.route_polyline = None


@frappe.whitelist(methods=["POST"])
def optimize_route(route_plan: str):
	"""Calls routing_client.optimize_waypoints (lets the provider choose the stop
	order) for a Draft plan's current stops, overwriting their
	sequence_no/leg_distance_km/leg_duration_minutes and the parent's total_*
	fields. Raises routing_client.RouteOptimizationFailed on any routing-API
	failure -- this is a synchronous staff button-click, unlike
	comms/whats91.py's fire-and-log OTP pattern, so the failure must surface."""
	_assert_can_manage_route_plans()
	return _optimize_route(route_plan)


def _optimize_route(route_plan: str) -> dict:
	doc = frappe.get_doc("Route Plan", route_plan)
	if doc.status != "Draft":
		frappe.throw(_("Can only optimize a Draft Route Plan."), frappe.ValidationError)
	if not doc.stops:
		frappe.throw(_("Route Plan has no stops to optimize."), frappe.ValidationError)

	origin = _route_origin()
	stops = sorted(doc.stops, key=lambda r: r.sequence_no)
	points = [(s.latitude, s.longitude) for s in stops]
	result = routing_client.optimize_waypoints(origin, points)
	order = pickup_combos.homeward_order(origin, points, _stop_loads(doc, stops), result["order"])
	if order != result["order"]:
		result = {"order": order, **routing_client.compute_fixed_order_legs(origin, [points[i] for i in order])}

	new_stops = []
	for position, original_index in enumerate(result["order"]):
		original = stops[original_index]
		leg = result["legs"][position]
		new_stops.append(
			{
				"sequence_no": position + 1,
				"supplier": original.supplier,
				"latitude": original.latitude,
				"longitude": original.longitude,
				"leg_distance_km": leg["distance_km"],
				"leg_duration_minutes": leg["duration_minutes"],
			}
		)

	doc.set("stops", new_stops)
	_apply_measurements(doc, result)
	doc.save(ignore_permissions=True)
	return _serialize(doc)


def _stop_loads(doc, stops) -> list[float] | None:
	"""Kilograms collected at each stop, or None when any line's item has no weight."""
	loads = {stop.supplier: 0.0 for stop in stops}
	for line in doc.lines:
		weight = item_weight_per_box_kg(line.item)
		if not weight:
			return None
		loads[line.supplier] += weight * line.qty
	return [loads[stop.supplier] for stop in stops]


@frappe.whitelist(methods=["POST", "PUT"])
def resequence_route_stops(route_plan: str, stop_order: list[str] | str):
	"""`stop_order` is the staff-chosen ordering, given as the ordered list of
	Route Plan Stop row names (same "row name as reference" convention used
	elsewhere in this app). Recomputes legs via
	routing_client.compute_fixed_order_legs, which measures a caller-FIXED
	order, rather than re-optimizing, since the order is now staff's to keep,
	not the provider's to re-decide."""
	_assert_can_manage_route_plans()
	return _resequence_route_stops(route_plan, frappe.parse_json(stop_order))


def _resequence_route_stops(route_plan: str, stop_order: list[str]) -> dict:
	doc = frappe.get_doc("Route Plan", route_plan)
	if doc.status != "Draft":
		frappe.throw(_("Can only resequence a Draft Route Plan."), frappe.ValidationError)

	rows_by_name = {row.name: row for row in doc.stops}
	if set(stop_order) != set(rows_by_name):
		frappe.throw(_("stop_order must list every existing stop exactly once."), frappe.ValidationError)

	origin = _route_origin()
	ordered_rows = [rows_by_name[name] for name in stop_order]
	result = routing_client.compute_fixed_order_legs(origin, [(r.latitude, r.longitude) for r in ordered_rows])

	new_stops = []
	for position, (row, leg) in enumerate(zip(ordered_rows, result["legs"])):
		new_stops.append(
			{
				"sequence_no": position + 1,
				"supplier": row.supplier,
				"latitude": row.latitude,
				"longitude": row.longitude,
				"leg_distance_km": leg["distance_km"],
				"leg_duration_minutes": leg["duration_minutes"],
			}
		)

	doc.set("stops", new_stops)
	_apply_measurements(doc, result)
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def advance_route_plan_status(route_plan: str, next_status: str):
	_assert_can_manage_route_plans()
	return _advance_route_plan_status(route_plan, next_status)


def _advance_route_plan_status(route_plan: str, next_status: str) -> dict:
	doc = frappe.get_doc("Route Plan", route_plan)
	doc.status = next_status
	doc.save(ignore_permissions=True)  # check_plan and book_trucks do the rest
	result = _serialize(doc)
	if doc.flags.overload_warning:
		result["overloadWarning"] = doc.flags.overload_warning
	return result


def _booking(doc) -> tuple:
	"""What a plan books: changing any of it needs the ready quantity checked again."""
	return (
		sorted(row.supplier for row in doc.stops),
		sorted((row.purchase_order_item, cint(row.qty)) for row in doc.lines),
	)


def check_plan(doc):
	"""The rules every save of a Route Plan must pass. Called by the doctype, so a form saved in ERP
	Desk is held to them exactly like one saved from the staff app."""
	before = doc.get_doc_before_save()
	if not before:
		if (doc.status or "Draft") != "Draft":
			frappe.throw(_("A new Route Plan starts as Draft."), frappe.ValidationError)
	else:
		if doc.status != before.status and doc.status not in ROUTE_PLAN_TRANSITIONS.get(before.status, set()):
			frappe.throw(_("Cannot move a {0} Route Plan to {1}.").format(before.status, doc.status), frappe.ValidationError)
		if before.status != "Draft" and _booking(doc) != _booking(before):
			frappe.throw(_("Only a Draft Route Plan can be changed."), frappe.ValidationError)
		# Distances measured for a different set of places describe another trip.
		if _booking(doc)[0] != _booking(before)[0]:
			_clear_measurements(doc)

	dispatching = bool(before) and before.status == "Draft" and doc.status == "Dispatched"
	if dispatching and not doc.lines:
		frappe.throw(_("A Route Plan needs at least one line."), frappe.ValidationError)
	if doc.lines and (dispatching or not before or _booking(doc) != _booking(before)):
		suppliers = [row.supplier for row in doc.stops]
		if len(suppliers) != len(set(suppliers)):
			frappe.throw(_("Each supplier can only appear once in a Route Plan's stops."), frappe.ValidationError)
		# A stop typed into the form has no location yet: copy the supplier's, as the app does.
		for row in doc.stops:
			if not row.latitude or not row.longitude:
				snapshot = _snapshot_stop(row.supplier, row.sequence_no)
				row.latitude, row.longitude = snapshot["latitude"], snapshot["longitude"]
		total_weight_kg, enriched = _validate_lines(
			set(suppliers),
			[{"purchase_order_item": row.purchase_order_item, "qty": row.qty} for row in doc.lines],
			exclude_route_plan=None if doc.is_new() else doc.name,
		)
		for row, values in zip(doc.lines, enriched):
			row.update(values)
		doc.total_weight_kg = total_weight_kg

	if dispatching:
		doc.flags.overload_warning = _overload_warning(doc)


def _overload_warning(doc) -> str | None:
	"""BRD C.5 asks for an overload WARNING, not prevention -- dispatch still goes ahead."""
	vehicle = _vehicle_of(doc)
	capacity_kg = vehicle["capacity_tonnes"] * 1000
	boxes = sum(cint(row.qty) for row in doc.lines)
	if capacity_kg and flt(doc.total_weight_kg) > capacity_kg:
		over = _("This route totals {0} kg, over {1}'s {2} kg capacity").format(
			round(doc.total_weight_kg), vehicle["number"], round(capacity_kg)
		)
	elif vehicle["capacity_boxes"] and boxes > vehicle["capacity_boxes"]:
		over = _("This route totals {0} boxes, over {1}'s {2} box capacity").format(
			boxes, vehicle["number"], vehicle["capacity_boxes"]
		)
	else:
		return None
	if doc.status == "Draft":
		return _("{0} — reduce the load or choose a bigger vehicle.").format(over)
	return _("{0} — dispatched anyway, review before the truck leaves.").format(over)


def book_trucks(doc):
	"""Dispatching a plan puts one Inward Truck per supplier in the gate queue."""
	before = doc.get_doc_before_save()
	if not (before and before.status == "Draft" and doc.status == "Dispatched"):
		return
	number = _vehicle_of(doc)["number"]
	loads: dict[str, list] = {}
	for row in doc.lines:
		loads.setdefault(row.supplier, []).append(
			{"item": row.item, "boxes": row.qty, "purchase_order": row.purchase_order, "purchase_order_item": row.purchase_order_item}
		)
	for supplier, items in loads.items():
		inward_api.add_truck(supplier=supplier, items=items, vehicle_number=number, route_plan=doc.name)
	if doc.flags.overload_warning:
		frappe.msgprint(doc.flags.overload_warning, indicator="orange", alert=True)
