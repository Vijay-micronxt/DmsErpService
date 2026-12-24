"""What staff see of the display reconciliations (BRD C.10.3): the answers dealers gave, the dealers who have not
answered, and the put-up list -- what to put up in place of a display that is coming down.

The Sample Display Reconciliation records were being written (by staff, and now by the dealer by e-mail or
WhatsApp, see display_monitoring) with nowhere to read them; these three reads are that place.

The put-up list is the other half of withdrawal_api's removal list. That one starts from an item leaving the range
and lists the displays of it still up; this one starts from a display coming down for any reason (the dealer says it
was removed or is loose, staff marked it for replacement, or it was pulled back) and suggests a newer design from
the same series that the dealer is not already showing. A mapped alternative item comes first when there is one.
"""

import frappe
from frappe.utils import add_days, date_diff, getdate, today

from dms_erp.catalog.api import _get_alt_items
from dms_erp.catalog.display_monitoring import _answered
from dms_erp.catalog.sample_api import _assert_can_manage_display
from dms_erp.catalog.utils import is_reorderable
from dms_erp.pagination import clamp

PUT_UP_SUGGESTIONS = 5
PUT_UP_LOOKBACK_DAYS = 180
LIST_CAP = 200


def _names(doctype: str, field: str, keys: set[str]) -> dict[str, str]:
	if not keys:
		return {}
	return {r.name: r[field] for r in frappe.get_all(doctype, filters={"name": ["in", list(keys)]}, fields=["name", field])}


