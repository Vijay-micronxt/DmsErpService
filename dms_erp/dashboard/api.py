"""Role-based operating dashboards — read-only aggregation over every other module.
No doctype lives here; there is nothing to store, only to compute.

Most of pacific-tileflow's dashboard.tsx is, honestly, hardcoded demo numbers (a
literal `value="7"` for "Today's Inquiries", a literal `inr(4820000)` for "Total
Sales"), not real computed KPIs — unlike the warehouse-dashboard.ts functions it
also uses, which were real from the start. Now that every other phase's real data
exists, this module computes the real thing everywhere that data actually supports
it, and stubs (clearly, at 0 or empty) only what would need data this app was never
scoped to produce — principally real accounts-receivable ledger data, which needs an
invoicing phase this 8-phase plan never included (BRD flow stops at "Dispatched").
"""

from datetime import date

import frappe
from frappe.desk.doctype.dashboard.dashboard import (
	get_permitted_cards,
	get_permitted_charts,
)
from frappe.desk.doctype.dashboard_chart.dashboard_chart import get as get_chart_data
from frappe.desk.doctype.number_card.number_card import get_percentage_difference
from frappe.desk.doctype.number_card.number_card import get_result as get_card_result
from frappe.utils import add_days

from dms_erp.auth.utils import resolve_app_roles, resolve_session_roles
from dms_erp.catalog.box_qty import qty_text, total_text
from dms_erp.finance.claims_api import claim_summary
from dms_erp.pricing.api import get_dealer_price
from dms_erp.purchase import po_api
from dms_erp.purchase.reorder_api import reorder_suggestions, sales_velocity_by_item
from dms_erp.sales.picking_api import list_all_pick_tasks
from dms_erp.warehouse.bay_api import list_all_bays
from dms_erp.warehouse.inward_api import list_all_trucks
from dms_erp.warehouse.transfer_api import list_all_transfers
from dms_erp.warehouse.utils import default_company, list_stock_lots_cached

SALES_READ_ROLES = {"DMS Sales", "DMS Management", "System Manager"}
WAREHOUSE_READ_ROLES = {"DMS Warehouse", "DMS Management", "System Manager"}
PURCHASE_READ_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}
MANAGEMENT_READ_ROLES = {"DMS Management", "System Manager"}
FINANCE_READ_ROLES = {"DMS Finance", "DMS Management", "System Manager", "Accounts User", "Accounts Manager"}


def _assert_role(allowed: set, message: str):
	if not set(frappe.get_roles(frappe.session.user)) & allowed:
		frappe.throw(message, frappe.PermissionError)


def _month_bounds():
	today = date.today()
	return today.replace(day=1), today


# ==================== Sales ====================

MISSED_DEMAND_STATUSES = {"Out of Stock", "Pre-order Required"}
ACTIONABLE_INQUIRY_STATUSES = ["Open", "Out of Stock", "Partially Available", "Pre-order Required"]


