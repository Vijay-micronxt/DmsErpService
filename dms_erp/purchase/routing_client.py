"""Road-routing client for BRD C.5 route planning. Named for the capability
(routing), not the vendor, so the provider stays swappable without a rename --
route_plan_api.py never imports `requests` or touches an HTTP response
directly, only this module's functions.

Two providers sit behind the same two functions. openrouteservice (HeiGIT,
OpenStreetMap data) is used whenever its key is configured, because its free
plan covers this app's volume and Google Routes needs a billed account.
Google Routes remains for a site that has only a Google key. openrouteservice
has no live traffic, so its drive times are estimates.

Unlike comms/whats91.py's send_otp_template (which never raises, since a
silent WhatsApp-delivery failure must not change request_otp's own response
shape), both routing functions RAISE RouteOptimizationFailed on any failure --
missing API key, a non-2xx response, a stop the provider cannot reach by road,
or a network error. optimize_route/resequence_route_stops are synchronous
staff button-clicks with no safe default route to fall back to, so the failure
must surface to the caller, not degrade silently. For the same reason there is
no automatic fall-over from one provider to the other.

Config (site_config.json -- credentials, not business data, so they do NOT
live on DMS Purchase Settings alongside the route origin lat/long -- see
README.md's "Required site_config.json keys"):

  dms_erp_openrouteservice_api_key -- openrouteservice (api.heigit.org) key
  dms_erp_openrouteservice_profile -- optional; "driving-hgv" (truck, the
                                      default since these runs are trucks and
                                      containers) or "driving-car"
  dms_erp_google_maps_api_key      -- Google Maps Platform key with the Routes
                                      API enabled

`optimize_waypoints` lets the provider choose the stop order;
`compute_fixed_order_legs` only measures a caller-supplied order -- used by
resequence_route_stops after a staff member manually re-orders stops.

Both also return the route's `polyline` -- the encoded-polyline string
(5-decimal precision, the same format from either provider) for the real road
path, so the frontend can draw it instead of a straight line between stops.
Only ever stored as the opaque encoded string; decoding it is the frontend's
job."""

import frappe
import requests

_ROUTES_API_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
# api.openrouteservice.org, the host in most older examples, was switched off in November 2026.
_ORS_DIRECTIONS_URL = "https://api.heigit.org/openrouteservice/v2/directions/{profile}"
_ORS_OPTIMIZATION_URL = "https://api.heigit.org/vroom/v0"
_ORS_DEFAULT_PROFILE = "driving-hgv"
_ORS_ATTRIBUTION = "Routing &copy; openrouteservice.org by HeiGIT"
_REQUEST_TIMEOUT_SECONDS = 30


class RouteOptimizationFailed(Exception):
	pass


def _uses_openrouteservice() -> bool:
	return bool(frappe.conf.get("dms_erp_openrouteservice_api_key"))


def attribution() -> str | None:
	"""The credit line openrouteservice's terms require wherever its route is shown."""
	return _ORS_ATTRIBUTION if _uses_openrouteservice() else None


def _get_google_api_key() -> str:
	key = frappe.conf.get("dms_erp_google_maps_api_key")
	if not key:
		frappe.throw(
			"Route planning is not configured. Set 'dms_erp_openrouteservice_api_key' (free, "
			"openrouteservice.org) or 'dms_erp_google_maps_api_key' in site_config.json.",
			exc=RouteOptimizationFailed,
		)
	return key


def _post(url: str, payload: dict, headers: dict) -> dict:
	try:
		response = requests.post(
			url,
			json=payload,
			headers={"Content-Type": "application/json", **headers},
			timeout=_REQUEST_TIMEOUT_SECONDS,
		)
	except requests.RequestException:
		# The library's own text is a connection-pool dump that tells staff nothing; it goes to the
		# Error Log for whoever has to diagnose it.
		frappe.log_error(title="Routing service unreachable", message=frappe.get_traceback())
		frappe.throw(
			"The route service is not reachable right now. The plan is unchanged; try again in a few minutes.",
			exc=RouteOptimizationFailed,
		)

	if response.status_code != 200:
		frappe.throw(
			f"Route computation failed: HTTP {response.status_code} | {response.text[:500]}",
			exc=RouteOptimizationFailed,
		)

	try:
		return response.json()
	except ValueError:
		frappe.throw("Route computation returned an invalid response.", exc=RouteOptimizationFailed)


def _waypoint(point: tuple[float, float]) -> dict:
	lat, lng = point
	return {"location": {"latLng": {"latitude": lat, "longitude": lng}}}


def _call_routes_api(payload: dict, field_mask: str) -> dict:
	data = _post(_ROUTES_API_URL, payload, {"X-Goog-Api-Key": _get_google_api_key(), "X-Goog-FieldMask": field_mask})
	if not data.get("routes"):
		frappe.throw("Route computation returned no route.", exc=RouteOptimizationFailed)
	return data


def _ors_profile() -> str:
	return frappe.conf.get("dms_erp_openrouteservice_profile") or _ORS_DEFAULT_PROFILE


def _ors_point(point: tuple[float, float]) -> list[float]:
	# openrouteservice takes longitude first, the reverse of every tuple in this app.
	lat, lng = point
	return [lng, lat]


def _ors_post(url: str, payload: dict) -> dict:
	return _post(url, payload, {"Authorization": frappe.conf.get("dms_erp_openrouteservice_api_key")})


