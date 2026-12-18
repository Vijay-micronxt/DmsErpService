"""Purchase Orders (BRD §13.1) — native ERPNext Purchase Order / Purchase Order Item,
submitted immediately on creation (the frontend has no separate draft/approval step —
"Raise PO" is one action). `readyQty` (supplier-confirmed readiness, §13.2) has no
ERPNext equivalent and is a Custom Field; `receivedQty` is ERPNext's own native
`received_qty` on the PO Item, kept accurate by warehouse/allocation_api.py linking
Purchase Receipts back to the PO line it fulfills.

`create_purchase_order`'s `supplier` is optional (BRD D.2): when omitted, it falls
back to the item's own default supplier (see catalog.utils.item_default_supplier),
and only throws if neither the item nor its Series has one set.
"""

from html import escape as _esc

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate, today

from dms_erp.catalog.box_qty import qty_text
from dms_erp.catalog.utils import (
	SQFT_TO_SQM,
	item_default_supplier,
	item_weight_per_box_kg,
)
from dms_erp.loaded import Loaded, fetch_rows
from dms_erp.pagination import clamp, date_range_filter
from dms_erp.purchase.rates import can_see_rates, fill_missing_rates
from dms_erp.qr_utils import qr_data_uri
from dms_erp.warehouse.allocation_api import _BOX_STICKER_CSS
from dms_erp.warehouse.bay_api import BAY_WRITE_ROLES
from dms_erp.warehouse.utils import default_company

PURCHASE_WRITE_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}
PO_STICKER_ROLES = PURCHASE_WRITE_ROLES | BAY_WRITE_ROLES


def _assert_can_print_po_stickers():
	if not set(frappe.get_roles(frappe.session.user)) & PO_STICKER_ROLES:
		frappe.throw(_("Only Purchase or Warehouse can print PO stickers."), frappe.PermissionError)


def _assert_can_manage_purchase():
	if not set(frappe.get_roles(frappe.session.user)) & PURCHASE_WRITE_ROLES:
		frappe.throw(_("Only Purchase or Management can manage purchase orders."), frappe.PermissionError)


def _serialize_line(row) -> dict:
	item = frappe.get_cached_doc("Item", row.item_code)
	weight_per_box_kg = item.custom_weight_per_box_kg
	pieces_per_box = item.custom_pieces_per_box
	sqft_per_box = item.custom_sqft_per_box
	sqm_per_box = round(sqft_per_box * SQFT_TO_SQM, 4) if sqft_per_box is not None else None
	# Absent, not zero, for roles that may open an order but not see what it costs.
	cost = {"rate": row.rate or 0, "amount": row.amount or 0} if can_see_rates() else {}
	return {
		**cost,
		"id": row.name,
		"itemCode": row.item_code,
		"itemName": item.item_name,
		"orderedQty": row.qty,
		"readyQty": row.custom_ready_qty or 0,
		# ERPNext fills received_qty on a supplier-delivered line the moment it is saved; nothing has
		# reached anyone until the order is marked delivered (see _serialize).
		"receivedQty": row.received_qty or 0,
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * row.qty if weight_per_box_kg is not None else None,
		"piecesPerBox": pieces_per_box,
		"totalPieces": (pieces_per_box or 0) * row.qty if pieces_per_box is not None else None,
		"sqftPerBox": sqft_per_box,
		"totalSqft": (sqft_per_box or 0) * row.qty if sqft_per_box is not None else None,
		"sqmPerBox": sqm_per_box,
		"totalSqm": round((sqm_per_box or 0) * row.qty, 4) if sqm_per_box is not None else None,
	}


# In docstatus order.
_STATES = ("Draft", "Submitted", "Cancelled")


def _serialize(doc) -> dict:
	drop_ship = bool(doc.custom_drop_ship_sales_order)
	delivered_on = doc.custom_delivered_to_dealer_on
	lines = [_serialize_line(row) for row in doc.items]
	for line, row in zip(lines, doc.items):
		if row.delivered_by_supplier and not delivered_on:
			line["receivedQty"] = 0
	return {
		"id": doc.name,
		"number": doc.name,
		# Cancelled orders and unsubmitted amendments stay listed, marked, so they can be amended.
		"state": _STATES[doc.docstatus or 0],
		"amendedFrom": doc.amended_from,
		"date": doc.transaction_date,
		"supplier": doc.supplier,
		"expectedReadyDate": doc.schedule_date,
		"remarks": doc.custom_remarks,
		"sourceInquiry": doc.custom_source_inquiry,
		"vendorEnquiry": doc.custom_vendor_enquiry,
		"reorderPlan": doc.custom_reorder_plan,
		"dropShipSalesOrder": doc.custom_drop_ship_sales_order,
		"customerBillingAddress": doc.custom_customer_billing_address,
		"customerShippingAddress": doc.custom_customer_shipping_address,
		"dropShipDealer": doc.customer_name if drop_ship else None,
		"dropShipAddress": doc.shipping_address_display if drop_ship else None,
		# Raised against particular order lines, so "delivered to dealer" can be recorded on it.
		"deliversToDealer": drop_ship and any(row.delivered_by_supplier for row in doc.items),
		"deliveredToDealerOn": delivered_on,
		# Client requirement 8.4 -- see custom_payment_status's own field description
		# in purchase/setup.py for why this is manually set rather than derived.
		"paymentStatus": doc.custom_payment_status or "Unpaid",
		"paidOn": doc.custom_paid_on,
		"lines": lines,
	}


