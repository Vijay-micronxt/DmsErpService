"""Draft purchase orders for the reorder suggestions that can't wait (Critical and High), so Purchase
only has to check one and submit it.

Drafts only: nothing is ordered until someone submits, and reorder_api counts submitted orders as
in transit, so a draft never hides the shortage it was raised for.

One draft per supplier: an item turning urgent is added to that supplier's open reorder draft, so a
factory short of twenty styles gets one order and not twenty. An item already on any draft purchase
order is left alone, including one a user typed themselves; items are only ever added, and a line
already on a draft is never rewritten because someone may have edited it. Only drafts this module made
are added to -- an order somebody is typing for the same supplier is theirs.

Purchase Requirements can also put a chosen set of one supplier's items on that draft
(combine_reorder_draft), moving any that sit on its other reorder drafts.

A shortage is drafted once. The job runs every few minutes, so that an item turning Critical or High
(from an inquiry, an order, a stock movement or the Tally sync alike -- hence a schedule rather than
a hook on each) is picked up promptly; without a memory of what it has drafted, a deleted draft would
be back minutes later. Item.custom_reorder_drafted is that memory, and is cleared once the item no
longer needs an urgent order, so its next shortage is drafted afresh.
"""

import frappe
from frappe import _
from frappe.utils import add_days, getdate, today

from dms_erp.purchase import po_api
from dms_erp.purchase.rates import fill_missing_rates
from dms_erp.purchase.reorder_api import reorder_suggestions

DRAFT_URGENCIES = ("Critical", "High")
# A starting point the reviewer can change on the draft.
READY_IN_DAYS = 10
# Also how drafts made before custom_reorder_draft existed are recognised.
REMARKS_PREFIX = "Reorder suggestion:"


def _needs_draft(suggestion: dict) -> bool:
	return suggestion["urgency"] in DRAFT_URGENCIES and suggestion["suggestedQty"] > 0


def _remember(item: str, drafted: int):
	# Bookkeeping, not an edit to the item: leave its modified date (and what syncs off it) alone.
	frappe.db.set_value("Item", item, "custom_reorder_drafted", drafted, update_modified=False)


def _last_supplier(item: str) -> str | None:
	rows = frappe.db.sql(
		"""
		select po.supplier
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where po.docstatus = 1 and poi.item_code = %s
		order by po.transaction_date desc, po.creation desc
		limit 1
		""",
		item,
	)
	return rows[0][0] if rows else None


def _is_reorder_draft(po) -> bool:
	"""A draft this module may add to or take from. Pure."""
	if po.docstatus or po.amended_from or po.custom_drop_ship_sales_order:
		return False
	if po.custom_source_inquiry or po.custom_vendor_enquiry or po.custom_reorder_plan:
		return False
	return bool(po.custom_reorder_draft) or (po.custom_remarks or "").startswith(REMARKS_PREFIX)


def _reorder_drafts_of(supplier: str) -> list[str]:
	"""The supplier's open reorder drafts, the one with most items first, then the oldest."""
	rows = frappe.get_all(
		"Purchase Order",
		filters={"supplier": supplier, "docstatus": 0},
		fields=[
			"name",
			"docstatus",
			"amended_from",
			"creation",
			"custom_remarks",
			"custom_reorder_draft",
			"custom_drop_ship_sales_order",
			"custom_source_inquiry",
			"custom_vendor_enquiry",
			"custom_reorder_plan",
		],
		order_by="creation asc",
	)
	names = [r.name for r in rows if _is_reorder_draft(r)]
	return sorted(names, key=lambda name: -frappe.db.count("Purchase Order Item", {"parent": name}))


def _line(item: str, qty: float, ready_date=None, supplier: str | None = None) -> dict:
	line = po_api._po_lines([{"item": item, "ordered_qty": qty}], ready_date or add_days(today(), READY_IN_DAYS))[0]
	if supplier:
		fill_missing_rates([line], supplier)
	# ERPNext takes the earliest of all rows' dates, and the rows already saved hold dates, not text.
	line["schedule_date"] = getdate(line["schedule_date"])
	return line


