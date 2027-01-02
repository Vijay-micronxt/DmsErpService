"""Reorder-suggestion engine (BRD §12.3): current stock, missed retail demand, open
retail inquiries, and six months of retail sales velocity.

Phase 9's checklist reconciliation flagged `missedDemandQty`, `pendingInquiryQty` and
`recentRetailSalesQty` as honest zero placeholders — Phase 5 (Inquiries/Orders) data
didn't exist yet when Phase 4 wrote this module. It exists now, so all three are wired
to real queries:

- `pendingInquiryQty` sums `Inquiry.qty` across the still-open statuses of Inquiry's
  10-state lifecycle (Open / Available / Partially Available / Quoted) — demand
  actively in the pipeline, not yet an Order and not yet dropped.
- `missedDemandQty` sums `Inquiry.qty` for Out of Stock / Pre-order Required —
  demand a dealer actually raised that current stock could not satisfy, a stronger
  reorder signal than a still-open inquiry.
- `recentRetailSalesQty` sums submitted Sales Order Item qty over the trailing
  `SALES_VELOCITY_WINDOW_DAYS`, converted to a daily rate and projected across the
  item's own `lead_time_days` (native Item field, already surfaced as `leadTimeDays`
  in Phase 2's catalog API) — the classic reorder-point "expected demand during lead
  time" term, added on top of the flat `SAFETY_STOCK_BOXES` floor rather than
  replacing it. Retail/sub-dealer channel only, per BRD §12.1 — bulk/project orders
  are excluded. Before Phase 15 added `Sales Order.custom_order_channel`, this
  module already claimed to be retail-only in this docstring, but nothing actually
  tagged an order as bulk, so nothing was really being excluded; the filter below is
  what makes that claim true.

Phase 13 adds `openPurchaseOrderQty`/`openPurchaseOrders`: suggestions have no
suggestion-id of their own to tag a PO against (a suggestion is a live per-item
computation, not a stored row), so "already ordered" instead means "is there an
open PO for this item, still pending receipt" — netted straight out of `raw_need`
so a fully-covered item's `suggestedQty` drops to 0 without a separate "covered"
flag to keep in sync.
"""

import math

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, getdate, sbool, today

from dms_erp.catalog.box_qty import qty_text
from dms_erp.catalog.utils import is_reorderable, status_label
from dms_erp.sales.order_channel import retail_demand_channels

SALES_VELOCITY_WINDOW_DAYS = 180
DEFAULT_TARGET_STOCK_MONTHS = 3

PENDING_INQUIRY_STATUSES = ["Available", "Partially Available", "Quoted"]
MISSED_DEMAND_STATUSES = ["Out of Stock", "Pre-order Required"]

URGENCY_STYLES_ORDER = ["Critical", "High", "Watch", "Healthy"]

REORDER_REVIEW_NOTIFY_ROLES = ["DMS Purchase", "DMS Management"]


# 12 Nov 2026 rebuild (BRD D.3) -- Inquiry.status is workflow-only now
# (Open/Quoted/Converted to Order/Rejected/Mapped to PO/Closed); per-item stock
# availability (Available/Partially Available/Out of Stock/Pre-order Required)
# moved to each row's own Inquiry Item.availability_status. PENDING_INQUIRY_STATUSES/
# MISSED_DEMAND_STATUSES each mix both kinds in one list, same as they always
# have -- _grouped_inquiry_qty classifies which of the two a given status value
# is and matches it against the right column, OR'd together, rather than
# needing every call site rewritten. "Open" is deliberately NOT one of the
# workflow values either list ever names any more: every still-pending Inquiry
# has parent status "Open" regardless of its own items' real stock state now
# (that split is the whole point of the rebuild), so matching plain "Open" as
# a workflow criterion here would catch Out of Stock/Pre-order Required rows
# too and inflate PENDING_INQUIRY_STATUSES with qty that belongs exclusively to
# MISSED_DEMAND_STATUSES -- a real bug caught by test_reorder.py's own
# pending-vs-missed assertions after the rebuild landed.
_WORKFLOW_STATUSES = {"Open", "Quoted", "Converted to Order", "Rejected", "Mapped to PO", "Closed"}