@frappe.whitelist(methods=["GET"])
def sales_dashboard():
	_assert_role(SALES_READ_ROLES, "Only Sales or Management can view the sales dashboard.")

	month_start, today = _month_bounds()

	todays_inquiries = frappe.db.count("Inquiry", {"date": today})
	# Quotation has no single "pending" status; "Open" (submitted, not yet ordered/
	# lost/expired) is the closest native proxy.
	pending_quotations = frappe.db.count("Quotation", {"status": "Open", "quotation_to": "Customer"})

	# Raw SQL rather than frappe.get_all(fields=["count(name) as count", ...]) --
	# newer Frappe versions reject a raw SQL function inside get_all/get_list's
	# fields list outright ("Use of sub-query or function is restricted"),
	# confirmed live.
	orders_this_month = frappe.db.sql(
		"""
		select count(name) as count, coalesce(sum(grand_total), 0) as value
		from `tabSales Order`
		where docstatus = 1 and transaction_date >= %s
		""",
		(month_start,),
		as_dict=True,
	)[0]

	# 12 Nov 2026 rebuild -- MISSED_DEMAND_STATUSES/ACTIONABLE_INQUIRY_STATUSES
	# are stock-availability values, which now live on each Inquiry Item row
	# (BRD D.3), not the Inquiry's own status (workflow-only since the rebuild).
	# Both queries join against the child table instead of filtering the parent
	# directly -- and both also require the parent to still be "Open": a row's
	# availability_status is set once, at creation, and never revisited, so a
	# long-since Quoted/Closed/etc. inquiry still carries its original "Out of
	# Stock" snapshot forever; without this it keeps inflating missed demand and
	# the actionable queue after it's already been resolved (same bug reorder_api.
	# _grouped_inquiry_qty's own docstring covers, caught the same way there).
	missed_demand_value = 0
	for row in frappe.db.sql(
		"""
		select ii.item, ii.qty
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where i.status = 'Open' and ii.availability_status in %(statuses)s and i.date >= %(month_start)s
		""",
		{"statuses": tuple(MISSED_DEMAND_STATUSES), "month_start": month_start},
		as_dict=True,
	):
		price = get_dealer_price(row.item)
		if price:
			missed_demand_value += row.qty * price

	trend_rows = frappe.db.sql(
		"select date, count(name) as count from `tabInquiry` where date >= %s group by date order by date",
		(add_days(today, -30),),
		as_dict=True,
	)

	actionable = frappe.db.sql(
		"""
		select i.name as id, i.dealer as dealerId, ii.item as productId, ii.qty as qty, ii.availability_status as status
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where i.status = 'Open' and (ii.availability_status in %(statuses)s or ii.availability_status = 'Open')
		order by i.creation desc
		limit 5
		""",
		{"statuses": tuple(s for s in ACTIONABLE_INQUIRY_STATUSES if s != "Open")},
		as_dict=True,
	)

	return {
		"todaysInquiries": todays_inquiries,
		"pendingQuotations": pending_quotations,
		"ordersThisMonth": {"count": orders_this_month.count, "value": orders_this_month.value},
		"missedDemandValue": missed_demand_value,
		"inquiryTrend": [{"day": str(r.date), "inquiries": r.count} for r in trend_rows],
		"actionableInquiries": actionable,
	}


# ==================== Warehouse ====================


def _damage_lots_awaiting_claim() -> int:
	damage_bays = frappe.get_all("Warehouse", filters={"custom_bay_type": "damage"}, pluck="name")
	if not damage_bays:
		return 0

	awaiting = 0
	for lot in list_stock_lots_cached():
		if lot["bayId"] not in damage_bays:
			continue
		# `claimRef` is already traced by list_stock_lots for damage/insurance-claim bays.
		if not lot["claimRef"]:
			awaiting += 1
	return awaiting


def _truck_qty_text(truck) -> str:
	"""A truck's load as boxes and pieces, split per item: the truck's own total adds the fractions
	of boxes that hold different numbers of pieces."""
	lines = [(row["item"], row["boxes"]) for row in truck.get("items") or []]
	return total_text(lines) if lines else f"{round(truck['boxes']):,} Box"


