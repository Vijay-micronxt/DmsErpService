"""Which suppliers' ready material could ride on one truck, and which vehicle suits a load.

Suppliers are put together only when all of these hold: they want the same kind of transport (see
pickup_run_api.transport_mode_for), they sit close to the most urgent one among them, and a single
vehicle carries the combined load. The vehicle offered is the one the load fills best. Everything is
a suggestion -- distances here are straight lines, and the real route is measured only once a Route
Plan is made and optimized."""

from math import asin, ceil, cos, radians, sin, sqrt

import frappe

DEFAULT_COMBINE_KM = 100
DEFAULT_FULL_LOAD_PCT = 70
# Orders weighed against one vehicle at a time, most urgent first.
MAX_ORDERS_PER_LOAD = 40


def distance_km(a: dict, b: dict) -> float:
	"""Straight-line distance between two things carrying latitude/longitude. Pure."""
	lat1, lng1, lat2, lng2 = map(radians, (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
	h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lng2 - lng1) / 2) ** 2
	return 2 * 6371 * asin(sqrt(h))


def homeward_order(origin: tuple, points: list[tuple], loads: list[float] | None, order: list[int]) -> list[int]:
	"""`order` or its reverse, whichever has the truck carrying less over less distance. A round trip
	is about as long either way, so the routing service picks a direction at random; the right one
	goes out to the far stop empty and collects on the way back. Weight times straight-line distance
	decides. Unless every stop's weight is known, all count the same. Pure."""
	if not loads or not all(loads):
		loads = [1.0] * len(points)

	def carried_km(sequence):
		here, aboard, total = origin, 0.0, 0.0
		for index in sequence:
			total += aboard * _between(here, points[index])
			here, aboard = points[index], aboard + loads[index]
		return total + aboard * _between(here, origin)

	back = list(reversed(order))
	return back if carried_km(back) < carried_km(order) else list(order)


def _between(a: tuple, b: tuple) -> float:
	return distance_km({"latitude": a[0], "longitude": a[1]}, {"latitude": b[0], "longitude": b[1]})


def vehicle_options() -> list[dict]:
	"""Every vehicle a pickup can be booked on, both ways: transporters' registered vehicles, and
	the plain vehicle types used when the number is typed in."""
	options = [
		{
			"registered": True,
			"transporter": row.parent,
			"transporterVehicle": row.name,
			"vehicleType": row.vehicle_type,
			"name": row.vehicle_type,
			"vehicleNumber": row.vehicle_number,
			"driver": row.driver_name or None,
			"capacityTonnes": row.capacity_tonnes or 0,
			"capacityBoxes": 0,
		}
		for row in frappe.get_all(
			"Transporter Vehicle",
			filters={"parenttype": "Transporter"},
			fields=["name", "parent", "vehicle_type", "vehicle_number", "capacity_tonnes", "driver_name"],
		)
	]
	options += [
		{
			"registered": False,
			"transporter": None,
			"transporterVehicle": None,
			"vehicleType": row.name,
			"name": row.vehicle_type_name,
			"vehicleNumber": None,
			"driver": None,
			"capacityTonnes": row.capacity_tonnes or 0,
			"capacityBoxes": row.capacity_boxes or 0,
		}
		for row in frappe.get_all("Vehicle Type", fields=["name", "vehicle_type_name", "capacity_tonnes", "capacity_boxes"])
	]
	return options


def fill_ratio(option: dict, weight_kg: float | None, boxes: int) -> float | None:
	"""How full the load makes this vehicle, on whichever of weight and boxes is tighter. None when
	neither can be judged. Pure."""
	ratios = []
	if option["capacityTonnes"] and weight_kg is not None:
		ratios.append(weight_kg / (option["capacityTonnes"] * 1000))
	if option["capacityBoxes"]:
		ratios.append(boxes / option["capacityBoxes"])
	return max(ratios) if ratios else None


def best_vehicle(options: list[dict], mode: str | None, weight_kg: float | None, boxes: int) -> dict | None:
	"""The vehicle that carries the load with the least room to spare, preferring one of the wanted
	kind (a container for container loads, anything else for truck loads) and, between equals, a
	registered one. None when nothing can carry it or nothing can be judged. Pure."""
	fitting = []
	for option in options:
		ratio = fill_ratio(option, weight_kg, boxes)
		if ratio is None or ratio > 1:
			continue
		wrong_kind = bool(mode) and ("container" in (option["name"] or "").lower()) != (mode == "Container")
		fitting.append(((wrong_kind, -ratio, not option["registered"]), ratio, option))
	if not fitting:
		return None
	_key, ratio, option = min(fitting, key=lambda f: f[0])
	return {**option, "fillPct": round(ratio * 100)}


