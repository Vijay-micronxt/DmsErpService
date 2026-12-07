"""Draft purchase orders for the reorder suggestions that can't wait (Critical and High), so Purchase
only has to check one and submit it.

Drafts only: nothing is ordered until someone submits, and reorder_api counts submitted orders as
in transit, so a draft never hides the shortage it was raised for.

One draft per item, matching the one-row-one-order action on Purchase Requirements. An item already
on any draft purchase order is left alone, including one a user typed themselves, and an existing
draft's quantity is never rewritten because someone may have edited it.

A shortage is drafted once. The job runs every few minutes, so that an item turning Critical or High
(from an inquiry, an order, a stock movement or the Tally sync alike -- hence a schedule rather than
a hook on each) is picked up promptly; without a memory of what it has drafted, a deleted draft would
be back minutes later. Item.custom_reorder_drafted is that memory, and is cleared once the item no
longer needs an urgent order, so its next shortage is drafted afresh.
"""

import frappe
from frappe import _
from frappe.utils import add_days, today

from dms_erp.purchase import po_api
from dms_erp.purchase.reorder_api import reorder_suggestions

DRAFT_URGENCIES = ("Critical", "High")
# A starting point the reviewer can change on the draft.
READY_IN_DAYS = 10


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


def _ensure_draft(suggestion: dict) -> str | None:
	"""The draft order for one suggestion, creating it if due. None when the suggestion isn't urgent,
	needs nothing, or has no supplier to address the order to (an order can't be saved without one)."""
	if suggestion["draftPurchaseOrder"]:
		return suggestion["draftPurchaseOrder"]
	if not _needs_draft(suggestion):
		return None
	item = suggestion["productId"]
	supplier = suggestion["defaultSupplier"] or _last_supplier(item)
	if not supplier:
		return None
	name = po_api.create_purchase_order(
		item=item,
		ordered_qty=suggestion["suggestedQty"],
		supplier=supplier,
		expected_ready_date=add_days(today(), READY_IN_DAYS),
		remarks=f"Reorder suggestion: {'; '.join(suggestion['reasons'])}.",
		submit=False,
		raise_requirement=True,
	)["id"]
	_remember(item, 1)
	return name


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
