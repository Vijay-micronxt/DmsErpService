"""Which suppliers' ready material could ride on one truck, and which vehicle suits a load.

Suppliers are put together only when all of these hold: they want the same kind of transport (see
pickup_run_api.transport_mode_for), they sit close to the most urgent one among them, and a single
vehicle carries the combined load. The vehicle offered is the one the load fills best. Everything is
a suggestion -- distances here are straight lines, and the real route is measured only once a Route
Plan is made and optimized."""

from math import asin, cos, radians, sin, sqrt

import frappe

DEFAULT_COMBINE_KM = 100


def distance_km(a: dict, b: dict) -> float:
	"""Straight-line distance between two things carrying latitude/longitude. Pure."""
	lat1, lng1, lat2, lng2 = map(radians, (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
	h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lng2 - lng1) / 2) ** 2
	return 2 * 6371 * asin(sqrt(h))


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