def _warehouse_alerts(bays, trucks, transfers, pick_tasks) -> list[dict]:
	alerts = []

	for bay in bays:
		if bay["status"] == "active" and bay["type"] != "blocked" and bay["occupancyPct"] >= 95:
			alerts.append(
				{
					"id": f"full-{bay['id']}",
					"title": f"{bay['code']} is at {bay['occupancyPct']}% capacity",
					"detail": f"{bay['name']} is nearly full — plan an overflow bay.",
					"priority": "High" if bay["occupancyPct"] >= 100 else "Medium",
				}
			)

	for truck in trucks:
		if truck["status"] == "Unloading":
			alerts.append(
				{
					"id": f"dock-{truck['id']}",
					"title": f"{truck['lr']} unloaded, not put away",
					"detail": f"{truck['supplier']} · {_truck_qty_text(truck)} still staged at the dock.",
					"priority": "High",
				}
			)

	buffer_bay_ids = {b["id"] for b in bays if b["type"] == "buffer"}
	buffer_lots = sum(1 for l in list_stock_lots_cached() if l["bayId"] in buffer_bay_ids)
	if buffer_lots:
		alerts.append(
			{
				"id": "buffer-aging",
				"title": f"{buffer_lots} lot(s) sitting in buffer bays",
				"detail": "Review buffer bays for transfer back to main storage.",
				"priority": "Medium",
			}
		)

	pending_picks = sum(1 for t in pick_tasks if t["status"] == "Pending")
	if pending_picks:
		alerts.append(
			{
				"id": "pending-picks",
				"title": f"{pending_picks} pick task(s) unallocated",
				"detail": "Orders waiting on bay allocation before they can be picked.",
				"priority": "High",
			}
		)

	damage_lots = _damage_lots_awaiting_claim()
	if damage_lots:
		alerts.append(
			{
				"id": "damage-unclaimed",
				"title": f"{damage_lots} damaged lot(s) pending insurance claim",
				"detail": "File a claim for stock already moved to a damage/insurance bay.",
				"priority": "Medium",
			}
		)

	if transfers:
		recent = transfers[0]
		alerts.append(
			{
				"id": f"transfer-{recent['id']}",
				"title": f"{recent['ref']} · {qty_text(recent['itemCode'], recent['qty'])} moved",
				"detail": f"{recent['transferType']} — {recent['reason']}",
				"priority": "Low",
			}
		)

	for bay in bays:
		if bay["status"] == "blocked":
			alerts.append(
				{
					"id": f"blocked-{bay['id']}",
					"title": f"{bay['code']} is blocked",
					"detail": "Release or reassign once available again.",
					"priority": "Low",
				}
			)

	order = {"High": 0, "Medium": 1, "Low": 2}
	alerts.sort(key=lambda a: order[a["priority"]])
	return alerts


@frappe.whitelist(methods=["GET"])
def warehouse_dashboard():
	_assert_role(WAREHOUSE_READ_ROLES, "Only Warehouse or Management can view the warehouse dashboard.")

	bays = list_all_bays()
	trucks = list_all_trucks()
	transfers = list_all_transfers()
	pick_tasks = list_all_pick_tasks()
	lots = list_stock_lots_cached()

	# Occupancy compares like with like: the boxes sitting in a bay against that bay's own
	# capacity, and only for bays that have one. The old numerator was every box in the
	# company (list_stock_lots includes the migrated warehouses that aren't registered bays)
	# over the capacity of the few registered bays -- it read 104% with the bays 2% full.
	sized_bays = [b for b in bays if b["capacityBoxes"]]
	total_capacity = sum(b["capacityBoxes"] for b in sized_bays)
	total_used = sum(b["occupiedBoxes"] or 0 for b in sized_bays)
	buffer_bay_ids = {b["id"] for b in bays if b["type"] == "buffer"}

	kpis = {
		"totalBays": len(bays),
		"occupancyRatePct": round(total_used / total_capacity * 100) if total_capacity else 0,
		"itemsInBuffer": sum(1 for l in lots if l["bayId"] in buffer_bay_ids),
		"pendingAllocationsToday": sum(1 for t in trucks if t["status"] != "Put-away"),
		"damageAwaitingClaim": _damage_lots_awaiting_claim(),
	}

	return {
		"kpis": kpis,
		"alerts": _warehouse_alerts(bays, trucks, transfers, pick_tasks)[:6],
		"incomingTrucksToday": [t for t in trucks if t["status"] != "Put-away"],
	}


# ==================== Purchase ====================


@frappe.whitelist(methods=["GET"])
def purchase_dashboard():
	_assert_role(PURCHASE_READ_ROLES, "Only Purchase or Management can view the purchase dashboard.")

	today = date.today()
	pending_lines = po_api.list_pending_po_lines()
	pending_po_names = {l["po"] for l in pending_lines}
	supplier_delay_po_names = {l["po"] for l in pending_lines if l["daysOverdue"] > 0}

	window_end = add_days(today, 7)
	pickup_plans_this_week = frappe.db.count(
		"Inward Truck", {"status": ["!=", "Put-away"], "eta": ["between", [today, window_end]]}
	)

	suggestions = [s for s in reorder_suggestions() if s["suggestedQty"] > 0]

	trend_rows = frappe.db.sql(
		"""
		select date_format(po.transaction_date, '%%Y-%%m') as month,
			coalesce(sum(poi.qty * poi.rate), 0) as value
		from `tabPurchase Order` po
		inner join `tabPurchase Order Item` poi on poi.parent = po.name
		where po.docstatus = 1
		group by month
		order by month desc
		limit 6
		""",
		as_dict=True,
	)

	return {
		"pendingPOs": len(pending_po_names),
		"supplierDelays": len(supplier_delay_po_names),
		"pickupPlansThisWeek": pickup_plans_this_week,
		"reorderSuggestionsCount": len(suggestions),
		"purchaseTrend": list(reversed([{"month": r.month, "value": r.value} for r in trend_rows])),
		"materialsReadyForPickup": po_api.list_materials_ready_for_pickup(),
	}


