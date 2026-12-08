"""Drop shipping (BRD C.3.3): the supplier delivers straight to the dealer, for a whole Sales Order or
for some of its lines.

Built on ERPNext's own drop-ship fields (Sales Order Item.delivered_by_supplier, Purchase Order Item
.sales_order_item/.delivered_by_supplier, Purchase Order status "Delivered") rather than a parallel
set of our own, so core already does the stock side correctly: such a line is left out of the Delivery
Note, out of Bin reserved/ordered quantities, and its delivered quantity comes from the purchase order.
custom_drop_ship_sales_order stays the app's marker that a purchase order never reaches our warehouse
(pickup planner, route plans, inward trucks and reorder all key off it).

The split is by line. A line goes wholly to the supplier or wholly from our stock; splitting one line's
quantity between the two would need the order amended, which has its own approval path.

A line is the supplier's for exactly as long as a live (draft or submitted) purchase order carries it.
That is kept true by Purchase Order document events, not by the endpoints alone, so deleting or
cancelling an order in ERP Desk gives the line back to the warehouse too. A line ticked "Supplier
delivers to Customer" by hand before the order was submitted is that user's decision and is never
unticked here (custom_drop_ship_added tells the two apart).
"""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime, today

from dms_erp.purchase import po_api

# While the goods are still ours to decide about.
OPEN_STAGES = ("Confirmed", "Picking", "Ready to Dispatch")


# ---------------------------------------------------------------- what an order's lines are


def is_delivered(row) -> bool:
	return bool(row.delivered_by_supplier) and flt(row.delivered_qty) >= flt(row.qty)


def supply_mode(doc) -> str:
	"""'warehouse', 'supplier' (the whole order) or 'mixed'."""
	flags = {bool(row.delivered_by_supplier) for row in doc.items}
	if flags == {True}:
		return "supplier"
	return "mixed" if True in flags else "warehouse"


def is_billable(doc, row) -> bool:
	"""Whether the goods on this line have gone: by our dispatch, or by the supplier's delivery."""
	if row.delivered_by_supplier:
		return is_delivered(row)
	return doc.custom_fulfillment_stage in ("Dispatched", "Delivered")


def live_purchase_orders(order: str) -> list[dict]:
	return frappe.get_all(
		"Purchase Order",
		filters={"custom_drop_ship_sales_order": order, "docstatus": ["!=", 2]},
		fields=["name", "docstatus", "supplier"],
		order_by="creation asc",
	)


def orders_with_supplier_delivery() -> set[str]:
	return set(
		frappe.get_all(
			"Purchase Order",
			filters={"custom_drop_ship_sales_order": ["is", "set"], "docstatus": ["!=", 2]},
			pluck="custom_drop_ship_sales_order",
		)
	)


def assert_order_cancellable(order: str):
	"""An order can't be cancelled from under a purchase order that sends its goods to the dealer."""
	linked = live_purchase_orders(order)
	if linked:
		frappe.throw(
			_("{0} has supplier delivery orders: {1}. Delete the drafts or cancel the submitted ones first.").format(
				order, ", ".join(row.name for row in linked)
			),
			frappe.ValidationError,
		)


def _blocked_reason(doc, row, picked: set, invoiced: set) -> str | None:
	if row.delivered_by_supplier:
		return _("Already with a supplier")
	if row.get("custom_damaged_stock"):
		return _("Damaged stock is sent from our warehouse")
	if flt(row.delivered_qty) > 0:
		return _("Already delivered")
	if row.name in picked:
		return _("Already picked in the warehouse")
	if row.name in invoiced:
		return _("Already invoiced")
	return None


def _line_states(doc) -> tuple[set, set]:
	picked = set(frappe.get_all("Pick Task", filters={"sales_order": doc.name, "status": "Picked"}, pluck="sales_order_item"))
	invoiced = set(
		frappe.get_all("Sales Invoice Item", filters={"sales_order": doc.name, "docstatus": ["!=", 2]}, pluck="so_detail")
	)
	return picked, invoiced


def _load_open_order(order: str):
	doc = frappe.get_doc("Sales Order", order)
	if doc.docstatus != 1 or doc.custom_fulfillment_stage not in OPEN_STAGES:
		frappe.throw(
			_("A supplier can only be asked to deliver a submitted order that hasn't been dispatched."), frappe.ValidationError
		)
	return doc


# ---------------------------------------------------------------- endpoints