@frappe.whitelist(methods=["GET"])
def list_reconciliations(
	dealer: str | None = None,
	response: str | None = None,
	responded_via: str | None = None,
	placement_slip: str | None = None,
	limit: int = 20,
	offset: int = 0,
) -> dict:
	"""The answers on record, newest first."""
	_assert_can_manage_display()
	limit, offset = clamp(limit, offset)
	filters = {
		key: value
		for key, value in {
			"dealer": dealer,
			"response": response,
			"responded_via": responded_via,
			"placement_slip": placement_slip,
		}.items()
		if value
	}
	rows = frappe.get_all(
		"Sample Display Reconciliation",
		filters=filters,
		fields=["name", "placement_slip", "dealer", "item", "recon_date", "response", "responded_via", "responded_by", "action", "remarks"],
		order_by="creation desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	dealers = _names("Customer", "customer_name", {r.dealer for r in rows})
	items = _names("Item", "item_name", {r.item for r in rows})
	return {
		"items": [
			{
				"id": r.name,
				"placementSlip": r.placement_slip,
				"dealer": r.dealer,
				"dealerName": dealers.get(r.dealer, r.dealer),
				"item": r.item,
				"itemName": items.get(r.item, r.item),
				"reconDate": r.recon_date,
				"response": r.response,
				"respondedVia": r.responded_via,
				"respondedBy": r.responded_by,
				"action": r.action,
				"remarks": r.remarks,
			}
			for r in rows
		],
		"total": frappe.db.count("Sample Display Reconciliation", filters=filters),
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def awaiting_answers() -> list[dict]:
	"""Displays a reminder went out for, with no answer since: the ones to chase, longest waiting first."""
	_assert_can_manage_display()
	slips = frappe.get_all(
		"Display Placement Slip",
		filters={"status": "Active", "last_reminder_sent": ["is", "set"]},
		fields=["name", "dealer", "item", "display_qty", "placement_date", "last_reminder_sent", "last_reminder_interval_months"],
		order_by="last_reminder_sent asc",
	)
	slips = [s for s in slips if not _answered(s.name, s.last_reminder_sent)][:LIST_CAP]
	dealers = {
		r.name: r
		for r in frappe.get_all(
			"Customer",
			filters={"name": ["in", list({s.dealer for s in slips})]} if slips else {"name": ""},
			fields=["name", "customer_name", "custom_phone", "custom_email"],
		)
	}
	items = _names("Item", "item_name", {s.item for s in slips})
	return [
		{
			"placement": s.name,
			"dealer": s.dealer,
			"dealerName": dealers[s.dealer].customer_name if s.dealer in dealers else s.dealer,
			"phone": dealers[s.dealer].custom_phone if s.dealer in dealers else None,
			"email": dealers[s.dealer].custom_email if s.dealer in dealers else None,
			"item": s.item,
			"itemName": items.get(s.item, s.item),
			"displayQty": s.display_qty,
			"placementDate": s.placement_date,
			"lastReminderSent": s.last_reminder_sent,
			"reminderMonths": s.last_reminder_interval_months,
			"daysWaiting": date_diff(today(), s.last_reminder_sent),
		}
		for s in slips
	]


# --- the put-up list -----------------------------------------------------------------------------


def suggestions_for(item: str, dealer: str) -> list[dict]:
	"""Designs to put up in place of `item` at `dealer`: the mapped alternative first, then other sellable items of
	the same series (the same size and base colour when the item has no series), newest first, leaving out what the
	dealer is already showing."""
	source = frappe.db.get_value("Item", item, ["custom_series_ref", "custom_size", "custom_base_colour", "creation"], as_dict=True)
	if not source:
		return []
	showing = set(frappe.get_all("Display Placement Slip", filters={"dealer": dealer, "status": "Active"}, pluck="item"))

	filters = {"name": ["!=", item], "disabled": 0}
	if source.custom_series_ref:
		filters["custom_series_ref"] = source.custom_series_ref
	elif source.custom_size and source.custom_base_colour:
		filters.update({"custom_size": source.custom_size, "custom_base_colour": source.custom_base_colour})
	else:
		filters = None
	candidates = (
		frappe.get_all(
			"Item", filters=filters, fields=["name", "item_name", "creation", "custom_discontinuation_status"], order_by="creation desc", limit=50
		)
		if filters
		else []
	)

	out, seen = [], set()
	for mapped in _get_alt_items(item):
		if mapped not in showing and is_reorderable(frappe.db.get_value("Item", mapped, "custom_discontinuation_status") or "Active"):
			out.append({"item": mapped, "itemName": frappe.db.get_value("Item", mapped, "item_name"), "mapped": True, "newer": False})
			seen.add(mapped)
	for c in candidates:
		if c.name in seen or c.name in showing or not is_reorderable(c.custom_discontinuation_status or "Active"):
			continue
		out.append({"item": c.name, "itemName": c.item_name, "mapped": False, "newer": c.creation > source.creation})
		seen.add(c.name)
		if len(out) >= PUT_UP_SUGGESTIONS:
			break
	# newer designs ahead of older ones; the mapped alternatives stay first and are never cut by the limit
	mapped_count = sum(1 for s in out if s["mapped"])
	return sorted(out, key=lambda s: (not s["mapped"], not s["newer"]))[: max(PUT_UP_SUGGESTIONS, mapped_count)]


def _latest_reconciliation(slip: str) -> dict | None:
	rows = frappe.get_all(
		"Sample Display Reconciliation",
		filters={"placement_slip": slip},
		fields=["recon_date", "response", "responded_via", "action"],
		order_by="creation desc",
		limit=1,
	)
	return rows[0] if rows else None


def _replaced(slip, since) -> bool:
	"""The dealer has put another design of the same series on display since this one came down."""
	series = frappe.db.get_value("Item", slip.item, "custom_series_ref")
	if not series:
		return False
	same_series = frappe.get_all("Item", filters={"custom_series_ref": series}, pluck="name")
	return bool(
		frappe.db.exists(
			"Display Placement Slip",
			{"dealer": slip.dealer, "status": "Active", "name": ["!=", slip.name], "item": ["in", same_series], "placement_date": [">=", since]},
		)
	)


@frappe.whitelist(methods=["GET"])
def put_up_list() -> list[dict]:
	"""Displays that are down, coming down or marked for replacement, with what to put up instead."""
	_assert_can_manage_display()
	since_limit = add_days(today(), -PUT_UP_LOOKBACK_DAYS)
	slips = frappe.get_all(
		"Display Placement Slip",
		filters={"status": ["in", ["Active", "Removed", "Pulled Back"]], "modified": [">=", since_limit]},
		fields=["name", "dealer", "item", "display_qty", "placement_date", "status", "modified"],
		order_by="modified desc",
	)
	rows = []
	for slip in slips:
		recon = _latest_reconciliation(slip.name)
		if slip.status == "Active":
			if not (recon and recon.action == "Put-up Replacement"):
				continue
			reason = "Marked for replacement"
		elif slip.status == "Removed":
			reason = {"Removed": "Dealer says it was removed", "Loose Not Shown": "Dealer says it is loose / not shown"}.get(
				recon.response if recon else None, "Taken down"
			)
		else:
			reason = "Pulled back to the warehouse"
		since = recon.recon_date if recon else getdate(slip.modified)
		if _replaced(slip, since):
			continue
		rows.append((slip, reason, since))
		if len(rows) >= LIST_CAP:
			break

	dealers = _names("Customer", "customer_name", {s.dealer for s, _r, _d in rows})
	items = _names("Item", "item_name", {s.item for s, _r, _d in rows})
	return [
		{
			"placement": slip.name,
			"dealer": slip.dealer,
			"dealerName": dealers.get(slip.dealer, slip.dealer),
			"item": slip.item,
			"itemName": items.get(slip.item, slip.item),
			"displayQty": slip.display_qty,
			"placementDate": slip.placement_date,
			"status": slip.status,
			"reason": reason,
			"since": str(since),
			"suggestions": suggestions_for(slip.item, slip.dealer),
		}
		for slip, reason, since in rows
	]