def _grouped_inquiry_qty(statuses: list[str]) -> dict[str, float]:
	# Raw SQL rather than frappe.get_all(fields=["sum(qty) as qty"]) -- newer
	# Frappe versions reject a raw SQL function inside get_all/get_list's
	# fields list outright ("Use of sub-query or function is restricted"),
	# confirmed live. Matches _grouped_recent_sales_qty just below, which
	# already used raw SQL for the same reason.
	workflow = [s for s in statuses if s in _WORKFLOW_STATUSES]
	availability = [s for s in statuses if s not in _WORKFLOW_STATUSES]
	conditions = []
	params: dict = {}
	if workflow:
		conditions.append("i.status in %(workflow)s")
		params["workflow"] = tuple(workflow)
	if availability:
		# availability_status is set once, at creation, and never revisited --
		# it's a historical record of what the stock situation looked like then,
		# not a live signal. Once the parent Inquiry itself has moved past "Open"
		# (Quoted/Converted to Order/Rejected/Mapped to PO/Closed), that original
		# stock snapshot no longer represents a real, unresolved gap, so it must
		# also still be "Open" to count here -- otherwise a long-since-closed or
		# -quoted inquiry's qty keeps inflating pending/missed demand forever. A
		# real bug caught by test_reorder.py's own assertions once an inquiry in
		# this test started outliving its "Out of Stock" snapshot.
		conditions.append("(i.status = 'Open' and ii.availability_status in %(availability)s)")
		params["availability"] = tuple(availability)
	if not conditions:
		return {}
	rows = frappe.db.sql(
		f"""
		select ii.item, sum(ii.qty) as qty
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where ii.item is not null and ({" or ".join(conditions)})
		group by ii.item
		""",
		params,
		as_dict=True,
	)
	return {r.item: r.qty for r in rows}


def _grouped_recent_sales_qty() -> dict[str, float]:
	since = add_days(today(), -SALES_VELOCITY_WINDOW_DAYS)
	rows = frappe.db.sql(
		"""
		select soi.item_code as item, sum(soi.qty) as qty
		from `tabSales Order Item` soi
		inner join `tabSales Order` so on so.name = soi.parent
		where so.docstatus = 1 and so.transaction_date >= %s and so.custom_order_channel in %s
		group by soi.item_code
		""",
		# Channels flagged "Counts as retail demand" -- not the word "Retail", so a channel added
		# later behaves as its flag says.
		(since, retail_demand_channels()),
		as_dict=True,
	)
	return {r.item: r.qty for r in rows}


def sales_velocity_by_item() -> dict[str, float]:
	"""Public wrapper over the same trailing-`SALES_VELOCITY_WINDOW_DAYS`, Retail-only
	sales query `_grouped_recent_sales_qty` uses internally — shared with Phase 17's
	Fast/Slow-Moving Product Report so both read the same signal instead of two
	copies of the same query drifting apart."""
	return _grouped_recent_sales_qty()


def _grouped_open_purchase_orders() -> dict[str, list[dict]]:
	"""Per item, every submitted PO line not yet fully received — docstatus=1 already
	excludes Cancelled; Completed/Closed are excluded explicitly since those are done,
	not open. BRD C.3.3 -- a drop-ship PO's material ships straight to the end
	customer and never lands in this app's own warehouse stock, so it is never
	real reorder-reducing supply and must be excluded here too."""
	rows = frappe.db.sql(
		"""
		select poi.item_code as item, po.name as po, (poi.qty - coalesce(poi.received_qty, 0)) as pending_qty,
			coalesce(poi.schedule_date, po.schedule_date) as due_date
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where po.docstatus = 1 and po.status not in ('Completed', 'Closed')
			and ifnull(po.custom_drop_ship_sales_order, '') = ''
		""",
		as_dict=True,
	)
	grouped: dict[str, list[dict]] = {}
	for row in rows:
		if row.pending_qty <= 0:
			continue
		grouped.setdefault(row.item, []).append({"po": row.po, "pendingQty": row.pending_qty, "dueDate": row.due_date})
	return grouped