# ==================== Management ====================


@frappe.whitelist(methods=["GET"])
def management_dashboard():
	_assert_role(MANAGEMENT_READ_ROLES, "Only Management can view the management dashboard.")

	month_start, _today = _month_bounds()

	total_sales_mtd = frappe.db.sql(
		"select coalesce(sum(grand_total), 0) from `tabSales Order` where docstatus=1 and transaction_date >= %s",
		(month_start,),
	)[0][0]

	# The same measure, and the same order, as the Product Movement report this tile opens on
	# ("Fast movers"): boxes sold in the recent Retail window. The tile used to rank by all-time
	# quantity across every order, so the item it named was not the top row of the list it linked
	# to. Ties go to the lower item code, which is how the report breaks them too.
	top_moving_item = None
	velocity = sales_velocity_by_item()
	if velocity:
		from dms_erp.warehouse.utils import total_stock_for_item

		code, qty = min(velocity.items(), key=lambda kv: (-kv[1], kv[0]))
		if qty > 0:
			top_moving_item = {"itemCode": code, "unitsSold": qty, "currentStock": total_stock_for_item(code)}

	sales_by_dealer = frappe.db.sql(
		"""
		select customer as dealer, coalesce(sum(grand_total), 0) as value
		from `tabSales Order`
		where docstatus = 1
		group by customer
		order by value desc
		limit 10
		""",
		as_dict=True,
	)

	return {
		"totalSalesMtd": total_sales_mtd,
		# No invoicing/AR-ledger phase exists yet (the BRD flow this app implements
		# stops at "Dispatched") — a real receivables figure would need Sales
		# Invoice + Payment Entry data this app has never posted. Honest 0, not a
		# guess.
		"outstandingReceivables": 0,
		"claimableValue": claim_summary()["receivable"],
		"topMovingItem": top_moving_item,
		"salesByDealer": [{"dealer": r.dealer, "value": r.value} for r in sales_by_dealer],
		"alerts": _credit_exposure_alerts(),
	}


def _credit_exposure_alerts() -> list[dict]:
	"""Order value against Customer's per-company credit limit — a real, native
	figure, but an approximation of true credit risk: it's every submitted Sales
	Order's value, not actual outstanding receivables net of delivery/payment,
	since this app posts no Sales Invoice. Flag if a real AR-aging phase should
	replace this.

	Credit limit lives on the `Customer Credit Limit` child table (keyed by
	company), not a flat `Customer.credit_limit` column — ERPNext moved it there
	some versions back since a credit limit is now set per company, not
	globally. Scoped to this app's own default_company() the same way every
	other company-scoped query in this app is."""
	rows = frappe.db.sql(
		"""
		select c.name as dealer, c.customer_name as dealer_name, ccl.credit_limit as credit_limit,
			coalesce(sum(so.grand_total), 0) as order_value
		from `tabCustomer` c
		inner join `tabCustomer Credit Limit` ccl on ccl.parent = c.name and ccl.company = %(company)s
		inner join `tabSales Order` so on so.customer = c.name and so.docstatus = 1 and so.company = %(company)s
		where ccl.credit_limit > 0
		group by c.name
		having order_value > ccl.credit_limit
		""",
		{"company": default_company()},
		as_dict=True,
	)
	return [
		{
			"id": f"credit-{r.dealer}",
			"title": "Credit limit exceeded (by order value)",
			"detail": f"{r.dealer_name} — order value {r.order_value:.0f} of {r.credit_limit:.0f} limit",
			"priority": "High",
		}
		for r in rows
	]