@frappe.whitelist(methods=["GET"])
def get_drop_ship_options(order: str) -> dict:
	"""Each line with whether a supplier could deliver it, and why not, for the staff app's dialog."""
	po_api._assert_can_manage_purchase()
	doc = _load_open_order(order)
	picked, invoiced = _line_states(doc)
	return {
		"dealer": doc.customer_name or doc.customer,
		"address": doc.shipping_address or doc.address_display,
		"lines": [
			{
				"line": row.name,
				"itemCode": row.item_code,
				"itemName": row.item_name,
				"qty": row.qty,
				"defaultSupplier": po_api.item_default_supplier(row.item_code),
				"blockedReason": _blocked_reason(doc, row, picked, invoiced),
			}
			for row in doc.items
		],
	}


@frappe.whitelist(methods=["POST"])
def create_drop_ship_orders(order: str, lines: list[dict] | str, expected_ready_date) -> dict:
	"""`lines` is [{line, supplier}] -- every line of the order, or only some. One draft purchase order
	per supplier, addressed to the dealer; nothing reaches the supplier until Purchase submits it."""
	po_api._assert_can_manage_purchase()
	lines = frappe.parse_json(lines)  # ERP Desk sends lists as JSON text
	doc = _load_open_order(order)
	if not lines or not expected_ready_date:
		frappe.throw(_("Choose at least one item and the date the supplier should deliver by."), frappe.ValidationError)
	if not doc.customer_address:
		frappe.throw(_("{0} has no dealer address to deliver to.").format(order), frappe.ValidationError)

	rows = {row.name: row for row in doc.items}
	picked, invoiced = _line_states(doc)
	by_supplier: dict[str, list] = {}
	seen = set()
	for entry in lines:
		row = rows.get(entry.get("line"))
		if not row or row.name in seen:
			frappe.throw(_("Each chosen line must be a different line of {0}.").format(order), frappe.ValidationError)
		seen.add(row.name)
		reason = _blocked_reason(doc, row, picked, invoiced)
		if reason:
			frappe.throw(_("{0}: {1}.").format(row.item_code, reason), frappe.ValidationError)
		if not entry.get("supplier"):
			frappe.throw(_("Choose a supplier for {0}.").format(row.item_code), frappe.ValidationError)
		by_supplier.setdefault(entry["supplier"], []).append(row)

	created = []
	shipping = doc.shipping_address_name or doc.customer_address
	for supplier, chosen in by_supplier.items():
		name = po_api.create_purchase_order(
			lines=[{"item": row.item_code, "ordered_qty": row.qty} for row in chosen],
			supplier=supplier,
			expected_ready_date=expected_ready_date,
			remarks=f"Deliver directly to {doc.customer_name or doc.customer} ({order}).",
			submit=False,
		)["id"]
		purchase = frappe.get_doc("Purchase Order", name)
		purchase.custom_drop_ship_sales_order = order
		purchase.custom_customer_billing_address = doc.customer_address
		purchase.custom_customer_shipping_address = shipping
		purchase.customer = doc.customer
		purchase.customer_name = doc.customer_name
		purchase.shipping_address = shipping
		purchase.shipping_address_display = doc.shipping_address or doc.address_display
		for po_row, so_row in zip(purchase.items, chosen):
			po_row.sales_order = order
			po_row.sales_order_item = so_row.name
			po_row.delivered_by_supplier = 1
		purchase.flags.ignore_permissions = True
		purchase.save()
		created.append(name)
	return {"purchaseOrders": created}


@frappe.whitelist(methods=["POST"])
def mark_delivered_to_dealer(po: str) -> dict:
	"""The supplier has delivered: the dealer's lines count as delivered and can be invoiced. No stock
	moves, because the goods were never ours to hold. An order delivered wholly by suppliers becomes
	Delivered once the last of its purchase orders is; a mixed order carries on through the warehouse."""
	po_api._assert_can_manage_purchase()
	doc = frappe.get_doc("Purchase Order", po)
	orders = sorted({row.sales_order for row in doc.items if row.delivered_by_supplier and row.sales_order})
	if doc.docstatus != 1 or not orders:
		frappe.throw(_("{0} is not a submitted supplier delivery order.").format(po), frappe.ValidationError)
	if doc.custom_delivered_to_dealer_on:
		frappe.throw(_("{0} is already marked delivered.").format(po), frappe.ValidationError)

	doc.flags.ignore_permissions = True
	doc.update_status("Delivered")
	doc.update_delivered_qty_in_sales_order()
	doc.db_set("custom_delivered_to_dealer_on", today())

	for order in orders:
		so = frappe.get_doc("Sales Order", order)
		if so.custom_fulfillment_stage in OPEN_STAGES and all(is_delivered(row) for row in so.items):
			so.custom_fulfillment_stage = "Delivered"
			so.append(
				"custom_stage_history",
				{"stage": "Delivered", "at": now_datetime(), "by": frappe.session.user, "note": f"Delivered by the supplier ({po})"},
			)
			so.save(ignore_permissions=True)
	return po_api._serialize(frappe.get_doc("Purchase Order", po))