def _draft_purchase_orders() -> dict[str, str]:
	"""Per item, the newest draft PO it is already on -- the one to review instead of raising another."""
	rows = frappe.db.sql(
		"""
		select poi.item_code as item, po.name as po
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where po.docstatus = 0 and ifnull(po.custom_drop_ship_sales_order, '') = ''
		order by po.creation asc
		""",
		as_dict=True,
	)
	return {r.item: r.po for r in rows}


def _grouped_reserved_qty() -> dict[str, float]:
	"""BRD C.4.1's "reserved" -- boxes on submitted Sales Orders that haven't left the
	warehouse yet. Same definition sales.reservation uses for its reminders (an order holds
	stock until Dispatched / Delivered / Cancelled), so the two never disagree. Not
	ERPNext's Bin.reserved_qty: that only comes down on a Delivery Note, which this app
	doesn't post (BRD C.3.1), so it would keep growing and over-order. All channels count:
	a bulk order holds stock just the same, even though only retail drives the target."""
	from dms_erp.sales.reservation import CLOSED_STAGES

	rows = frappe.db.sql(
		"""
		select soi.item_code as item, sum(soi.stock_qty) as qty
		from `tabSales Order Item` soi
		inner join `tabSales Order` so on so.name = soi.parent
		where so.docstatus = 1 and coalesce(so.custom_fulfillment_stage, '') not in %s
			and ifnull(soi.delivered_by_supplier, 0) = 0
		group by soi.item_code
		""",
		(tuple(CLOSED_STAGES),),
		as_dict=True,
	)
	return {r.item: float(r.qty or 0) for r in rows}


def _last_purchase_dates() -> dict[str, str]:
	"""BRD C.4.1 review column "last purchase date": the newest submitted PO per item."""
	rows = frappe.db.sql(
		"""
		select poi.item_code as item, max(po.transaction_date) as last_date
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where po.docstatus = 1
		group by poi.item_code
		""",
		as_dict=True,
	)
	return {r.item: r.last_date for r in rows}


# Above this many codes, a batched helper reads the whole table instead of sending the codes back as
# an IN list (reorder_suggestions asks about every item on the site).
_WHOLE_MASTER = 500


def _bulk_stock_for_items(item_codes: list[str]) -> dict[str, float]:
	"""Same figure as total_stock_for_item, for every item in one query -- calling
	that per item (one Bin query each) is the dominant cost of reorder_suggestions
	across the full item master (used by the Purchase dashboard and reorder report)."""
	if not item_codes:
		return {}
	if len(item_codes) > _WHOLE_MASTER:
		# Asked for (nearly) every item: an IN list of thousands of codes only slows the query down
		# and filters nothing. Same figures; extra keys dropped so the result is exactly as before.
		wanted = set(item_codes)
		rows = frappe.db.sql("select item_code, sum(actual_qty) as qty from `tabBin` group by item_code", as_dict=True)
		return {r.item_code: float(r.qty or 0) for r in rows if r.item_code in wanted}
	rows = frappe.db.sql(
		"select item_code, sum(actual_qty) as qty from `tabBin` where item_code in %(items)s group by item_code",
		{"items": item_codes},
		as_dict=True,
	)
	return {r.item_code: float(r.qty or 0) for r in rows}


def _bulk_resolve_moq(item_codes: list[str], default_supplier_by_item: dict[str, str | None]) -> dict[str, int]:
	"""Same Item -> Supplier -> Company resolution as purchase.utils.resolve_moq
	(kind="stock"), batched -- resolve_moq's own frappe.db.get_single_value call on
	DMS Purchase Settings isn't Redis-cached, so calling it once per item (most items
	have neither an item- nor supplier-level MOQ, so every one of them falls through
	to that query) was a real, uncached database round trip per item."""
	item_filters = {"name": ["in", item_codes]} if len(item_codes) <= _WHOLE_MASTER else {}
	items = {i.name: i.custom_moq for i in frappe.get_all("Item", filters=item_filters, fields=["name", "custom_moq"])}
	suppliers = {s for s in default_supplier_by_item.values() if s}
	supplier_moq = (
		{s.name: s.custom_moq for s in frappe.get_all("Supplier", filters={"name": ["in", list(suppliers)]}, fields=["name", "custom_moq"])}
		if suppliers
		else {}
	)
	default_moq = frappe.db.get_single_value("DMS Purchase Settings", "default_moq") or 0
	result = {}
	for code in item_codes:
		item_moq = items.get(code)
		supplier = default_supplier_by_item.get(code)
		result[code] = item_moq or (supplier_moq.get(supplier) if supplier else None) or default_moq
	return result