def _save(doc):
	# Rebuilt from the new total; the saved one still adds up to the old amount.
	doc.set("payment_schedule", [])
	# The caller's role is already checked; without this ERPNext asks for rights on the supplier's address.
	doc.flags.ignore_permissions = True
	doc.run_method("set_missing_values")
	doc.run_method("calculate_taxes_and_totals")
	doc.save(ignore_permissions=True)


def _new_draft(supplier: str, lines: list[dict]) -> str:
	name = po_api.create_purchase_order(
		lines=lines,
		supplier=supplier,
		expected_ready_date=add_days(today(), READY_IN_DAYS),
		remarks=f"{REMARKS_PREFIX} items running short.",
		submit=False,
		raise_requirement=True,
	)["id"]
	frappe.db.set_value("Purchase Order", name, "custom_reorder_draft", 1, update_modified=False)
	return name


def _ensure_draft(suggestion: dict) -> str | None:
	"""The draft order for one suggestion, adding the item to its supplier's reorder draft (or starting
	one) if due. None when the suggestion isn't urgent, needs nothing, or has no supplier to address the
	order to (an order can't be saved without one)."""
	if suggestion["draftPurchaseOrder"]:
		return suggestion["draftPurchaseOrder"]
	if not _needs_draft(suggestion):
		return None
	item = suggestion["productId"]
	supplier = suggestion["defaultSupplier"] or _last_supplier(item)
	if not supplier:
		return None
	open_drafts = _reorder_drafts_of(supplier)
	if open_drafts:
		name = open_drafts[0]
		doc = frappe.get_doc("Purchase Order", name)
		doc.append("items", _line(item, suggestion["suggestedQty"], supplier=supplier))
		_save(doc)
	else:
		name = _new_draft(supplier, [{"item": item, "ordered_qty": suggestion["suggestedQty"]}])
	_remember(item, 1)
	return name