_PO_FIELDS = [
	"name",
	"docstatus",
	"amended_from",
	"transaction_date",
	"supplier",
	"schedule_date",
	"custom_remarks",
	"custom_source_inquiry",
	"custom_vendor_enquiry",
	"custom_reorder_plan",
	"custom_drop_ship_sales_order",
	"custom_customer_billing_address",
	"custom_customer_shipping_address",
	"customer_name",
	"shipping_address_display",
	"custom_delivered_to_dealer_on",
	"custom_payment_status",
	"custom_paid_on",
]
_PO_ITEM_FIELDS = ["parent", "name", "item_code", "qty", "rate", "amount", "custom_ready_qty", "received_qty", "delivered_by_supplier"]


def _purchase_orders_by_name(names: list[str]) -> list[Loaded]:
	"""The purchase orders `names` (in that order) with their lines, ready for _serialize: the headers in one
	query and every line in another. Loading each as a full document read six tables apiece (the order, its
	lines, taxes, payment schedule, supplied items and pricing rules), 80 queries for a page of 13."""
	if not names:
		return []
	headers = {h.name: h for h in fetch_rows("Purchase Order", _PO_FIELDS, {"name": ["in", names]})}
	lines: dict[str, list] = {}
	for row in fetch_rows(
		"Purchase Order Item", _PO_ITEM_FIELDS, {"parent": ["in", names], "parenttype": "Purchase Order"}, order_by="idx asc"
	):
		lines.setdefault(row.parent, []).append(row)
	return [Loaded(**headers[name], items=lines.get(name, [])) for name in names if name in headers]


@frappe.whitelist(methods=["GET"])
def list_purchase_orders(
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	payment_status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	status: str | None = None,
	supplier: str | None = None,
):
	"""One page of purchase orders with every filter applied here: status (Draft / Submitted /
	Cancelled), payment status (Paid / Unpaid,
	where a PO with none recorded counts as Unpaid), the order date range, and search over the PO
	number, the supplier (id or name) and any item on it."""
	limit, offset = clamp(limit, offset)
	filters = {}
	if supplier:
		filters["supplier"] = supplier
	if status:
		if status not in _STATES:
			frappe.throw(_("Status must be one of {0}.").format(", ".join(_STATES)), frappe.ValidationError)
		filters["docstatus"] = _STATES.index(status)
	if payment_status:
		filters["custom_payment_status"] = payment_status if payment_status == "Paid" else ["in", ["Unpaid", ""]]
	date_range_filter(filters, "transaction_date", from_date, to_date)
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		matches = (
			set(frappe.get_all("Purchase Order", filters={**filters, "name": pattern}, pluck="name"))
			| set(frappe.get_all("Purchase Order", filters={**filters, "supplier": pattern}, pluck="name"))
			| set(frappe.get_all("Purchase Order", filters={**filters, "supplier_name": pattern}, pluck="name"))
			| set(frappe.get_all("Purchase Order Item", filters={"parenttype": "Purchase Order", "item_code": pattern}, pluck="parent"))
			| set(frappe.get_all("Purchase Order Item", filters={"parenttype": "Purchase Order", "item_name": pattern}, pluck="parent"))
		)
		filters["name"] = ["in", list(matches) or [""]]
	total = frappe.db.count("Purchase Order", filters=filters)
	names = frappe.get_all(
		"Purchase Order", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize(doc) for doc in _purchase_orders_by_name(names)],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_purchase_order(po: str):
	return _serialize(frappe.get_doc("Purchase Order", po))


def _po_lines(lines: list[dict], expected_ready_date) -> list[dict]:
	po_lines = []
	for line in lines:
		line_item = line.get("item")
		line_qty = line.get("ordered_qty") or line.get("qty")
		if not line_item or not line_qty or float(line_qty) <= 0:
			frappe.throw(_("Each line needs an item and a quantity greater than 0."), frappe.ValidationError)
		line_ready_date = line.get("expected_ready_date") or expected_ready_date
		if not line_ready_date:
			frappe.throw(_("expected_ready_date is required, either per line or for the whole order."), frappe.ValidationError)
		# Gap-sheet item #7 (native-Desk audit, 6 Nov 2026): ERPNext's own native
		# weight_per_unit/weight_uom (both on Purchase Order Item -- the parent
		# Purchase Order itself only has the read-only total_net_weight sum) were
		# never populated here -- this app tracks weight through its own
		# custom_weight_per_box_kg instead (BRD C.1.3), so the native "Total Net
		# Weight" on the Desk form showed a number with no unit attached.
		po_lines.append(
			{
				"item_code": line_item,
				"qty": line_qty,
				"schedule_date": line_ready_date,
				"weight_per_unit": item_weight_per_box_kg(line_item) or 0,
				"weight_uom": "Kg",
				# Only when the caller typed one; otherwise fill_missing_rates suggests it.
				**({"rate": float(line["rate"])} if float(line.get("rate") or 0) > 0 else {}),
				# Set when ordering against a purchase requirement; ERPNext checks the pair matches.
				**{k: line[k] for k in ("material_request", "material_request_item") if line.get(k)},
			}
		)
	return po_lines