def _bulk_default_supplier(item_codes: list[str]) -> dict[str, str | None]:
	"""Same resolution as catalog.utils.item_default_supplier (own supplier, else the
	Series' supplier), batched -- called twice per item in reorder_suggestions, so a
	per-item get_cached_value round trip there means two cache hits per item for
	every item in the master, not one real query; this makes it one query each way."""
	wanted = set(item_codes)
	items = frappe.get_all(
		"Item",
		filters={"name": ["in", item_codes]} if len(item_codes) <= _WHOLE_MASTER else {},
		fields=["name", "custom_default_supplier", "custom_series_ref"],
	)
	items = [i for i in items if i.name in wanted]
	series_refs = {i.custom_series_ref for i in items if not i.custom_default_supplier and i.custom_series_ref}
	supplier_by_series = (
		{s.name: s.supplier for s in frappe.get_all("Product Series", filters={"name": ["in", list(series_refs)]}, fields=["name", "supplier"])}
		if series_refs
		else {}
	)
	return {
		i.name: i.custom_default_supplier or (supplier_by_series.get(i.custom_series_ref) if i.custom_series_ref else None)
		for i in items
	}


@frappe.whitelist(methods=["GET"])
def reorder_suggestions(include_healthy: bool | int | str = True):
	"""Every item with its reorder suggestion. `include_healthy=0` leaves out the Healthy rows --
	on a migrated catalog that is ~98% of them (4,242 of 4,340), none with a suggested quantity, and
	they were ~2.5 MB of JSON on every visit to Purchase Requirements. Defaults to True so every other
	caller (reports, dashboard, reorder plans) gets exactly what it always did."""
	include_healthy = sbool(include_healthy)
	items = frappe.get_all(
		"Item", fields=["name", "custom_discontinuation_status", "lead_time_days", "custom_moq", "custom_reorder_frequency"]
	)
	item_codes = [i.name for i in items]
	missed_by_item = _grouped_inquiry_qty(MISSED_DEMAND_STATUSES)
	pending_by_item = _grouped_inquiry_qty(PENDING_INQUIRY_STATUSES)
	sales_by_item = _grouped_recent_sales_qty()
	open_po_by_item = _grouped_open_purchase_orders()
	reserved_by_item = _grouped_reserved_qty()
	last_purchase_by_item = _last_purchase_dates()
	stock_by_item = _bulk_stock_for_items(item_codes)
	default_supplier_by_item = _bulk_default_supplier(item_codes)
	moq_by_item = _bulk_resolve_moq(item_codes, default_supplier_by_item)
	target_stock_months = (
		frappe.db.get_single_value("DMS Purchase Settings", "target_stock_months") or DEFAULT_TARGET_STOCK_MONTHS
	)

	suggestions = [
		_suggestion_for(
			item,
			stock_by_item.get(item.name, 0),
			missed_by_item.get(item.name, 0),
			pending_by_item.get(item.name, 0),
			sales_by_item.get(item.name, 0),
			open_po_by_item.get(item.name, []),
			moq_by_item.get(item.name, 0),
			target_stock_months,
			default_supplier_by_item.get(item.name),
			reserved_by_item.get(item.name, 0),
			last_purchase_by_item.get(item.name),
		)
		for item in items
	]
	drafts = _draft_purchase_orders()
	# Imported here: requirement_api uses po_api, which would make this a circular import above.
	from dms_erp.purchase.requirement_api import open_requirements_by_item

	requirements = open_requirements_by_item()
	for suggestion in suggestions:
		suggestion["draftPurchaseOrder"] = drafts.get(suggestion["productId"])
		suggestion["openRequirement"] = requirements.get(suggestion["productId"])
	if not include_healthy:
		suggestions = [s for s in suggestions if s["urgency"] != "Healthy"]
	rank = {u: i for i, u in enumerate(URGENCY_STYLES_ORDER)}
	suggestions.sort(key=lambda s: rank[s["urgency"]])
	return suggestions