def combine(groups: list[dict], options: list[dict], radius_km: float, window_days: int) -> list[dict]:
	"""Trips that collect from two or more suppliers, from the per-supplier groups of
	pickup_run_api.suggest_pickups (most urgent first). Each group is used at most once. Containers
	are only shared by loads needed within `window_days` of each other, since "container" covers
	everything from a fortnight to months away; truck loads are all urgent already. Pure."""
	trips = []
	for mode in ("Truck", "Container"):
		waiting = [g for g in groups if g["mode"] == mode and g["latitude"] is not None]
		while waiting:
			first = waiting.pop(0)
			members, vehicle = [first], None
			for other in sorted(waiting, key=lambda g: distance_km(first, g)):
				if distance_km(first, other) > radius_km:
					break
				if mode == "Container" and abs(other["daysLeft"] - first["daysLeft"]) > window_days:
					continue
				loads = [*members, other]
				weight = None if any(g["weightKg"] is None for g in loads) else sum(g["weightKg"] for g in loads)
				fits = best_vehicle(options, mode, weight, sum(g["boxes"] for g in loads))
				if fits:
					members, vehicle = loads, fits
			if len(members) < 2:
				continue
			waiting = [g for g in waiting if g not in members]
			weights = [g["weightKg"] for g in members]
			trips.append(
				{
					"mode": mode,
					"daysLeft": first["daysLeft"],
					"neededBy": first["neededBy"],
					"boxes": sum(g["boxes"] for g in members),
					"weightKg": None if None in weights else sum(weights),
					"spreadKm": round(max(distance_km(first, g) for g in members)),
					"vehicle": vehicle,
					"stops": members,
				}
			)
	return sorted(trips, key=lambda t: t["daysLeft"])


def heaviest_set(units: list[dict], capacity_kg: int) -> list[dict]:
	"""The units whose weights add up closest to the capacity without passing it; between equal weights,
	the one with more orders. Weights are rounded up to whole kilograms so a vehicle is never
	overfilled by rounding. Pure."""
	reachable: dict[int, tuple] = {0: ()}
	for index, unit in enumerate(units):
		weight = ceil(round(unit["weightKg"], 3))
		for total, chosen in list(reachable.items()):
			new_total, new_chosen = total + weight, (*chosen, index)
			if new_total <= capacity_kg and (new_total not in reachable or len(new_chosen) > len(reachable[new_total])):
				reachable[new_total] = new_chosen
	return [units[i] for i in reachable[max(reachable)]]


def fill_registered(orders: list[dict], options: list[dict], radius_km: float, min_fill_pct: float) -> list[dict]:
	"""Whole purchase orders that together fill a transporter's registered vehicle by weight: two 250 kg
	orders waiting near each other and a 500 kg truck. This works from the truck outward, where
	best_vehicle works from the load, so it finds the part of a bigger backlog that makes a full
	vehicle. `orders` come most urgent first, each with its supplier, position, weight and kind of
	transport. Only loads of two or more orders filling at least `min_fill_pct` are offered; one order,
	one vehicle is already the per-supplier suggestion. Each order and vehicle is used once, the
	fullest load first. Urgent orders are never put on a container. Pure."""
	waiting = [o for o in orders if o["weightKg"]]
	vehicles = [v for v in options if v["registered"] and v["capacityTonnes"]]
	loads = []
	while waiting and vehicles:
		best = None
		tried = set()
		for vehicle in vehicles:
			capacity_kg = int(vehicle["capacityTonnes"] * 1000)
			container = "container" in (vehicle["name"] or "").lower()
			# A fleet has many lorries of one size, and each would find the very same load.
			if (capacity_kg, container) in tried:
				continue
			tried.add((capacity_kg, container))
			pool = [o for o in waiting if not (container and o["mode"] == "Truck")]
			seen = set()
			for seed in pool:
				if seed["supplier"] in seen:
					continue
				seen.add(seed["supplier"])
				near = [
					o
					for o in pool
					if o["supplier"] == seed["supplier"]
					or (seed["latitude"] is not None and o["latitude"] is not None and distance_km(seed, o) <= radius_km)
				]
				chosen = heaviest_set(near[:MAX_ORDERS_PER_LOAD], capacity_kg)
				if len(chosen) < 2:
					continue
				weight = sum(o["weightKg"] for o in chosen)
				ratio = weight / capacity_kg
				if ratio * 100 < min_fill_pct:
					continue
				days = min((o["daysLeft"] for o in chosen if o["daysLeft"] is not None), default=None)
				rank = (-ratio, days is None, days or 0)
				if best is None or rank < best[0]:
					best = (rank, vehicle, chosen, weight, ratio)
		if not best:
			break
		_rank, vehicle, chosen, weight, ratio = best
		loads.append({"vehicle": {**vehicle, "fillPct": round(ratio * 100)}, "orders": chosen, "weightKg": weight})
		waiting = [o for o in waiting if o not in chosen]
		vehicles = [v for v in vehicles if v is not vehicle]
	return loads