def _submit(po):
	"""Submits an order and closes the loops it answers. These wait for submission: a draft may never
	be placed, so it must not close an enquiry or mark a reorder line as ordered."""
	po.flags.ignore_permissions = True
	po.submit()

	if po.custom_vendor_enquiry:
		# BRD C.4.2 -- closes the enquiry's own loop back to the PO it produced,
		# same pattern inquiry_api.create_order already uses for the Inquiry
		# ("Mapped to PO") -- not left as a dangling "Responded" row forever.
		frappe.db.set_value("Vendor Enquiry", po.custom_vendor_enquiry, {"status": "Closed", "purchase_order": po.name})

	if po.custom_reorder_plan:
		# BRD C.4.1 -- "the team reviews the auto-generated plan and adjusts
		# quantity... before creating POs": tag every plan line this PO actually
		# covers, so the review screen can show which lines are already actioned.
		for plan_item_name in frappe.get_all(
			"Reorder Plan Item",
			filters={"parent": po.custom_reorder_plan, "item": ["in", [row.item_code for row in po.items]]},
			pluck="name",
		):
			frappe.db.set_value("Reorder Plan Item", plan_item_name, "purchase_order", po.name)


def _load_draft(po: str):
	"""A draft this screen may change. An amendment is a draft too, but it goes through
	document_api, where submitting it needs Management's approval."""
	doc = frappe.get_doc("Purchase Order", po)
	if doc.docstatus != 0:
		frappe.throw(_("{0} is not a draft.").format(po), frappe.ValidationError)
	if doc.amended_from:
		frappe.throw(_("{0} is an amendment: edit and submit it from its Amendment panel.").format(po), frappe.ValidationError)
	return doc


@frappe.whitelist(methods=["POST"])
def update_draft_purchase_order(po: str, lines: list[dict], expected_ready_date, supplier: str, remarks: str | None = None):
	"""`lines` is the whole item list. An item already on the draft keeps its row, so a rate or
	warehouse set on it in Desk survives -- unless the supplier changed, when every row is rebuilt
	because the old rates were the old supplier's."""
	_assert_can_manage_purchase()
	doc = _load_draft(po)
	if not lines or not supplier or not expected_ready_date:
		frappe.throw(_("At least one item, the supplier and the expected ready date are required."), frappe.ValidationError)

	wanted = _po_lines(lines, expected_ready_date)
	if any(row.delivered_by_supplier for row in doc.items):
		# Its lines stand for particular lines of the dealer's order.
		asked = sorted((line["item_code"], float(line["qty"])) for line in wanted)
		if supplier != doc.supplier or asked != sorted((row.item_code, float(row.qty)) for row in doc.items):
			frappe.throw(
				_("The supplier, items and quantities of a supplier delivery order follow the dealer's order. Delete this draft and raise it again to change them."),
				frappe.ValidationError,
			)
	if supplier != doc.supplier:
		doc.supplier = supplier
		for field in ("supplier_name", "supplier_address", "address_display", "contact_person", "contact_display", "contact_mobile", "contact_email"):
			doc.set(field, None)
		existing = {}
	else:
		existing = {}
		for row in doc.items:
			existing.setdefault(row.item_code, []).append(row)
	rows = []
	for line in wanted:
		matches = existing.get(line["item_code"])
		if matches:
			row = matches.pop(0)
			row.qty, row.schedule_date = line["qty"], line["schedule_date"]
			if line.get("rate"):
				row.rate = line["rate"]
			elif not row.rate:
				fill_missing_rates([line], supplier)
				row.rate = line.get("rate") or 0
		else:
			fill_missing_rates([line], supplier)
			row = doc.append("items", line)
		rows.append(row)
	doc.set("items", rows)
	for index, row in enumerate(doc.items, start=1):
		row.idx = index
	doc.schedule_date = expected_ready_date
	doc.custom_remarks = remarks
	# Rebuilt from the new total; the saved one still adds up to the old amount.
	doc.set("payment_schedule", [])
	# The caller's role is already checked; without this ERPNext asks for rights on the supplier's address.
	doc.flags.ignore_permissions = True
	doc.run_method("set_missing_values")
	doc.run_method("calculate_taxes_and_totals")
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def submit_draft_purchase_order(po: str):
	_assert_can_manage_purchase()
	doc = _load_draft(po)
	_submit(doc)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def delete_draft_purchase_order(po: str):
	_assert_can_manage_purchase()
	_load_draft(po)
	frappe.delete_doc("Purchase Order", po, ignore_permissions=True)
	return {"deleted": po}


