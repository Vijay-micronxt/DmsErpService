"""Purchase Receipts raised against a Purchase Order: draft, submit, and (through document_api)
cancel and amend, as in ERPNext.

This is the second way goods come in. Bay put-away of an inward truck (warehouse.allocation_api)
stays the normal one and still posts its receipt itself. This one is for goods that arrive without a
truck being tracked, or where the receipt has to be prepared first and posted later. Two rules keep
the two from counting the same boxes twice: an order with a truck still on its way is refused here,
and ERPNext itself refuses to receive more than was ordered.

A receipt still says which bay each box went into, and is checked against bay capacity the same way
put-away is. Submitting it writes the same Bay Allocation records put-away does, because claims and
the batch-weight suggestion read those, not the receipt."""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from dms_erp.catalog.box_qty import total_text
from dms_erp.document_drafts import STATES, assert_not_amendment, assert_roles, from_tally, load_app_draft, save_as_system
from dms_erp.pagination import clamp
from dms_erp.warehouse.utils import ensure_batch, validate_allocation

READ_ROLES = {"DMS Warehouse", "DMS Purchase", "DMS Finance", "DMS Management", "System Manager"}
WRITE_ROLES = {"DMS Warehouse", "DMS Purchase", "DMS Management", "System Manager"}
_ROW_SYSTEM_FIELDS = {"name", "idx", "parent", "parentfield", "parenttype", "docstatus", "creation", "modified", "modified_by", "owner", "doctype"}


# Warehouse staff count and put away; what was paid for the goods is not theirs to see.
RATE_ROLES = {"DMS Purchase", "DMS Finance", "DMS Management", "System Manager"}


def _may_see_rates() -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & RATE_ROLES)


def _assert_can_read():
	assert_roles(READ_ROLES, _("You don't have access to Purchase Receipts."))


def _assert_can_write():
	assert_roles(WRITE_ROLES, _("Only Warehouse, Purchase or Management can record a receipt."))


def _is_app_draft(doc) -> bool:
	return not from_tally(doc) and any(row.purchase_order for row in doc.items)


def _load_draft(receipt: str):
	_assert_can_write()
	return load_app_draft("Purchase Receipt", receipt, _is_app_draft)


def _bay_codes(warehouses) -> dict[str, str]:
	names = [w for w in set(warehouses) if w]
	if not names:
		return {}
	rows = frappe.get_all("Warehouse", filters={"name": ["in", names]}, fields=["name", "custom_bay_code"])
	return {row.name: row.custom_bay_code for row in rows if row.custom_bay_code}


def _serialize(doc) -> dict:
	bays = _bay_codes(row.warehouse for row in doc.items)
	priced = _may_see_rates()
	return {
		"showRates": priced,
		"id": doc.name,
		"state": STATES[doc.docstatus or 0],
		"createdAt": doc.creation,
		"editable": doc.docstatus == 0 and not doc.amended_from and _is_app_draft(doc),
		"amendedFrom": doc.amended_from,
		"date": doc.posting_date,
		"supplier": doc.supplier,
		"supplierInvoiceNo": doc.get("custom_supplier_invoice_no"),
		"supplierInvoiceDate": doc.get("custom_supplier_invoice_date"),
		"purchaseOrders": sorted({row.purchase_order for row in doc.items if row.purchase_order}),
		"purchaseInvoices": sorted(
			set(frappe.get_all("Purchase Invoice Item", filters={"purchase_receipt": doc.name, "docstatus": ["!=", 2]}, pluck="parent", order_by=None))
		),
		"billedPct": doc.get("per_billed") or 0,
		"totalQty": doc.total_qty,
		"totalQtyText": total_text((row.item_code, row.stock_qty) for row in doc.items),
		"grandTotal": doc.grand_total if priced else None,
		"lines": [
			{
				"rowId": row.name,
				"poItem": row.purchase_order_item,
				"itemCode": row.item_code,
				"itemName": row.item_name,
				"qty": row.qty,
				"uom": row.uom,
				"rate": row.rate if priced else None,
				"amount": row.amount if priced else None,
				"bay": bays.get(row.warehouse) or row.warehouse,
				"batchNo": row.get("batch_no"),
			}
			for row in doc.items
		],
	}