@frappe.whitelist(methods=["POST"])
def combine_reorder_draft(items: list[str] | str):
	"""Puts the chosen items, all of one supplier, on one draft purchase order and returns it.

	An item already on one of that supplier's reorder drafts is moved with the quantity (and rate) it has
	there, since someone may have edited it, and a draft left empty is deleted: two drafts for one
	shortage is how goods get ordered twice. An item on any other draft stops the whole request."""
	po_api._assert_can_manage_purchase()
	items = frappe.parse_json(items) if isinstance(items, str) else items
	items = list(dict.fromkeys(items or []))
	if not items:
		frappe.throw(_("Choose at least one item."), frappe.ValidationError)

	suggestions = {s["productId"]: s for s in reorder_suggestions(include_healthy=0)}
	suppliers = {}
	for item in items:
		suggestion = suggestions.get(item)
		if not suggestion or not (suggestion["suggestedQty"] > 0 or suggestion["draftPurchaseOrder"]):
			frappe.throw(_("{0} no longer needs reordering.").format(item), frappe.ValidationError)
		suppliers[item] = suggestion["defaultSupplier"] or _last_supplier(item)
		if not suppliers[item]:
			frappe.throw(_("{0} has no supplier. Set one on the item first.").format(item), frappe.ValidationError)
	if len(set(suppliers.values())) > 1:
		frappe.throw(
			_("One purchase order is for one supplier. The chosen items are from {0}.").format(
				", ".join(sorted(set(suppliers.values())))
			),
			frappe.ValidationError,
		)
	supplier = suppliers[items[0]]

	ours = _reorder_drafts_of(supplier)
	on_draft = frappe.db.sql(
		"""
		select poi.item_code as item, po.name as po
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where po.docstatus = 0 and ifnull(po.custom_drop_ship_sales_order, '') = '' and poi.item_code in %(items)s
		order by po.creation asc
		""",
		{"items": items},
		as_dict=True,
	)
	for row in on_draft:
		if row.po not in ours:
			frappe.throw(
				_("{0} is already on draft {1}. Submit or delete that order first.").format(row.item, row.po),
				frappe.ValidationError,
			)

	target = frappe.get_doc("Purchase Order", ours[0]) if ours else None
	present = {row.item_code for row in target.items} if target else set()
	moving = {}
	for row in on_draft:
		if row.item not in present:
			moving[row.item] = row.po  # the newest draft wins

	lines, rates, sources = [], {}, {}
	for item in items:
		if item in present:
			continue
		if item in moving:
			source = sources.setdefault(moving[item], frappe.get_doc("Purchase Order", moving[item]))
			rows = [r for r in source.items if r.item_code == item]
			lines.append({"item": item, "ordered_qty": sum(r.qty for r in rows), "expected_ready_date": rows[0].schedule_date})
			rates[item] = rows[0].rate
		else:
			lines.append({"item": item, "ordered_qty": suggestions[item]["suggestedQty"]})

	if lines:
		if not target:
			target = frappe.get_doc("Purchase Order", _new_draft(supplier, lines))
		else:
			for line in lines:
				target.append("items", _line(line["item"], line["ordered_qty"], line.get("expected_ready_date"), supplier))
		for row in target.items:
			if rates.get(row.item_code):
				row.rate = rates[row.item_code]
		_save(target)

	for source in sources.values():
		left = [r for r in source.items if r.item_code not in moving or moving[r.item_code] != source.name]
		if not left:
			frappe.delete_doc("Purchase Order", source.name, ignore_permissions=True)
			continue
		source.set("items", left)
		for index, row in enumerate(source.items, start=1):
			row.idx = index
		_save(source)

	for item in items:
		if _needs_draft(suggestions[item]):
			_remember(item, 1)
	return {"po": target.name, "added": len(lines), "moved": len(moving)}


def create_urgent_reorder_drafts(suggestions: list[dict] | None = None) -> list[str]:
	"""Scheduler job: drafts the items that have newly become urgent. One that can't be ordered (a
	disabled item or supplier, say) is logged and skipped so it doesn't cost the others their draft.
	An item with no known supplier is not remembered, so it is drafted once it gets one. Returns the
	drafts it created."""
	if suggestions is None:
		suggestions = reorder_suggestions(include_healthy=0)
	urgent = {s["productId"]: s for s in suggestions if _needs_draft(s)}
	drafted = set(frappe.get_all("Item", filters={"custom_reorder_drafted": 1}, pluck="name"))
	# Anything no longer urgent, including the Healthy items left out of the suggestions.
	for item in drafted - urgent.keys():
		_remember(item, 0)

	created = []
	for item, suggestion in urgent.items():
		if suggestion["draftPurchaseOrder"]:
			# Already on a draft, perhaps one typed by hand: that is this shortage's draft.
			if item not in drafted:
				_remember(item, 1)
			continue
		if item in drafted:
			continue
		frappe.db.savepoint("reorder_draft")
		try:
			name = _ensure_draft(suggestion)
		except Exception:  # noqa: BLE001 -- logged; the remaining items still need their drafts
			frappe.db.rollback(save_point="reorder_draft")
			frappe.log_error(title=f"Reorder draft not created for {item}"[:140])
			continue
		if name:
			created.append(name)
	return created


@frappe.whitelist(methods=["POST"])
def open_reorder_draft(item: str):
	"""The draft to review for one item, for a shortage that appeared since the daily run. `po` is
	null when none can be made, and the caller then offers a blank order to fill in."""
	po_api._assert_can_manage_purchase()
	suggestion = next((s for s in reorder_suggestions(include_healthy=0) if s["productId"] == item), None)
	if not suggestion:
		frappe.throw(_("{0} no longer needs reordering.").format(item), frappe.ValidationError)
	return {"po": _ensure_draft(suggestion)}