def _suggestion_for(
	item,
	current_stock: float,
	missed_demand_qty: float,
	pending_inquiry_qty: float,
	recent_retail_sales_qty: float,
	open_purchase_orders: list[dict],
	moq: float = 0,
	target_stock_months: float = DEFAULT_TARGET_STOCK_MONTHS,
	default_supplier: str | None = None,
	reserved_qty: float = 0,
	last_purchase_date=None,
) -> dict:
	status = item.custom_discontinuation_status or "Active"
	non_reorderable = not is_reorderable(status)

	daily_velocity = recent_retail_sales_qty / SALES_VELOCITY_WINDOW_DAYS
	lead_time_demand_qty = round(daily_velocity * (item.lead_time_days or 0))
	open_po_qty = sum(po["pendingQty"] for po in open_purchase_orders)
	# A late order still counts as supply in the formula below (BRD C.4.1 nets every open PO), so an item
	# whose only cover is weeks overdue reads as fully covered. These figures do not change the quantity;
	# they let the screen say that some of the cover has not arrived when it was due. The line's own date
	# is used when set, since a single PO can carry lines due on different days.
	overdue_pos = [po for po in open_purchase_orders if po.get("dueDate") and getdate(po["dueDate"]) < getdate(today())]
	overdue_qty = sum(po["pendingQty"] for po in overdue_pos)
	oldest_due = min((getdate(po["dueDate"]) for po in overdue_pos), default=None)
	days_overdue = date_diff(today(), oldest_due) if oldest_due else 0

	# BRD C.4.1 -- "targets a configurable stock level (~ three months mandatory)":
	# average MONTHLY retail sales (the window is SALES_VELOCITY_WINDOW_DAYS days,
	# i.e. SALES_VELOCITY_WINDOW_DAYS/30 months) x the configured number of months.
	# Replaces the old flat SAFETY_STOCK_BOXES constant, which was the same 100 for
	# every item regardless of how fast or slow it actually sells.
	avg_monthly_sales = recent_retail_sales_qty / (SALES_VELOCITY_WINDOW_DAYS / 30)
	target_stock_qty = round(avg_monthly_sales * target_stock_months)

	reasons = []
	if missed_demand_qty > 0:
		reasons.append(f"{qty_text(item.name, missed_demand_qty)} of missed/constrained retail demand")
	if pending_inquiry_qty > 0:
		reasons.append(f"{qty_text(item.name, pending_inquiry_qty)} in open retail inquiries")
	if lead_time_demand_qty > 0:
		reasons.append(
			f"~{qty_text(item.name, lead_time_demand_qty)} of expected demand across a {item.lead_time_days}-day lead time "
			f"({qty_text(item.name, recent_retail_sales_qty)} sold in the last {SALES_VELOCITY_WINDOW_DAYS} days)"
		)
	# BRD C.4.1's own formula: Net available = Current stock - Reserved + In-transit.
	# In-transit is the open-PO quantity still to be received (see this module's docstring).
	free_stock = current_stock - reserved_qty
	net_available = free_stock + open_po_qty

	if current_stock == 0:
		reasons.append("Zero stock on hand")
	elif free_stock < target_stock_qty:
		reasons.append(f"Below the {qty_text(item.name, target_stock_qty)} target ({target_stock_months} months of avg sales)")
	if reserved_qty > 0:
		reasons.append(f"{qty_text(item.name, reserved_qty)} reserved for open orders")
	if open_po_qty > 0:
		reasons.append(f"{qty_text(item.name, open_po_qty)} already on order across {len(open_purchase_orders)} open PO(s)")
	if overdue_qty > 0:
		reasons.append(
			f"{qty_text(item.name, overdue_qty)} of that is overdue (oldest due {oldest_due}, {days_overdue} day(s) late)"
		)

	raw_need = missed_demand_qty + pending_inquiry_qty + lead_time_demand_qty + target_stock_qty - net_available
	# BRD C.4.1 -- round UP to the nearest 5 boxes, never down (a shortfall rounded
	# down would under-order). round() rounds to nearest, which silently under-orders
	# half the time (e.g. 65.1 -> 65 instead of 70) -- a real, previously-confirmed bug.
	suggested_qty = 0 if non_reorderable else max(0, math.ceil(raw_need / 5) * 5)
	if suggested_qty and moq and suggested_qty < moq:
		suggested_qty = moq
		reasons.append(f"Raised to the {moq}-box MOQ")

	urgency = "Healthy"
	if not non_reorderable:
		if current_stock == 0 and missed_demand_qty > 0:
			urgency = "Critical"
		elif suggested_qty > 0 and missed_demand_qty > 0:
			urgency = "High"
		elif suggested_qty > 0:
			urgency = "Watch"
	if non_reorderable and missed_demand_qty > 0:
		reasons.append(f"{status_label(status)} — demand exists but not reorderable")

	return {
		"productId": item.name,
		# BRD D.2 -- who a raised PO would default to; see catalog.utils.item_default_supplier.
		# None here means Purchase must pick one by hand when acting on this suggestion.
		"defaultSupplier": default_supplier,
		"currentStock": current_stock,
		# BRD C.4.1 review columns.
		"reservedQty": reserved_qty,
		"inTransitQty": open_po_qty,
		"availableQty": net_available,
		"avgMonthlySales": round(avg_monthly_sales, 1),
		"leadTimeDays": item.lead_time_days or 0,
		# BRD C.4.1 "item-level reorder frequency" -- planning context only; the BRD gives it
		# no part in the quantity formula, so it doesn't change suggestedQty.
		"reorderFrequency": item.get("custom_reorder_frequency") or None,
		"lastPurchaseDate": last_purchase_date,
		"status": status,
		"statusLabel": status_label(status),
		"missedDemandQty": missed_demand_qty,
		"pendingInquiryQty": pending_inquiry_qty,
		"recentRetailSalesQty": recent_retail_sales_qty,
		"openPurchaseOrderQty": open_po_qty,
		"openPurchaseOrders": open_purchase_orders,
		"overdueQty": overdue_qty,
		"oldestDueDate": oldest_due,
		"daysOverdue": days_overdue,
		"moq": moq or 0,
		"suggestedQty": suggested_qty,
		"urgency": urgency,
		"reasons": reasons,
		"nonReorderable": non_reorderable,
	}