@frappe.whitelist(methods=["POST"])
def create_purchase_order(
	item: str | None = None,
	ordered_qty: float | None = None,
	expected_ready_date=None,
	supplier: str | None = None,
	remarks: str | None = None,
	source_inquiry: str | None = None,
	lines: list[dict] | str | None = None,
	vendor_enquiry: str | None = None,
	reorder_plan: str | None = None,
	drop_ship_sales_order: str | None = None,
	submit: bool = True,
	raise_requirement: bool = False,
):
	"""`raise_requirement` records a purchase requirement when the order is submitted (see
	purchase.requirement_api). It is implied when the order answers an inquiry, a reorder plan or a
	vendor enquiry.

	`submit` false saves a draft, which nothing downstream counts until submit_draft_purchase_order.

	BRD C.3.1's "item-wise, multi-item" order pattern applies equally to a PO --
	ERPNext's own Purchase Order was never single-item, only this API's original
	shape was. `lines` (each `{item, qty, expected_ready_date?}`) is the multi-item
	path; the single `item`/`ordered_qty`/`expected_ready_date` kwargs remain as a
	shorthand for the common one-item case and every existing caller, translated
	into a single-row `lines` list internally so both paths share one code path.

	BRD C.3.3 -- `drop_ship_sales_order` marks this PO as shipping straight from
	the supplier to the end customer (never into this app's own warehouse stock).
	No item/qty cross-check against that Sales Order, same as vendor_enquiry/
	reorder_plan above -- a drop-ship arrangement can legitimately have a
	different pack breakdown."""
	_assert_can_manage_purchase()

	lines = frappe.parse_json(lines) if isinstance(lines, str) else lines
	if not lines:
		if not item or not ordered_qty or not expected_ready_date:
			frappe.throw(_("item, ordered_qty and expected_ready_date are required when lines isn't given."), frappe.ValidationError)
		lines = [{"item": item, "ordered_qty": ordered_qty, "expected_ready_date": expected_ready_date}]

	po_lines = _po_lines(lines, expected_ready_date)

	# BRD D.2 -- fall back to the first line's own default supplier (its Series'
	# supplier, unless the item overrides it) when the caller doesn't name one
	# explicitly. A PO is one supplier for every line, same as ERPNext's own model.
	if not supplier:
		supplier = item_default_supplier(po_lines[0]["item_code"])
	if not supplier:
		frappe.throw(
			_("{0} has no default supplier set — specify one, or set a default supplier on the item or its Series.").format(
				po_lines[0]["item_code"]
			),
			frappe.ValidationError,
		)

	fill_missing_rates(po_lines, supplier)

	customer_billing_address = None
	customer_shipping_address = None
	if drop_ship_sales_order:
		so = frappe.get_doc("Sales Order", drop_ship_sales_order)
		if so.docstatus != 1:
			frappe.throw(_("{0} must be submitted before it can be drop-shipped.").format(drop_ship_sales_order), frappe.ValidationError)
		if not so.customer_address or not so.shipping_address_name:
			frappe.throw(
				_("{0} has no billing/shipping address set — cannot create a drop-ship PO against it.").format(
					drop_ship_sales_order
				),
				frappe.ValidationError,
			)
		customer_billing_address = so.customer_address
		customer_shipping_address = so.shipping_address_name

	overall_ready_date = expected_ready_date or po_lines[0]["schedule_date"]
	po = frappe.get_doc(
		{
			"doctype": "Purchase Order",
			"supplier": supplier,
			"company": default_company(),
			"transaction_date": today(),
			"schedule_date": overall_ready_date,
			"custom_remarks": remarks,
			"custom_source_inquiry": source_inquiry,
			"custom_vendor_enquiry": vendor_enquiry,
			"custom_reorder_plan": reorder_plan,
			"custom_raise_requirement": 1 if cint(raise_requirement) or source_inquiry or reorder_plan or vendor_enquiry else 0,
			"custom_drop_ship_sales_order": drop_ship_sales_order,
			"custom_customer_billing_address": customer_billing_address,
			"custom_customer_shipping_address": customer_shipping_address,
			"items": po_lines,
		}
	)
	po.insert(ignore_permissions=True)
	if cint(submit):
		_submit(po)

	return _serialize(po)


@frappe.whitelist(methods=["POST", "PUT"])
def set_line_ready(po: str, line: str, ready_qty: float):
	_assert_can_manage_purchase()

	doc = frappe.get_doc("Purchase Order", po)
	row = next((r for r in doc.items if r.name == line), None)
	if not row:
		frappe.throw(_("No such line on this Purchase Order."), frappe.DoesNotExistError)

	ready_qty = max(0.0, float(ready_qty))
	if ready_qty > row.qty:
		# Used to be quietly cut down to the ordered qty, so a typo of 2000 for 200 saved as 200 with nothing
		# to say it had changed; the supplier cannot have more ready than was ordered, so say so.
		frappe.throw(
			_("Ready quantity ({0}) cannot be more than the ordered quantity ({1}) for {2}.").format(
				ready_qty, row.qty, row.item_code
			),
			frappe.ValidationError,
		)

	row.custom_ready_qty = ready_qty
	doc.save(ignore_permissions=True)
	return _serialize_line(row)