def _ors_visit_order(origin: tuple[float, float], stops: list[tuple[float, float]]) -> list[int]:
	data = _ors_post(
		_ORS_OPTIMIZATION_URL,
		{
			"vehicles": [{"id": 1, "profile": _ors_profile(), "start": _ors_point(origin), "end": _ors_point(origin)}],
			"jobs": [{"id": index + 1, "location": _ors_point(stop)} for index, stop in enumerate(stops)],
		},
	)
	steps = (data.get("routes") or [{}])[0].get("steps") or []
	order = [step["id"] - 1 for step in steps if step.get("type") == "job"]
	# A stop the optimiser cannot fit is listed as unassigned on an otherwise successful reply;
	# saving that order would silently drop the supplier from the plan.
	if sorted(order) != list(range(len(stops))):
		frappe.throw("Route computation could not place every stop on a road route.", exc=RouteOptimizationFailed)
	return order


def _ors_measure(origin: tuple[float, float], ordered_stops: list[tuple[float, float]]) -> dict:
	data = _ors_post(
		_ORS_DIRECTIONS_URL.format(profile=_ors_profile()),
		{"coordinates": [_ors_point(p) for p in (origin, *ordered_stops, origin)]},
	)
	if not data.get("routes"):
		frappe.throw("Route computation returned no route.", exc=RouteOptimizationFailed)
	route = data["routes"][0]
	segments = route.get("segments") or []
	if len(segments) < len(ordered_stops):
		frappe.throw("Route computation did not measure every stop.", exc=RouteOptimizationFailed)
	legs = [_leg(s.get("distance") or 0, s.get("duration") or 0) for s in segments]
	return {**_split_return_leg(legs, len(ordered_stops)), "polyline": route.get("geometry")}


def optimize_waypoints(origin: tuple[float, float], stops: list[tuple[float, float]]) -> dict:
	"""Lets the routing provider choose the visiting order for `stops`, starting and
	ending at `origin` (the depot).
	Returns {"order": [int, ...], "legs": [{"distance_km": float, "duration_minutes": int}, ...],
	"return_leg": {"distance_km", "duration_minutes"} | None,
	"polyline": str | None} -- `order` is the 0-based permutation of the input
	`stops` list the provider chose, `legs` has one entry per stop in that chosen
	order (the leg arriving at it), and `polyline` is the whole route's
	encoded-polyline string (None if the response didn't include one)."""
	if not stops:
		frappe.throw("optimize_waypoints needs at least one stop.", exc=RouteOptimizationFailed)

	if _uses_openrouteservice():
		order = _ors_visit_order(origin, stops)
		# The optimiser returns only totals and arrival times; per-leg figures and the road line
		# come from measuring its order, the same call a manual re-order makes.
		return {"order": order, **_ors_measure(origin, [stops[i] for i in order])}

	payload = {
		"origin": _waypoint(origin),
		"destination": _waypoint(origin),
		"intermediates": [_waypoint(s) for s in stops],
		"travelMode": "DRIVE",
		"optimizeWaypointOrder": True,
	}
	data = _call_routes_api(
		payload,
		field_mask="routes.optimizedIntermediateWaypointIndex,routes.legs.distanceMeters,"
		"routes.legs.duration,routes.polyline.encodedPolyline",
	)
	route = data["routes"][0]
	order = route.get("optimizedIntermediateWaypointIndex") or list(range(len(stops)))
	legs = route.get("legs") or []
	summaries = [_summarize_leg(leg) for leg in legs]
	return {"order": order, **_split_return_leg(summaries, len(stops)), "polyline": _route_polyline(route)}


def compute_fixed_order_legs(origin: tuple[float, float], ordered_stops: list[tuple[float, float]]) -> dict:
	"""Computes leg distance/duration for a caller-fixed stop order -- used after
	a staff member manually reorders stops, where the provider is no longer
	choosing the sequence, only measuring it. Returns
	{"legs": [{"distance_km", "duration_minutes"}, ...], "polyline": str | None},
	one leg per stop in the given order."""
	if not ordered_stops:
		return {"legs": [], "polyline": None}

	if _uses_openrouteservice():
		return _ors_measure(origin, ordered_stops)

	payload = {
		"origin": _waypoint(origin),
		"destination": _waypoint(origin),
		"intermediates": [_waypoint(s) for s in ordered_stops],
		"travelMode": "DRIVE",
		"optimizeWaypointOrder": False,
	}
	data = _call_routes_api(
		payload, field_mask="routes.legs.distanceMeters,routes.legs.duration,routes.polyline.encodedPolyline"
	)
	route = data["routes"][0]
	legs = route.get("legs") or []
	summaries = [_summarize_leg(leg) for leg in legs]
	return {**_split_return_leg(summaries, len(ordered_stops)), "polyline": _route_polyline(route)}


def _split_return_leg(legs: list[dict], stop_count: int) -> dict:
	"""Providers report one leg per hop, the last being the drive back to the origin. It is kept
	apart because it arrives at no stop, but it is still part of the run: leaving it out of the
	totals once made a longer stop order look 77 km shorter than a better one."""
	return {"legs": legs[:stop_count], "return_leg": legs[stop_count] if len(legs) > stop_count else None}


def _route_polyline(route: dict) -> str | None:
	return (route.get("polyline") or {}).get("encodedPolyline")


def _summarize_leg(leg: dict) -> dict:
	duration_seconds = int((leg.get("duration") or "0s").rstrip("s") or 0)
	return _leg(leg.get("distanceMeters") or 0, duration_seconds)


def _leg(distance_metres: float, duration_seconds: float) -> dict:
	return {"distance_km": round(distance_metres / 1000, 2), "duration_minutes": round(duration_seconds / 60)}