@frappe.whitelist(methods=["GET"])
def finance_dashboard():
	"""BRD C.12.1's Finance role view: what's owed to Pacific and what Pacific owes, plus the
	"payment -> dispatch" action list. Receivables come from the general ledger
	(finance.ledger), not Sales Invoice.outstanding_amount -- migrated Tally receipts were
	mostly journals never allocated to an invoice, so per-invoice outstanding (and any
	"overdue invoice" count built on it) overstates what dealers actually owe."""
	_assert_role(FINANCE_READ_ROLES, "Only Finance or Management can view the finance dashboard.")

	from dms_erp.finance.ledger import party_balances
	from dms_erp.reports.sales_reports import advance_payment_pending_report
	from dms_erp.warehouse.utils import default_company

	company = default_company()
	dealers = frappe.get_all("Customer", filters={"disabled": 0}, pluck="name")
	balances = party_balances("Customer", dealers, company) if dealers else {}
	owing = sorted(((d, b) for d, b in balances.items() if b > 0.5), key=lambda x: -x[1])
	names = (
		{c.name: c.customer_name for c in frappe.get_all("Customer", filters={"name": ["in", [d for d, _b in owing[:10]]]}, fields=["name", "customer_name"])}
		if owing
		else {}
	)

	advance_rows = advance_payment_pending_report()["rows"]

	unloading = frappe.db.sql(
		"""
		select count(*) as n, coalesce(sum(t.boxes * c.rate_per_box), 0) as amount
		from `tabUnloading Charge` c inner join `tabInward Truck` t on t.name = c.inward_truck
		where c.status != 'Paid'
		""",
		as_dict=True,
	)[0]
	labour = frappe.db.sql(
		"""
		select count(*) as n, coalesce(sum(amount_due - coalesce(amount_paid, 0)), 0) as amount
		from `tabLabour Attendance And Payment` where status != 'Paid'
		""",
		as_dict=True,
	)[0]
	claims = claim_summary()

	return {
		"receivables": {
			"total": round(sum(b for _d, b in owing), 2),
			"dealerCount": len(owing),
			"topDealers": [{"dealer": d, "dealerName": names.get(d, d), "balance": round(b, 2)} for d, b in owing[:10]],
		},
		"advancePending": {
			"count": len(advance_rows),
			"value": round(sum(r.get("orderValue") or 0 for r in advance_rows), 2),
			"orders": advance_rows[:10],
		},
		"claimsReceivable": claims["receivable"],
		"unloadingUnpaid": {"count": unloading.n, "amount": float(unloading.amount)},
		"labourDue": {"count": labour.n, "amount": float(labour.amount)},
	}


# ==================== Role-agnostic entry point ====================

# One native ERPNext `Dashboard` doc per role, named after that role's own DMS Role doc (e.g. the
# "sales" role's Dashboard is named "DMS Sales", same as the Role that gates sales_dashboard() --
# not an arbitrary separate naming scheme), populated by a System Manager via the desk UI
# (Dashboard List > New, then add Number Card / Dashboard Chart widgets there) -- not code. An
# unconfigured or missing Dashboard just returns an empty widgets list below rather than erroring,
# so this ships ahead of that setup being done.
_DASHBOARD_DOC_BY_ROLE = {
	"management": "DMS Management",
	"finance": "DMS Finance",
	"purchase": "DMS Purchase",
	"warehouse": "DMS Warehouse",
	"sales": "DMS Sales",
}


def _resolve_dashboard_roles(user_roles) -> list[str]:
	# Reuses auth.utils.resolve_app_roles -- the exact same list, in the same
	# highest-privilege-first order, that login's own `user.app_roles` is computed
	# from, so a user holding multiple DMS roles (e.g. DMS Management + DMS Sales)
	# gets a dashboard for every one of them, not just the highest-priority one.
	# That function only knows the four DMS roles, though, so the System Manager
	# "admin escape hatch" login already documents (an account with no DMS role at
	# all) would otherwise get turned away here -- every individual dashboard
	# function already grants System Manager its own access, so route that case to
	# the highest tier (management) instead of throwing.
	app_roles = resolve_app_roles(user_roles)
	if app_roles:
		return app_roles
	if "System Manager" in set(user_roles):
		return ["management"]
	return resolve_session_roles(user_roles)