def before_update_after_submit(doc, method=None):
	"""Ready quantity and payment status are editable on a submitted order, so ERP Desk can change
	them without set_line_ready or mark_po_paid: their rules sit on the document."""
	before = doc.get_doc_before_save()
	if not before:
		return
	old_ready = {r.name: r.custom_ready_qty or 0 for r in before.items}
	for row in doc.items:
		ready = row.custom_ready_qty or 0
		if ready != old_ready.get(row.name, 0) and not 0 <= ready <= row.qty:
			frappe.throw(
				_("Ready quantity ({0}) cannot be more than the ordered quantity ({1}) for {2}.").format(
					ready, row.qty, row.item_code
				),
				frappe.ValidationError,
			)
	if (doc.custom_payment_status or "Unpaid") != (before.custom_payment_status or "Unpaid"):
		if doc.custom_payment_status == "Paid":
			doc.custom_paid_on = doc.custom_paid_on or today()
		else:
			doc.custom_paid_on = None
			doc.custom_return_flagged = 0


def on_update_after_submit(doc, method=None):
	before = doc.get_doc_before_save()
	if not before:
		return
	old_ready = {r.name: r.custom_ready_qty or 0 for r in before.items}
	for row in doc.items:
		ready = row.custom_ready_qty or 0
		if ready > 0 and ready != old_ready.get(row.name, 0):
			_notify_ready(doc, row, ready)


# Who is told that material is ready: the people who plan the pickup and the people who will receive it.
# Management is left out on purpose -- this is day-to-day, not an approval.
READY_NOTIFY_ROLES = {"DMS Purchase", "DMS Warehouse"}


def _notify_ready(doc, row, ready_qty: float):
	"""A Notification Log per purchase / warehouse user when a line's Ready quantity is saved, so the pickup
	can be planned without somebody phoning round. Skipped for whoever typed it (they know), and a save that
	leaves the number unchanged or clears it to zero tells nobody anything."""
	from dms_erp.approvals.api import _users_with_any_role

	subject = _("{0} ({1}) — {2}: {3} ready").format(
		doc.name, doc.supplier, row.item_name or row.item_code, qty_text(row.item_code, ready_qty)
	)
	for user in _users_with_any_role(READY_NOTIFY_ROLES):
		if user == frappe.session.user:
			continue
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": "Purchase Order",
				"document_name": doc.name,
				"subject": subject,
			}
		).insert(ignore_permissions=True)


@frappe.whitelist(methods=["GET"])
def line_progress(line: str):
	row = frappe.get_doc("Purchase Order Item", line)
	planned_qty = frappe.db.sql(
		"select coalesce(sum(boxes), 0) from `tabInward Truck Item` where purchase_order_item=%s", (line,)
	)[0][0]
	received_qty = row.received_qty or 0
	ready_qty = row.custom_ready_qty or 0
	remaining_to_plan = max(0, ready_qty - planned_qty)

	if planned_qty >= row.qty:
		status = "Fully planned"
	elif planned_qty > 0:
		status = "Partially planned"
	elif ready_qty > 0:
		status = "Ready to plan"
	else:
		status = "Awaiting readiness"

	return {
		"plannedQty": planned_qty,
		"receivedQty": received_qty,
		"remainingToPlan": remaining_to_plan,
		"status": status,
	}


def list_pending_po_lines() -> list[dict]:
	"""Every submitted PO line not yet fully received, with how many days past its
	own expected-ready date it's now sitting (0 if not yet due, or not yet set).
	Line-level rather than summed-per-PO, so a partially-received line inside an
	otherwise-complete-looking PO still surfaces. Shared by the Phase 8 purchase
	dashboard's pendingPOs/supplierDelays counts and the Phase 17 PO Pending Report.

	BRD C.3.3 -- a drop-ship PO is deliberately NOT excluded here (unlike
	reorder_api._grouped_open_purchase_orders and list_materials_ready_for_pickup
	below): it's still a real thing Purchase needs to follow up on with the
	supplier, just flagged so consumers can tell it apart from warehouse-bound
	stock rather than have it silently vanish from a report they still need."""
	rows = frappe.db.sql(
		"""
		select poi.name as line, poi.parent as po, po.supplier as supplier,
			po.schedule_date as expected_ready_date, poi.item_code as item_code,
			poi.qty as ordered_qty,
			case when poi.delivered_by_supplier = 1 and po.custom_delivered_to_dealer_on is null and po.status != 'Delivered'
				then 0 else coalesce(poi.received_qty, 0) end as received_qty,
			po.custom_drop_ship_sales_order as drop_ship_sales_order
		from `tabPurchase Order Item` poi
		inner join `tabPurchase Order` po on po.name = poi.parent
		where po.docstatus = 1
		""",
		as_dict=True,
	)
	today_date = getdate(today())
	out = []
	for row in rows:
		pending_qty = row.ordered_qty - row.received_qty
		if pending_qty <= 0:
			continue
		is_overdue = bool(row.expected_ready_date) and getdate(row.expected_ready_date) < today_date
		out.append(
			{
				"line": row.line,
				"po": row.po,
				"supplier": row.supplier,
				"itemCode": row.item_code,
				"orderedQty": row.ordered_qty,
				"receivedQty": row.received_qty,
				"pendingQty": pending_qty,
				"expectedReadyDate": row.expected_ready_date,
				"daysOverdue": (today_date - getdate(row.expected_ready_date)).days if is_overdue else 0,
				"dropShip": bool(row.drop_ship_sales_order),
			}
		)
	return out


