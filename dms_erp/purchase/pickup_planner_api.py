"""Pickup Planner's one list of collections, whether a run covers one supplier (Pickup Run) or
several (Route Plan).

Staff plan both from the same screen, but the two stay separate doctypes: a Route Plan carries
stops, a route and a tonnage fleet vehicle that a Pickup Run has no use for, and merging them would
mean migrating records already dispatched. Only the listing is joined here, on the server, because
joining two separately paged lists in the browser would put "Load more" out of order and let a
filter miss records not yet loaded."""

import frappe

from dms_erp.pagination import clamp
from dms_erp.purchase import pickup_run_api, route_plan_api


@frappe.whitelist(methods=["GET"])
def list_pickups(
	status: str | None = None,
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	from_date: str | None = None,
	to_date: str | None = None,
	supplier: str | None = None,
):
	"""One page of Pickup Runs and Route Plans together, newest first. Each item is
	{"kind": "run", "run": ...} or {"kind": "route", "plan": ...}, shaped as the two modules' own
	endpoints return them."""
	limit, offset = clamp(limit, offset)
	sources = (
		("run", "Pickup Run", pickup_run_api.run_filters(supplier=supplier, status=status, search=search, from_date=from_date, to_date=to_date)),
		("route", "Route Plan", route_plan_api.plan_filters(
			status=status, search=search, from_date=from_date, to_date=to_date, supplier=supplier
		)),
	)
	total = 0
	rows = []
	for kind, doctype, filters in sources:
		total += frappe.db.count(doctype, filters=filters)
		# The page can come entirely from either side, so each gives up to the page's far end.
		found = frappe.get_all(doctype, filters=filters, fields=["name", "creation"], order_by="creation desc", limit_page_length=offset + limit)
		rows.extend((row.creation, kind, doctype, row.name) for row in found)
	rows.sort(key=lambda r: (r[0], r[3]), reverse=True)

	items = []
	for _creation, kind, doctype, name in rows[offset : offset + limit]:
		doc = frappe.get_doc(doctype, name)
		if kind == "run":
			items.append({"kind": kind, "run": pickup_run_api._serialize(doc)})
		else:
			items.append({"kind": kind, "plan": route_plan_api._serialize(doc)})
	return {"items": items, "total": total, "limit": limit, "offset": offset}
