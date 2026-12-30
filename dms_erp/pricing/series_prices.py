"""Series prices applied to the items of a series: the Standard Dealer, Dealer and Master Dealer rates
are set once on the Product Series and put onto its items.

Never automatic. Saving a series' rates changes no item; someone with pricing rights sees every item
whose price would change, old beside new, and applies the ones they pick. A silent cascade would
reprice hundreds of items off one typo, and would wipe an item's deliberately different price without
anyone seeing it. (pricing.api.approve_price still copies the Standard and Master rates when an item's
Dealer price is first approved, as before.)

Applying a rate is a price approval, so it is recorded the same way: a history row on the item's price
proposal, and applying the Dealer rate marks that proposal Approved. Most migrated items have no
proposal (it needs a supplier and a purchase cost, which nobody has given for them); rather than
invent a cost, those get the price and a comment on the Item saying who changed it."""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime, nowdate

from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import DEALER_PRICE_LIST, PRICE_LISTS


def _series_rates(series: str) -> dict[str, float]:
	"""The rates a series actually states. A list with no rate (or 0) is left alone on its items."""
	rows = frappe.get_all(
		"Series Price List Rate",
		filters={"parenttype": "Product Series", "parent": series, "price_list": ["in", list(PRICE_LISTS)]},
		fields=["price_list", "rate"],
	)
	return {row.price_list: flt(row.rate) for row in rows if flt(row.rate) > 0}


def _current_prices(items: list[str]) -> dict[tuple[str, str], float]:
	prices: dict[tuple[str, str], float] = {}
	if not items:
		return prices
	for row in frappe.get_all(
		"Item Price",
		filters={"item_code": ["in", items], "price_list": ["in", list(PRICE_LISTS)]},
		fields=["item_code", "price_list", "price_list_rate"],
		order_by="modified desc",
	):
		prices.setdefault((row.item_code, row.price_list), row.price_list_rate)  # newest wins, as get_value picks
	return prices


def _preview(series: str) -> dict:
	rates = _series_rates(series)
	items = frappe.get_all(
		"Item", filters={"custom_series_ref": series, "disabled": 0}, fields=["name", "item_name"], order_by="item_name asc"
	)
	names = [item.name for item in items]
	prices = _current_prices(names)
	proposals = set(frappe.get_all("Item Price Proposal", filters={"name": ["in", names]}, pluck="name")) if names else set()

	rows = []
	for item in items:
		current = {price_list: prices.get((item.name, price_list)) for price_list in PRICE_LISTS}
		changed = [pl for pl, rate in rates.items() if current[pl] is None or flt(current[pl], 2) != flt(rate, 2)]
		if not changed:
			continue
		cost = frappe.get_doc("Item Price Proposal", item.name).landing_cost() if item.name in proposals else 0
		rows.append(
			{
				"item": item.name,
				"itemName": item.item_name,
				"current": current,
				"changes": changed,
				"landingCost": cost or None,
				# Worth a second look before applying; never blocked, since clearance pricing is a real thing.
				"belowCost": [pl for pl in changed if cost and rates[pl] < cost],
			}
		)
	return {
		"series": series,
		"rates": {price_list: rates.get(price_list) for price_list in PRICE_LISTS},
		"itemCount": len(items),
		"items": rows,
	}


@frappe.whitelist(methods=["GET"])
def preview_series_prices(series: str) -> dict:
	"""The series' rates, and each of its items whose price differs from them."""
	pricing_api._assert_can_manage_pricing()
	if not frappe.db.exists("Product Series", series):
		frappe.throw(_("Series {0} was not found.").format(series), frappe.ValidationError)
	return _preview(series)