def in_transit_for_item(item_code: str) -> dict | None:
	"""BRD C.3.2/C.4.1 -- "Transit Warehouse": not a real physical bay (no Warehouse
	record, no Stock Ledger Entry) -- a reporting view over list_pending_po_lines'
	own real pending-qty figures for one item, same data the Purchase dashboard and
	PO Pending Report already use. Drop-ship lines are excluded here (unlike that
	function's own default) -- they ship straight to the end customer and never
	pass through Pacific's warehouse, so they're not "coming to stock." None (not
	a zero dict) when nothing's in transit -- honest-stub convention."""
	return in_transit_for_items([item_code]).get(item_code)


def in_transit_for_items(item_codes) -> dict[str, dict | None]:
	"""in_transit_for_item for many items from ONE read of the open PO lines, {item_code: {"qty", "eta"} or
	None}. The single-item form re-read every open line of every open PO each time it was asked, so a page
	of twenty products read them twenty times (and the whole catalogue, thousands)."""
	codes = list(dict.fromkeys(c for c in item_codes if c))
	rows_by_item: dict[str, list[dict]] = {c: [] for c in codes}
	if codes:
		for r in list_pending_po_lines():
			if r["itemCode"] in rows_by_item and not r["dropShip"]:
				rows_by_item[r["itemCode"]].append(r)
	return {
		code: {
			"qty": sum(r["pendingQty"] for r in rows),
			"eta": min((r["expectedReadyDate"] for r in rows if r["expectedReadyDate"]), default=None),
		}
		if rows
		else None
		for code, rows in rows_by_item.items()
	}


@frappe.whitelist(methods=["GET"])
def list_transit_stock(search: str | None = None, limit: int = 20, offset: int = 0) -> dict:
	"""The "Transit Warehouse" report (BRD C.3.2) -- every item with something
	still pending on an open, non-drop-ship PO, grouped with its total qty,
	earliest expected date and which PO(s) it's coming from."""
	_assert_can_manage_purchase()
	limit, offset = clamp(limit, offset)

	grouped: dict[str, dict] = {}
	for row in list_pending_po_lines():
		if row["dropShip"]:
			continue
		g = grouped.setdefault(row["itemCode"], {"itemCode": row["itemCode"], "qty": 0.0, "eta": None, "purchaseOrders": []})
		g["qty"] += row["pendingQty"]
		if row["expectedReadyDate"] and (g["eta"] is None or row["expectedReadyDate"] < g["eta"]):
			g["eta"] = row["expectedReadyDate"]
		g["purchaseOrders"].append({"po": row["po"], "supplier": row["supplier"], "qty": row["pendingQty"], "eta": row["expectedReadyDate"]})

	items = sorted(grouped.values(), key=lambda g: g["itemCode"])
	if search:
		q = search.strip().lower()
		items = [g for g in items if q in g["itemCode"].lower()]
	total = len(items)
	page = items[offset : offset + limit]
	for g in page:
		g["itemName"] = frappe.get_cached_value("Item", g["itemCode"], "item_name")
	return {"items": page, "total": total, "limit": limit, "offset": offset}