@frappe.whitelist(methods=["GET"])
def list_purchase_receipts(
	search: str | None = None,
	purchase_order: str | None = None,
	state: str | None = None,
	item: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	_assert_can_read()
	limit, offset = clamp(limit, offset)
	if state and state not in STATES:
		frappe.throw(_("Invalid state: {0}").format(state), frappe.ValidationError)

	conditions, params = ["1 = 1"], {}
	if state:
		conditions.append("pr.docstatus = %(docstatus)s")
		params["docstatus"] = STATES.index(state)
	if purchase_order:
		conditions.append("exists (select 1 from `tabPurchase Receipt Item` i where i.parent = pr.name and i.purchase_order = %(po)s)")
		params["po"] = purchase_order
	if item:
		conditions.append("exists (select 1 from `tabPurchase Receipt Item` i where i.parent = pr.name and i.item_code = %(item)s)")
		params["item"] = item
	if search and search.strip():
		conditions.append(
			"(pr.name like %(search)s or pr.supplier like %(search)s or pr.supplier_name like %(search)s"
			" or exists (select 1 from `tabPurchase Receipt Item` i where i.parent = pr.name and i.purchase_order like %(search)s))"
		)
		params["search"] = f"%{search.strip()}%"
	where = " and ".join(conditions)
	total = frappe.db.sql(f"select count(*) from `tabPurchase Receipt` pr where {where}", params)[0][0]
	names = frappe.db.sql(
		f"select pr.name from `tabPurchase Receipt` pr where {where} order by pr.posting_date desc, pr.creation desc"
		" limit %(limit)s offset %(offset)s",
		{**params, "limit": limit, "offset": offset},
	)
	return {
		"items": [_serialize(frappe.get_doc("Purchase Receipt", row[0])) for row in names],
		"total": total,
		"limit": limit,
		"offset": offset,
		"canWrite": bool(set(frappe.get_roles(frappe.session.user)) & WRITE_ROLES),
	}


@frappe.whitelist(methods=["GET"])
def get_purchase_receipt(receipt: str):
	_assert_can_read()
	return _serialize(frappe.get_doc("Purchase Receipt", receipt))


def _open_trucks(po: str) -> list[str]:
	trucks = frappe.get_all(
		"Inward Truck", filters=[["Inward Truck Item", "purchase_order", "=", po], ["Inward Truck", "status", "!=", "Put-away"]], pluck="name"
	)
	return list(dict.fromkeys(trucks))


def _pending_rows(po) -> list:
	"""Lines still to come into our own warehouse. A supplier-delivered line never does."""
	return [row for row in po.items if not row.delivered_by_supplier and flt(row.qty) - flt(row.received_qty) > 0.001]


@frappe.whitelist(methods=["GET"])
def get_receipt_options(po: str) -> dict:
	"""What a new receipt against this order would hold, or why there can't be one."""
	_assert_can_read()
	doc = frappe.get_doc("Purchase Order", po)
	pending = _pending_rows(doc)
	trucks = _open_trucks(po)
	reason = None
	if doc.docstatus != 1:
		reason = _("Submit the purchase order first.")
	elif not pending:
		reason = _("Nothing is left to receive on this order.")
	elif trucks:
		reason = _("Truck {0} is on its way for this order. Receive it through Inward put-away.").format(", ".join(trucks[:3]))
	return {
		"allowed": bool(set(frappe.get_roles(frappe.session.user)) & WRITE_ROLES),
		"reason": reason,
		"lines": [
			{
				"poItem": row.name,
				"itemCode": row.item_code,
				"itemName": row.item_name,
				"itemGroup": row.item_group,
				"pendingQty": flt(row.qty) - flt(row.received_qty),
				"uom": row.uom,
				# A flag, not the figure: whoever receives goods need not see what they cost.
				"noRate": flt(row.rate) <= 0,
				"needsBatch": bool(frappe.get_cached_value("Item", row.item_code, "has_batch_no")),
			}
			for row in pending
		],
	}


@frappe.whitelist(methods=["GET", "POST"])
def preview_purchase_receipt(po: str, lines: list[dict] | None = None) -> dict:
	"""What a receipt of these quantities against the order would hold, with ERPNext's own rates,
	taxes and totals. Saves nothing and creates no batch. `lines` is [{poItem, qty}]; one order line
	may appear more than once (a split), and without `lines` everything still to come is shown."""
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

	from dms_erp.document_api import _as_system

	_assert_can_read()
	order = frappe.get_doc("Purchase Order", po)
	pending = {row.name: flt(row.qty) - flt(row.received_qty) for row in _pending_rows(order)}
	if lines is None:
		wanted = pending
	else:
		wanted = {}
		for line in lines:
			wanted[line.get("poItem")] = wanted.get(line.get("poItem"), 0) + flt(line.get("qty"))
	with _as_system():
		doc = make_purchase_receipt(po)
	kept = []
	for row in doc.items:
		qty = flt(wanted.get(row.purchase_order_item))
		if row.purchase_order_item in pending and qty > 0:
			factor = flt(row.conversion_factor) or 1
			row.update({"qty": qty, "received_qty": qty, "rejected_qty": 0, "stock_qty": qty * factor})
			kept.append(row)
	doc.set("items", kept)
	if kept:
		doc.run_method("calculate_taxes_and_totals")
	result = {
		"showRates": True,
		"supplier": order.supplier,
		"supplierName": order.supplier_name,
		"supplierGstin": order.get("supplier_gstin") or None,
		"company": order.company,
		"companyGstin": order.get("company_gstin") or None,
		"placeOfSupply": order.get("place_of_supply") or None,
		"currency": order.currency,
		"orderDate": order.transaction_date,
		"items": [
			{
				"poItem": row.purchase_order_item,
				"itemCode": row.item_code,
				"hsn": row.get("gst_hsn_code") or None,
				"qty": row.qty,
				"uom": row.uom,
				"rate": row.rate,
				"amount": row.amount,
			}
			for row in kept
		],
		"taxes": [
			{"description": t.description or t.account_head, "rate": t.rate, "amount": t.tax_amount} for t in doc.taxes or []
		]
		if kept
		else [],
		"netTotal": doc.net_total if kept else 0,
		"taxTotal": doc.total_taxes_and_charges if kept else 0,
		"roundingAdjustment": (doc.get("rounding_adjustment") or 0) if kept else 0,
		"roundedTotal": (doc.get("rounded_total") or doc.grand_total) if kept else 0,
	}
	if not _may_see_rates():
		result.update(showRates=False, taxes=[], netTotal=None, taxTotal=None, roundingAdjustment=None, roundedTotal=None)
		for item in result["items"]:
			item.update(rate=None, amount=None)
	return result


def _assert_open_order(po: str):
	doc = frappe.get_doc("Purchase Order", po)
	if doc.docstatus != 1:
		frappe.throw(_("{0} is not a submitted purchase order.").format(po), frappe.ValidationError)
	trucks = _open_trucks(po)
	if trucks:
		frappe.throw(
			_("Truck {0} is on its way for this order. Receive it through Inward put-away.").format(", ".join(trucks[:3])),
			frappe.ValidationError,
		)


def _receipt_rows(po: str, lines: list[dict]) -> tuple[object, list[dict]]:
	"""ERPNext's own order-to-receipt mapping, with one row per (order line, bay, batch) entered.
	Rates, units and links come from the order; only quantity, bay and batch come from the caller."""
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

	from dms_erp.document_api import _as_system

	with _as_system():
		mapped = make_purchase_receipt(po)
	templates = {row.purchase_order_item: row for row in mapped.items}
	order = frappe.get_doc("Purchase Order", po)
	pending = {row.name: flt(row.qty) - flt(row.received_qty) for row in _pending_rows(order)}

	if not lines:
		frappe.throw(_("Enter at least one quantity."), frappe.ValidationError)
	rows, taken = [], {}
	for line in lines:
		po_item, qty = line.get("poItem"), flt(line.get("qty"))
		template = templates.get(po_item)
		if not template or po_item not in pending:
			frappe.throw(_("That line has nothing left to receive on {0}.").format(po), frappe.ValidationError)
		item = template.item_code
		if qty <= 0:
			frappe.throw(_("Enter a quantity greater than zero for {0}.").format(item), frappe.ValidationError)
		taken[po_item] = taken.get(po_item, 0) + qty
		if taken[po_item] > pending[po_item] + 0.001:
			frappe.throw(
				_("Only {0} of {1} is still to be received.").format(pending[po_item], item), frappe.ValidationError
			)
		bay = (line.get("bay") or "").strip()
		warehouse = frappe.db.get_value("Warehouse", {"custom_bay_code": bay}, "name") if bay else None
		if not warehouse:
			frappe.throw(_("Choose the bay {0} goes into.").format(item), frappe.ValidationError)
		batch_no = (line.get("batchNo") or "").strip() or None
		if frappe.get_cached_value("Item", item, "has_batch_no"):
			if not batch_no:
				frappe.throw(_("Enter the batch number for {0}.").format(item), frappe.ValidationError)
			ensure_batch(item, batch_no)
		values = {key: value for key, value in template.as_dict().items() if key not in _ROW_SYSTEM_FIELDS and not key.startswith("__")}
		factor = flt(values.get("conversion_factor")) or 1
		values.update(
			qty=qty,
			received_qty=qty,
			rejected_qty=0,
			stock_qty=qty * factor,
			warehouse=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1 if batch_no else 0,
		)
		rows.append(values)
	return mapped, rows


def _assert_bays_fit(doc):
	"""The same capacity and blocked-bay check put-away makes, on the total going into each bay."""
	bays = _bay_codes(row.warehouse for row in doc.items)
	totals: dict[str, list] = {}
	for row in doc.items:
		if row.warehouse in bays:
			total = totals.setdefault(bays[row.warehouse], [0, row.item_code])
			total[0] += flt(row.stock_qty) or flt(row.qty)
	for code, (qty, item) in totals.items():
		errors = [i for i in validate_allocation(code, qty, frappe.get_cached_value("Item", item, "item_group"), item) if i["level"] == "error"]
		if errors:
			frappe.throw(errors[0]["message"], frappe.ValidationError)


def _apply_header(doc, posting_date, supplier_invoice_no, supplier_invoice_date):
	if posting_date:
		if getdate(posting_date) > getdate(today()):
			frappe.throw(_("Goods can't be received on a future date."), frappe.ValidationError)
		doc.set_posting_time = 1 if getdate(posting_date) != getdate(today()) else 0
		doc.posting_date = getdate(posting_date)
	doc.custom_supplier_invoice_no = (supplier_invoice_no or "").strip() or None
	doc.custom_supplier_invoice_date = supplier_invoice_date or None


@frappe.whitelist(methods=["POST"])
def create_purchase_receipt(
	po: str,
	lines: list[dict],
	posting_date: str | None = None,
	supplier_invoice_no: str | None = None,
	supplier_invoice_date: str | None = None,
):
	"""A draft receipt. `lines` is [{poItem, qty, bay, batchNo}]; one order line split over two bays
	or batches is two entries. Nothing enters stock until it is submitted."""
	_assert_can_write()
	_assert_open_order(po)
	existing = frappe.get_all("Purchase Receipt Item", filters={"purchase_order": po, "docstatus": 0}, pluck="parent", limit=1)
	if existing:
		frappe.throw(_("{0} is already a draft receipt for this order. Submit or delete it first.").format(existing[0]), frappe.ValidationError)
	doc, rows = _receipt_rows(po, lines)
	doc.set("items", [])
	for row in rows:
		doc.append("items", row)
	_apply_header(doc, posting_date, supplier_invoice_no, supplier_invoice_date)
	_assert_bays_fit(doc)
	doc.run_method("calculate_taxes_and_totals")
	save_as_system(doc, "insert")
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_draft_purchase_receipt(
	receipt: str,
	lines: list[dict],
	posting_date: str | None = None,
	supplier_invoice_no: str | None = None,
	supplier_invoice_date: str | None = None,
):
	doc = _load_draft(receipt)
	assert_not_amendment(doc)
	orders = {row.purchase_order for row in doc.items if row.purchase_order}
	if len(orders) != 1:
		frappe.throw(_("{0} covers several purchase orders. Edit it in ERP Desk.").format(receipt), frappe.ValidationError)
	po = orders.pop()
	_assert_open_order(po)
	_mapped, rows = _receipt_rows(po, lines)
	doc.set("items", [])
	for row in rows:
		doc.append("items", row)
	_apply_header(doc, posting_date, supplier_invoice_no, supplier_invoice_date)
	_assert_bays_fit(doc)
	doc.run_method("calculate_taxes_and_totals")
	save_as_system(doc)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def submit_purchase_receipt(receipt: str):
	"""Takes the goods into stock."""
	doc = _load_draft(receipt)
	if doc.amended_from:
		from dms_erp.document_api import submit_amendment

		return submit_amendment("Purchase Receipt", receipt)
	for po in {row.purchase_order for row in doc.items if row.purchase_order}:
		_assert_open_order(po)
	# Re-checked now: a bay that had room when the draft was saved may since have filled.
	_assert_bays_fit(doc)
	save_as_system(doc, "submit")
	record_allocations(doc)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def delete_draft_purchase_receipt(receipt: str):
	doc = _load_draft(receipt)
	assert_not_amendment(doc)
	frappe.delete_doc("Purchase Receipt", receipt, ignore_permissions=True)
	return {"id": receipt, "deleted": True}


def record_allocations(doc):
	"""The Bay Allocation of a submitted receipt, as put-away would have written it."""
	bays = _bay_codes(row.warehouse for row in doc.items)
	lines = [
		{
			"item": row.item_code,
			"batch_no": row.get("batch_no"),
			"bay": row.warehouse,
			"qty": flt(row.stock_qty) or flt(row.qty),
			"confirmed": 1,
			"purchase_order": row.purchase_order,
			"purchase_order_item": row.purchase_order_item,
		}
		for row in doc.items
		# Bay Allocation needs a batch, and only describes stock that went into a bay.
		if row.get("batch_no") and row.warehouse in bays and flt(row.qty) > 0
	]
	if not lines:
		return
	frappe.get_doc(
		{
			"doctype": "Bay Allocation",
			"total_qty": sum(line["qty"] for line in lines),
			"status": "Confirmed",
			"purchase_receipt": doc.name,
			"lines": lines,
		}
	).insert(ignore_permissions=True)


def release_allocations(receipt: str):
	"""A cancelled receipt's stock has left its bays, so its placement records go with it. A truck that
	was put away by this receipt goes back to being unloaded, so it can be put away again."""
	for name in frappe.get_all("Bay Allocation", filters={"purchase_receipt": receipt}, pluck="name"):
		for truck in frappe.get_all("Inward Truck", filters={"allocation_slip": name}, pluck="name"):
			frappe.db.set_value("Inward Truck", truck, {"allocation_slip": None, "status": "Unloading"})
		frappe.delete_doc("Bay Allocation", name, ignore_permissions=True, force=True)