@frappe.whitelist(methods=["POST"])
def save_series_prices(series: str, rates: dict) -> dict:
	"""`rates` is {price list: rate or null}; null or blank removes that list's rate from the series.
	No item changes here. Returns the preview against the new rates."""
	pricing_api._assert_can_manage_pricing()
	doc = frappe.get_doc("Product Series", series)
	unknown = set(rates) - set(PRICE_LISTS)
	if unknown:
		frappe.throw(_("Invalid price_list: {0}").format(", ".join(sorted(unknown))), frappe.ValidationError)

	# A rate on some other price list, entered in Desk, is not this screen's to drop.
	kept = {row.price_list: row.rate for row in doc.price_list_rates}
	for price_list, value in rates.items():
		if value in (None, ""):
			kept.pop(price_list, None)
			continue
		if flt(value) <= 0:
			frappe.throw(_("The {0} rate must be greater than 0.").format(price_list), frappe.ValidationError)
		kept[price_list] = flt(value)
	doc.set("price_list_rates", [{"price_list": price_list, "rate": rate} for price_list, rate in kept.items()])
	doc.save(ignore_permissions=True)
	return _preview(series)


def _apply_to_item(item: str, changes: dict[str, tuple[float | None, float]], reason: str):
	"""`changes` is {price list: (old, new)}."""
	if frappe.db.exists("Item Price Proposal", item):
		doc = frappe.get_doc("Item Price Proposal", item)
		for price_list, (old, new) in changes.items():
			doc.append(
				"history",
				{
					"price_list": price_list,
					"old_price": old,
					"new_price": new,
					"cost_price": doc.landing_cost(),
					"margin_pct": doc.margin_pct,
					"effective_date": nowdate(),
					"approved_by": frappe.session.user,
					"reason": reason,
					"updated_at": now_datetime(),
				},
			)
		if DEALER_PRICE_LIST in changes:
			doc.status = "Approved"
		# A price approval, so the action desk_guard lets set Approved. Without the flag, applying series
		# prices to any item that has a proposal failed from the day that guard was added.
		doc.flags.dms_action = True
		doc.save(ignore_permissions=True)
	else:
		listed = "; ".join(f"{price_list}: {'none' if old is None else flt(old, 2)} to {flt(new, 2)}" for price_list, (old, new) in changes.items())
		frappe.get_doc("Item", item).add_comment("Info", f"{reason}. {listed}.")
	for price_list, (_old, new) in changes.items():
		pricing_api.set_price_for_list(item, price_list, new)


@frappe.whitelist(methods=["POST"])
def apply_series_prices(series: str, items: list[str] | str, rates: dict | str) -> dict:
	"""Puts the series' rates on the chosen items. `rates` is what the approver was shown: if the
	series has changed since, nothing is applied, because they approved different figures. Returns
	{applied, preview}.

	`items` and `rates` also arrive as JSON text: the Desk button's frappe.call form-encodes a list or
	object that way, and the strict list[str]/dict signature rejected it before this ran (the staff
	app sends a JSON body, so only Desk hit it)."""
	pricing_api._assert_can_manage_pricing()
	items = frappe.parse_json(items) if isinstance(items, str) else items
	rates = frappe.parse_json(rates) if isinstance(rates, str) else rates
	current = _series_rates(series)
	shown = {price_list: flt(rate) for price_list, rate in rates.items() if flt(rate) > 0}
	if {pl: flt(r, 2) for pl, r in current.items()} != {pl: flt(r, 2) for pl, r in shown.items()}:
		frappe.throw(_("The series prices have changed since you looked. Check the new figures and apply again."), frappe.ValidationError)
	if not current:
		frappe.throw(_("Set at least one price on the series first."), frappe.ValidationError)
	if not items:
		frappe.throw(_("Choose at least one item."), frappe.ValidationError)

	pending = {row["item"]: row for row in _preview(series)["items"]}
	members = set(frappe.get_all("Item", filters={"custom_series_ref": series, "name": ["in", items]}, pluck="name"))
	strangers = [item for item in items if item not in members]
	if strangers:
		frappe.throw(_("These items are not in series {0}: {1}").format(series, ", ".join(strangers[:10])), frappe.ValidationError)

	series_name = frappe.db.get_value("Product Series", series, "series_name") or series
	applied = 0
	for item in dict.fromkeys(items):
		row = pending.get(item)
		if not row:  # already at the series rates
			continue
		_apply_to_item(item, {pl: (row["current"][pl], current[pl]) for pl in row["changes"]}, f"Series price ({series_name})")
		applied += 1
	return {"applied": applied, "preview": _preview(series)}