# ---------------------------------------------------------------- Purchase Order events (hooks.py)


def on_po_validate(doc, method=None):
	"""A purchase order raised in ERP Desk through ERPNext's own drop-ship flow gets the app's marker,
	so it is kept out of pickup planning and stock on the way like one raised in the staff app."""
	if doc.custom_drop_ship_sales_order or not doc.items:
		return
	orders = {row.sales_order for row in doc.items}
	if all(row.delivered_by_supplier for row in doc.items) and len(orders) == 1 and None not in orders:
		doc.custom_drop_ship_sales_order = orders.pop()


def before_po_cancel(doc, method=None):
	if doc.get("custom_delivered_to_dealer_on"):
		frappe.throw(_("{0} has already been delivered to the dealer and can't be cancelled.").format(doc.name), frappe.ValidationError)


def on_po_change(doc, method=None):
	"""Saved, submitted, cancelled or deleted: bring the order lines it carries, or used to, up to date."""
	rows = list(doc.items)
	before = doc.get_doc_before_save()
	if before:
		rows += list(before.items)
	for line in {row.sales_order_item for row in rows if row.delivered_by_supplier and row.sales_order_item}:
		_sync_line(line)


def _sync_line(line: str):
	row = frappe.db.get_value(
		"Sales Order Item", line, ["parent", "item_code", "warehouse", "delivered_by_supplier", "custom_drop_ship_added"], as_dict=True
	)
	if not row:
		return
	carrier = frappe.db.sql(
		"""
		select po.supplier
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where poi.sales_order_item = %s and poi.delivered_by_supplier = 1 and po.docstatus < 2
		order by po.creation desc
		limit 1
		""",
		line,
	)
	if carrier and not row.delivered_by_supplier:
		# Also reached when an amended purchase order is saved after the line went back to the warehouse.
		doc = frappe.get_doc("Sales Order", row.parent)
		reason = _blocked_reason(doc, next(r for r in doc.items if r.name == line), *_line_states(doc))
		if reason:
			frappe.throw(_("{0} on {1}: {2}.").format(row.item_code, row.parent, reason), frappe.ValidationError)
		_set_line(line, row, supplier=carrier[0][0], by_supplier=1)
		for task in frappe.get_all("Pick Task", filters={"sales_order_item": line}, pluck="name"):
			frappe.delete_doc("Pick Task", task, ignore_permissions=True)
	elif carrier and row.custom_drop_ship_added:
		frappe.db.set_value("Sales Order Item", line, "supplier", carrier[0][0], update_modified=False)
	elif not carrier and row.delivered_by_supplier and row.custom_drop_ship_added:
		_set_line(line, row, supplier=None, by_supplier=0)
		if frappe.db.get_value("Sales Order", row.parent, "custom_fulfillment_stage") in ("Picking", "Ready to Dispatch"):
			from dms_erp.sales.picking_api import ensure_pick_tasks

			ensure_pick_tasks(row.parent)


def _set_line(line: str, row, supplier: str | None, by_supplier: int):
	from erpnext.stock.stock_balance import get_reserved_qty, update_bin_qty

	frappe.db.set_value(
		"Sales Order Item",
		line,
		{"delivered_by_supplier": by_supplier, "supplier": supplier, "custom_drop_ship_added": by_supplier},
		update_modified=False,
	)
	frappe.clear_document_cache("Sales Order", row.parent)
	# Recomputed here: the order's own update_reserved_qty skips supplier lines, so it would leave the
	# quantity this line used to hold on the Bin.
	if row.warehouse:
		update_bin_qty(row.item_code, row.warehouse, {"reserved_qty": get_reserved_qty(row.item_code, row.warehouse)})