def _users_with_any_role(roles: list[str]) -> list[str]:
	rows = frappe.get_all(
		"Has Role",
		filters={"role": ["in", roles], "parenttype": "User"},
		pluck="parent",
		distinct=True,
	)
	if not rows:
		return []
	return frappe.get_all("User", filters={"name": ["in", rows], "enabled": 1}, pluck="name")


def notify_reorder_review(suggestions: list[dict] | None = None) -> int:
	"""Daily digest (BRD C.4.1): "when the scheduled job generates a draft reorder
	plan, the responsible members are notified to review it." Actually persists
	that draft (reorder_plan_api.generate_reorder_plan) and names it in the
	notification, rather than just restating the live suggestion count. Returns
	the number of users notified, so callers (and tests) don't have to re-query
	Notification Log to check it ran. `suggestions` is accepted so tests/callers
	who already computed them once don't pay for a second reorder_suggestions()
	run; the daily scheduler hook always passes None and lets this compute them
	itself."""
	if suggestions is None:
		suggestions = reorder_suggestions()

	pending = [s for s in suggestions if s["suggestedQty"] > 0]
	if not pending:
		return 0

	users = _users_with_any_role(REORDER_REVIEW_NOTIFY_ROLES)
	if not users:
		return 0

	from dms_erp.purchase.reorder_plan_api import generate_reorder_plan

	plan = generate_reorder_plan(suggestions)

	subject = _("Reorder Plan {0}: {1} item(s) need review").format(plan["id"], len(pending))
	for user in users:
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"subject": subject,
			}
		).insert(ignore_permissions=True)
	return len(users)