def _number_card_widget(card_link) -> dict | None:
	"""card_link is a Number Card Link row from Dashboard.cards, already permission-filtered by
	get_permitted_cards. Value/trend come from the same functions the desk UI's own dashboard
	view calls -- number_card.get_result / get_percentage_difference -- so a card renders here
	exactly as it would in ERPNext itself."""
	card = frappe.get_cached_doc("Number Card", card_link.card)
	filters = card.filters_json
	try:
		value = get_card_result(card, filters)
	except Exception:
		frappe.log_error(title=f"Dashboard number card '{card.name}' failed to compute")
		return None
	trend = None
	if card.show_percentage_stats:
		try:
			trend = get_percentage_difference(card, filters, value)
		except Exception:
			frappe.log_error(title=f"Dashboard number card '{card.name}' trend failed to compute")
	return {
		"type": "number_card",
		"name": card.name,
		"label": card.label,
		"value": value,
		"color": card.color,
		"trend": trend,
	}


def _chart_widget(chart_link) -> dict | None:
	"""chart_link is a Dashboard Chart Link row from Dashboard.charts, already permission-filtered
	by get_permitted_charts. `chart.type` is the *visual* shape (Line/Bar/Percentage/Pie/Donut/
	Heatmap) -- distinct from `chart.chart_type`, which is the aggregation (Count/Sum/Average/
	Group By/Report). Data is {"labels", "datasets"} for every shape except Heatmap ({"labels": [],
	"dataPoints": {...}}); a Group By chart with no matching data yet returns None."""
	chart = frappe.get_cached_doc("Dashboard Chart", chart_link.chart)
	try:
		data = get_chart_data(chart_name=chart.name)
	except Exception:
		frappe.log_error(title=f"Dashboard chart '{chart.name}' failed to compute")
		return None
	if data is None:
		return None
	return {
		"type": "chart",
		"name": chart.name,
		"label": chart.chart_name,
		"chart_type": chart.type.lower(),
		"color": chart.color,
		**data,
	}


def _widgets_for_dashboard(dashboard_name: str) -> list[dict]:
	if not frappe.db.exists("Dashboard", dashboard_name):
		return []
	widgets = [
		widget for card_link in get_permitted_cards(dashboard_name) if (widget := _number_card_widget(card_link))
	]
	widgets += [
		widget for chart_link in get_permitted_charts(dashboard_name) if (widget := _chart_widget(chart_link))
	]
	return widgets


@frappe.whitelist(methods=["GET"])
def get_dashboard():
	"""One stable entry point instead of the frontend needing to know which of
	sales_dashboard/purchase_dashboard/warehouse_dashboard/management_dashboard to call for a given
	user. Resolves every DMS role the caller holds (highest-privilege first -- see
	_resolve_dashboard_roles), then for each one reads that role's ERPNext-native `Dashboard` doc
	(_DASHBOARD_DOC_BY_ROLE) and returns its Number Card / Dashboard Chart widgets -- whatever an
	admin configured in the desk UI, permission-checked per widget by Frappe's own
	get_permitted_cards/get_permitted_charts (a widget scoped to a doctype/report the caller can't
	read is silently dropped, not surfaced as an error).

	A user holding only one DMS role gets back a single-entry list -- there's one response shape
	for every caller, not a special case for "just one role". A user holding several (e.g. DMS
	Management + DMS Sales) gets one entry per role, so the frontend can render a section for each
	instead of only ever showing the highest-priority one.

	Unlike the four hand-written aggregation functions above -- each a fixed response shape the
	frontend has a matching TS interface for -- this endpoint's shape is generic ({"dashboards":
	[{"role", "widgets": [...]}, ...]}) and its *content* lives entirely in ERPNext config: adding,
	removing, or reordering a KPI card or chart for a role needs no code change and no deploy, only
	editing that role's Dashboard doc. A role whose Dashboard doc doesn't exist yet (or isn't named
	to match _DASHBOARD_DOC_BY_ROLE) simply gets back an empty widgets list for that entry, not an
	error."""
	roles = _resolve_dashboard_roles(frappe.get_roles(frappe.session.user))
	if not roles:
		frappe.throw("No dashboard available for your role.", frappe.PermissionError)
	return {
		"dashboards": [
			{"role": role, "widgets": _widgets_for_dashboard(_DASHBOARD_DOC_BY_ROLE[role])}
			for role in roles
		]
	}