def remaining_ready_qty_for_line(
	po_item: str,
	ready_qty: float | None = None,
	exclude_pickup_run: str | None = None,
	exclude_route_plan: str | None = None,
) -> float:
	"""How many boxes of this PO line's supplier-confirmed-ready qty are still
	available to book onto a truck. Nets out three things: boxes already booked
	onto an Inward Truck (this covers both a directly-booked truck and one
	created by dispatching a Pickup Run or Route Plan, since dispatch creates
	real Inward Truck rows either way), boxes reserved by any other still-open
	(Draft) Pickup Run line for this same PO line, and boxes reserved by any
	other still-open (Draft) Route Plan line for it — two booking models exist
	(Pickup Run for a simple single-supplier run, Route Plan for BRD C.5's
	multi-stop routing) and a Draft row in either has no Inward Truck yet, so
	without both checks a Draft Pickup Run and a Draft Route Plan could both
	claim the same ready stock, or two drafts of the same model could. A
	Dispatched/Completed/Cancelled run or plan's own lines are never counted
	here (Dispatched is already covered via its Inward Trucks;
	Completed/Cancelled reserve nothing). `exclude_pickup_run`/
	`exclude_route_plan` let a run/plan re-validate its own edited lines
	without double-counting its own not-yet-saved reservation.

	When `ready_qty` isn't supplied (the pickup_run_api/route_plan_api
	validation path, not the read-only listing below which always passes it
	in), this locks the Purchase Order Item row (`for_update=True`) for the
	rest of the caller's transaction -- without it, two concurrent requests
	booking the same line can both read the same booked/reserved sums before
	either commits its own reservation, and both pass validation,
	over-booking the line."""
	if ready_qty is None:
		ready_qty = frappe.db.get_value("Purchase Order Item", po_item, "custom_ready_qty", for_update=True) or 0

	booked = frappe.db.sql("select coalesce(sum(boxes), 0) from `tabInward Truck Item` where purchase_order_item=%s", (po_item,))[0][0]

	reserved_pickup_run = frappe.db.sql(
		"""
		select coalesce(sum(pri.qty), 0)
		from `tabPickup Run Item` pri
		inner join `tabPickup Run` pr on pr.name = pri.parent
		where pri.purchase_order_item = %s and pr.status = 'Draft' and pr.name != %s
		""",
		(po_item, exclude_pickup_run or ""),
	)[0][0]

	reserved_route_plan = frappe.db.sql(
		"""
		select coalesce(sum(rpi.qty), 0)
		from `tabRoute Plan Item` rpi
		inner join `tabRoute Plan` rp on rp.name = rpi.parent
		where rpi.purchase_order_item = %s and rp.status = 'Draft' and rp.name != %s
		""",
		(po_item, exclude_route_plan or ""),
	)[0][0]

	# Goods can also be received on a receipt raised from the order, with no truck at all: those
	# boxes are already here, so no more than what is still outstanding can be collected.
	ordered, received = frappe.db.get_value("Purchase Order Item", po_item, ["qty", "received_qty"]) or (0, 0)
	on_the_way = frappe.db.sql(
		"""select coalesce(sum(i.boxes), 0) from `tabInward Truck Item` i
		inner join `tabInward Truck` t on t.name = i.parent
		where i.purchase_order_item=%s and ifnull(t.allocation_slip, '') = ''""",
		(po_item,),
	)[0][0]
	outstanding = (ordered or 0) - (received or 0) - on_the_way - reserved_pickup_run - reserved_route_plan

	return min(ready_qty - booked - reserved_pickup_run - reserved_route_plan, outstanding)


def list_materials_ready_for_pickup() -> list[dict]:
	"""PO lines the supplier has confirmed ready (custom_ready_qty > 0) but that
	haven't all been booked onto an Inward Truck or reserved by an open Pickup
	Run yet. Shared by the Phase 8 purchase dashboard's materialsReadyForPickup,
	the Phase 16 Purchase Pickup Plan report, and Pickup Run's own capacity
	validation (remaining_ready_qty_for_line, above — same underlying math).

	BRD C.3.3 -- a drop-ship PO's material ships straight from the supplier to
	the end customer, never through this app's own pickup/inward flow, so it's
	excluded here (unlike list_pending_po_lines, which still needs to surface it
	for supplier follow-up)."""
	drop_ship_pos = frappe.get_all(
		"Purchase Order", filters={"custom_drop_ship_sales_order": ["is", "set"]}, pluck="name"
	)
	filters = {"custom_ready_qty": [">", 0], "docstatus": 1}
	if drop_ship_pos:
		filters["parent"] = ["not in", drop_ship_pos]
	out = []
	for row in frappe.get_all(
		"Purchase Order Item",
		filters=filters,
		fields=["name", "parent as po", "item_code", "custom_ready_qty as ready_qty"],
	):
		remaining = remaining_ready_qty_for_line(row.name, ready_qty=row.ready_qty)
		if remaining > 0:
			out.append(
				{
					"line": row.name,
					"po": row.po,
					"supplier": frappe.db.get_value("Purchase Order", row.po, "supplier"),
					"itemCode": row.item_code,
					"readyQty": remaining,
				}
			)
	return out


@frappe.whitelist(methods=["POST", "PUT"])
def mark_po_paid(po: str, paid: bool = True, paid_on=None):
	"""Client requirement 8.4 -- manual half of payment tracking (see
	custom_payment_status's field description for why this can't be derived: the
	app rarely posts the Payment Entry itself). Toggling back to Unpaid clears
	custom_return_flagged so a PO that falls overdue again after being reopened
	gets flagged again instead of being silently skipped forever."""
	_assert_can_manage_purchase()
	doc = frappe.get_doc("Purchase Order", po)
	doc.custom_payment_status = "Paid" if paid else "Unpaid"
	doc.custom_paid_on = (paid_on or today()) if paid else None
	if not paid:
		doc.custom_return_flagged = 0
	doc.save(ignore_permissions=True)
	return _serialize(doc)


PO_UNPAID_RETURN_WINDOW_DAYS = 180


