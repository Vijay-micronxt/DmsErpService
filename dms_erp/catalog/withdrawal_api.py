"""Product withdrawal (BRD C.10.5): which slow items to take out of the range, and what follows.

The rule is the BRD's: an item qualifies when it has been on display for at least N months in at
least N stores AND its retail sales over the last year are below the series threshold. It is read
as "shown widely and long enough, and still not selling". An earlier version moved items shown in
FEWER than N stores, the reverse of that, and used days since the last sale in place of display
time.

The daily job only finds and announces candidates. C.10.5 says the threshold is set at series level
"while the status change is confirmed at item level", so a status moves only through
confirm_withdrawal, one item and one step at a time. Candidates are worked out when asked for
rather than stored, so a list can never go stale: an item that starts selling simply drops out.

All three limits live on the Series (a slow premium range and a fast budget range do not share one
shelf life). A Series takes part only with withdrawal_automation_enabled ticked AND all three set
above 0.

Not yet the BRD's own: its lifecycle is Active -> PDC -> Against Order -> Discontinued, while this
app has five states of its own (catalog.utils.DISCONTINUATION_STATUSES) that sales, purchase,
dealer visibility and the staff app all match on. Remapping them changes item data and needs
Pacific's sign-off first. For the same reason a "PDC"-like status here is not hidden from dealers.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_months, today

from dms_erp.approvals.api import _users_with_any_role
from dms_erp.catalog.api import _get_alt_items
from dms_erp.catalog.sample_api import (
	SAMPLE_DISPLAY_ROLES,
	_assert_can_manage_display,
	retail_invoice_filter,
)
from dms_erp.catalog.utils import DISCONTINUATION_STATUSES, status_label

CONFIRM_ROLES = {"DMS Management", "System Manager"}
NOTIFY_DISPLAY_ROLES = SAMPLE_DISPLAY_ROLES - {"System Manager"}

# Never as far as Pulled Back: that blocks a sale outright and is set by hand on the item.
FORWARD_STEPS = {
	"Active": "Partially Discontinued",
	"Partially Discontinued": "Factory Discontinued",
	"Factory Discontinued": "Display Removal Pending",
}
WITHDRAWN_STATUSES = [s for s in DISCONTINUATION_STATUSES if s != "Active"]
ALTERNATE_LIMIT = 3


def _series_with_rules() -> dict:
	"""Checked in Python rather than as a DB filter: an unset Int and a deliberate blank are not
	reliably told apart in the database, and a 0 limit must never read as "always met"."""
	rows = frappe.get_all(
		"Product Series",
		filters={"withdrawal_automation_enabled": 1},
		fields=["name", "withdrawal_min_display_months", "withdrawal_min_store_count", "withdrawal_min_annual_sales_boxes"],
	)
	return {
		r.name: r
		for r in rows
		if (r.withdrawal_min_display_months or 0) > 0
		and (r.withdrawal_min_store_count or 0) > 0
		and (r.withdrawal_min_annual_sales_boxes or 0) > 0
	}


def _display_store_counts(items: list[str], months: int) -> dict[str, int]:
	"""Dealers whose display of each item is still up and was placed at least `months` ago. A
	Display Placement Slip is a real display, unlike Dealer Catalog assignment, which only means
	the dealer is allowed to see the item."""
	rows = frappe.db.sql(
		"""
		select item, count(distinct dealer) as stores
		from `tabDisplay Placement Slip`
		where status = 'Active' and item in %(items)s and placement_date <= %(placed_by)s
		group by item
		""",
		{"items": tuple(items), "placed_by": add_months(today(), -int(months))},
		as_dict=True,
	)
	return {r.item: r.stores for r in rows}


def _annual_retail_boxes(items: list[str]) -> dict[str, float]:
	"""Retail quantity on submitted invoices over the last 12 months, in stock units. Invoices and
	not Sales Orders, so that the history migrated from Tally counts: reading orders alone made
	everything sold before this app look like it had never sold."""
	conditions, params = retail_invoice_filter()
	conditions += ["si.posting_date >= %(since)s", "sii.item_code in %(items)s"]
	params.update({"since": add_days(today(), -365), "items": tuple(items)})
	rows = frappe.db.sql(
		f"""
		select sii.item_code as item, sum(sii.stock_qty) as boxes
		from `tabSales Invoice` si
		inner join `tabSales Invoice Item` sii on sii.parent = si.name
		inner join `tabCustomer` c on c.name = si.customer
		where {" and ".join(conditions)}
		group by sii.item_code
		""",
		params,
		as_dict=True,
	)
	return {r.item: float(r.boxes or 0) for r in rows}


def _candidates(item: str | None = None) -> list[dict]:
	rules = _series_with_rules()
	if not rules:
		return []
	filters = {"custom_series_ref": ["in", list(rules)], "disabled": 0}
	if item:
		filters["name"] = item
	by_series: dict[str, list] = {}
	for row in frappe.get_all("Item", filters=filters, fields=["name", "item_name", "custom_series_ref", "custom_discontinuation_status"]):
		# Filtered here, not in the query: an item that never had a status stored is Active.
		row.status = row.custom_discontinuation_status or "Active"
		if row.status in FORWARD_STEPS:
			by_series.setdefault(row.custom_series_ref, []).append(row)

	found = []
	for series, rows in by_series.items():
		rule = rules[series]
		stores = _display_store_counts([r.name for r in rows], rule.withdrawal_min_display_months)
		shown = [r for r in rows if stores.get(r.name, 0) >= rule.withdrawal_min_store_count]
		if not shown:
			continue
		boxes = _annual_retail_boxes([r.name for r in shown])
		for r in shown:
			sold = boxes.get(r.name, 0.0)
			if sold >= rule.withdrawal_min_annual_sales_boxes:
				continue
			next_status = FORWARD_STEPS[r.status]
			found.append(
				{
					"item": r.name,
					"itemName": r.item_name,
					"series": series,
					"status": r.status,
					"statusLabel": status_label(r.status),
					"nextStatus": next_status,
					"nextStatusLabel": status_label(next_status),
					"displayStores": stores[r.name],
					"minStoreCount": rule.withdrawal_min_store_count,
					"minDisplayMonths": rule.withdrawal_min_display_months,
					"retailSalesBoxes": sold,
					"salesThresholdBoxes": rule.withdrawal_min_annual_sales_boxes,
				}
			)
	return sorted(found, key=lambda c: (c["series"], c["item"]))


def _alternates(item: str) -> list[dict]:
	"""What to put up instead: the alternatives staff mapped to the item first (every one that is still
	Active), then Active items of the same size and base colour (of the same series when the item has
	no base colour recorded). Mapped ones are never cut off by the limit, which only caps the filler."""
	source = frappe.db.get_value("Item", item, ["custom_size", "custom_base_colour", "custom_series_ref"], as_dict=True)
	codes = []
	mapped = [m for m in _get_alt_items(item) if (frappe.db.get_value("Item", m, "custom_discontinuation_status") or "Active") == "Active"]
	codes.extend(mapped)

	filters = {"name": ["!=", item], "disabled": 0, "custom_discontinuation_status": ["in", ["Active", ""]]}
	if source.custom_size and source.custom_base_colour:
		filters.update({"custom_size": source.custom_size, "custom_base_colour": source.custom_base_colour})
	elif source.custom_series_ref:
		filters["custom_series_ref"] = source.custom_series_ref
	else:
		filters = None
	if filters:
		codes += frappe.get_all("Item", filters=filters, pluck="name", order_by="name asc", limit=ALTERNATE_LIMIT)

	codes = list(dict.fromkeys(codes))[: max(ALTERNATE_LIMIT, len(mapped))]
	return [{"item": code, "itemName": frappe.db.get_value("Item", code, "item_name"), "mapped": code in mapped} for code in codes]


def _removals(item: str | None = None) -> list[dict]:
	"""Displays still up for an item that has left Active, whether the status was confirmed here or
	set by hand. Pulling one back (sample_api.pullback_display) takes it off this list."""
	conditions = ["dps.status = 'Active'", "i.custom_discontinuation_status in %(statuses)s"]
	if item:
		conditions.append("dps.item = %(item)s")
	rows = frappe.db.sql(
		f"""
		select dps.name as placement, dps.item, i.item_name, i.custom_discontinuation_status as status,
			dps.dealer, c.customer_name as dealer_name, dps.display_qty, dps.placement_date
		from `tabDisplay Placement Slip` dps
		inner join `tabItem` i on i.name = dps.item
		inner join `tabCustomer` c on c.name = dps.dealer
		where {" and ".join(conditions)}
		order by dps.item, c.customer_name
		""",
		{"statuses": tuple(WITHDRAWN_STATUSES), "item": item},
		as_dict=True,
	)
	alternates = {code: _alternates(code) for code in {r.item for r in rows}}
	return [
		{
			"placement": r.placement,
			"item": r.item,
			"itemName": r.item_name,
			"status": r.status,
			"statusLabel": status_label(r.status),
			"dealer": r.dealer,
			"dealerName": r.dealer_name,
			"displayQty": r.display_qty,
			"placementDate": r.placement_date,
			"alternates": alternates[r.item],
		}
		for r in rows
	]


PULLED_BACK_LIMIT = 50


def _pulled_back() -> list[dict]:
	"""The other half of _removals: displays already taken down, newest first, so Management can see
	what was decided for each (resell / write off / clearance) after it drops off the to-do list.
	The slip has no pullback-date field of its own; `modified` is when it was set to Pulled Back,
	as nothing edits a slip after that."""
	rows = frappe.db.sql(
		"""
		select dps.name as placement, dps.item, i.item_name, dps.dealer, c.customer_name as dealer_name,
			dps.display_qty, dps.placement_date, dps.`condition`, dps.pullback_decision, dps.modified
		from `tabDisplay Placement Slip` dps
		inner join `tabItem` i on i.name = dps.item
		inner join `tabCustomer` c on c.name = dps.dealer
		where dps.status = 'Pulled Back'
		order by dps.modified desc
		limit %(limit)s
		""",
		{"limit": PULLED_BACK_LIMIT},
		as_dict=True,
	)
	return [
		{
			"placement": r.placement,
			"item": r.item,
			"itemName": r.item_name,
			"dealer": r.dealer,
			"dealerName": r.dealer_name,
			"displayQty": r.display_qty,
			"placementDate": r.placement_date,
			"pulledBackOn": str(r.modified)[:10],
			"condition": r.condition,
			"decision": r.pullback_decision,
		}
		for r in rows
	]


def _notify(roles: set[str], subject: str):
	for user in _users_with_any_role(roles):
		frappe.get_doc({"doctype": "Notification Log", "for_user": user, "type": "Alert", "subject": subject}).insert(
			ignore_permissions=True
		)


@frappe.whitelist(methods=["GET"])
def withdrawal_review() -> dict:
	"""The items waiting for a decision and the displays to take down."""
	_assert_can_manage_display()
	return {
		"candidates": _candidates(),
		"removals": _removals(),
		"pulledBack": _pulled_back(),
		"canConfirm": bool(set(frappe.get_roles(frappe.session.user)) & CONFIRM_ROLES),
	}


@frappe.whitelist(methods=["POST"])
def confirm_withdrawal(item: str, next_status: str) -> dict:
	"""Move one item one step. `next_status` is the step the person saw on screen: if the item has
	already moved or no longer qualifies, nothing happens, so a second click or a second user
	cannot push it two steps."""
	if not set(frappe.get_roles(frappe.session.user)) & CONFIRM_ROLES:
		frappe.throw(_("Only Management can confirm a product withdrawal."), frappe.PermissionError)
	candidate = next((c for c in _candidates(item) if c["nextStatus"] == next_status), None)
	if not candidate:
		frappe.throw(_("This item is no longer waiting for that change. Refresh the list."), frappe.ValidationError)

	# set_value, not save(): an unrelated gap on the item (a missing HSN code, say) must not
	# block the decision. The comment keeps the record a save would have kept.
	frappe.db.set_value("Item", item, "custom_discontinuation_status", next_status)
	frappe.get_doc("Item", item).add_comment(
		"Info",
		_("Withdrawal confirmed: {0} to {1}. On display in {2} store(s), {3} box(es) sold at retail in 12 months.").format(
			candidate["statusLabel"], candidate["nextStatusLabel"], candidate["displayStores"], candidate["retailSalesBoxes"]
		),
	)

	removals = _removals(item)
	if removals:
		_notify(
			NOTIFY_DISPLAY_ROLES,
			_("{0} is now {1}: {2} display(s) to pull back").format(item, candidate["nextStatusLabel"], len(removals)),
		)
	return {"item": item, "status": next_status, "removals": removals, "alternates": _alternates(item)}


def evaluate_product_withdrawals() -> int:
	"""Daily scheduled job: tell Management how many items are waiting. Changes no status. Returns
	that number so callers and tests need not work it out again."""
	waiting = len(_candidates())
	if waiting:
		_notify({"DMS Management"}, _("Product withdrawal: {0} item(s) waiting for your confirmation").format(waiting))
	return waiting