def flag_overdue_unpaid_pos():
	"""Scheduled daily (hooks.py) -- client requirement 8.4: "if a Purchase Order
	is not paid within 180 days, do [a] sales return." This app has no Purchase
	Invoice/Payment Entry/AR subsystem at all (see approvals/api.py's own note on
	why BRD C.11 trigger #2 isn't wired either), so there is no automatic
	"paid" signal and therefore no safe way to auto-post a stock return unsupervised
	-- instead this notifies Management the same way an Approval Request would,
	so a human decides whether to actually return the unpaid stock to the supplier.
	Each PO is only notified once (custom_return_flagged) until it's paid or
	reopened via mark_po_paid."""
	from dms_erp.approvals.api import DECIDE_ROLES, _users_with_any_role

	cutoff = add_days(today(), -PO_UNPAID_RETURN_WINDOW_DAYS)
	overdue = frappe.get_all(
		"Purchase Order",
		filters={
			"docstatus": 1,
			"custom_payment_status": ["in", ["Unpaid", ""]],
			"custom_return_flagged": 0,
			"transaction_date": ["<=", cutoff],
		},
		fields=["name", "supplier", "transaction_date"],
	)
	users = _users_with_any_role(DECIDE_ROLES)
	for po in overdue:
		subject = _("Purchase Order {0} ({1}) is unpaid {2}+ days — review for a return to supplier").format(
			po.name, po.supplier, PO_UNPAID_RETURN_WINDOW_DAYS
		)
		for user in users:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": user,
					"type": "Alert",
					"document_type": "Purchase Order",
					"document_name": po.name,
					"subject": subject,
				}
			).insert(ignore_permissions=True)
		frappe.db.set_value("Purchase Order", po.name, "custom_return_flagged", 1)


@frappe.whitelist(methods=["GET"])
def get_po_sticker_data(po: str) -> list[dict]:
	"""Sheet 7.6 -- a box label is needed before goods physically arrive (so
	material can be tagged at the supplier's dock or in transit), not only at
	put-away time (warehouse.allocation_api.get_box_sticker_data, which needs a
	confirmed Bay Allocation -- i.e. a real batch and bay that don't exist until
	after the goods are actually received and allocated). This mirrors that
	sticker's fields, keyed off the PO line instead: no batch number (not
	assigned until Batch creation at allocation) and no bay -- both are reported
	as None here, printed "TBD" by the frontend, and get replaced by a real
	allocation sticker once the goods are actually put away."""
	_assert_can_print_po_stickers()
	doc = frappe.get_doc("Purchase Order", po)
	rows = []
	for row in doc.items:
		item = frappe.get_cached_doc("Item", row.item_code)
		payload = f"PO-ITEM|{row.item_code}|{doc.name}|{row.name}"
		rows.append(
			{
				"itemCode": row.item_code,
				"itemName": item.item_name,
				"size": item.custom_size,
				"finish": item.custom_finish,
				"series": item.custom_series,
				"qty": row.qty,
				"piecesPerBox": item.custom_pieces_per_box,
				"weightPerBoxKg": item.custom_weight_per_box_kg,
				"purchaseOrder": doc.name,
				"supplier": doc.supplier,
				"bayCode": None,
				"batchNumber": None,
				"qrCode": qr_data_uri(payload),
			}
		)
	return rows


@frappe.whitelist(methods=["POST"])
def print_po_stickers(po: str, copies_per_box: int = 1) -> dict:
	"""One sticker entry per physical box ordered (not per PO line), same
	per-box expansion as warehouse.allocation_api.print_box_stickers."""
	_assert_can_print_po_stickers()
	if copies_per_box < 1:
		frappe.throw(_("copies_per_box must be at least 1."), frappe.ValidationError)

	rows = get_po_sticker_data(po)
	stickers = []
	for row in rows:
		box_count = int(row["qty"]) * int(copies_per_box)
		stickers.extend([row] * box_count)
	return {"purchaseOrder": po, "count": len(stickers), "stickers": stickers}


@frappe.whitelist(methods=["GET", "POST"])
def render_po_stickers_html(po: str, copies_per_box: int = 1) -> str:
	"""Printable HTML sheet for get_po_sticker_data, reusing the exact same 4x2in
	label CSS as the post-allocation box sticker (warehouse.allocation_api) so
	the two look identical on the shelf -- only the Bay/Batch row differs, since
	neither is known yet at PO-print time."""
	payload = print_po_stickers(po, copies_per_box)
	cards = []
	for s in payload["stickers"]:
		series_label = f" &middot; {_esc(s['series'])}" if s.get("series") else ""
		cards.append(
			f"""<div class="sticker">
	<img class="qr" src="{s['qrCode']}" alt="QR">
	<div class="info">
		<div class="code">{_esc(s['itemCode'])}</div>
		<div class="name">{_esc(s.get('itemName') or '')}{series_label}</div>
		<div class="row"><span class="k">Size/Finish:</span> {_esc(s.get('size') or '—')} / {_esc(s.get('finish') or '—')}</div>
		<div class="row"><span class="k">Batch:</span> Pending allocation</div>
		<div class="row"><span class="k">Bay:</span> TBD</div>
		<div class="row"><span class="k">PO:</span> {_esc(s['purchaseOrder'])} &middot; {_esc(s.get('supplier') or '—')}</div>
	</div>
</div>"""
		)
	return f"<!doctype html><html><head><meta charset='utf-8'><title>PO Stickers</title><style>{_BOX_STICKER_CSS}</style></head><body>{''.join(cards)}</body></html>"
