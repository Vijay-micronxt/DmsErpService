"""Orders — ERPNext's native Sales Order. Pacific's warehouse-fulfillment stages
(Confirmed -> Picking -> Ready to Dispatch -> Dispatched -> Delivered/Cancelled) are
a distinct operational flow layered on top via `custom_fulfillment_stage` and a
structured `custom_stage_history` (see sales/setup.py). Advancing to Dispatched posts
a real Delivery Note (see _create_delivery_note) — the one point in this app's whole
order lifecycle where Bin.actual_qty actually goes down for a sale; everywhere else
(reorder suggestions, the dealer portal's stock figures, dashboards) had been
overstating on-hand stock by everything ever sold until this existed.

An Order sourced directly from an Inquiry (no Quotation, no retail markup) is created
here; an Order sourced from a Quotation goes through quotation_api.convert_to_order,
which reuses ERPNext's own Quotation-to-Sales-Order mapper.

list_orders is paginated (`limit`/`offset`) and returns `{"items", "total",
"limit", "offset"}`, not a bare list.
"""

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, now_datetime, sbool, today

from dms_erp.catalog.utils import (
	item_images,
	item_images_for,
	item_pieces_per_box,
	item_sqft_per_box,
	item_sqm_per_box,
	item_weight_per_box_kg,
	normalize_order_line_uoms,
)
from dms_erp.document_drafts import advance_of, apply_order_advances
from dms_erp.loaded import Loaded
from dms_erp.pagination import clamp
from dms_erp.pricing.api import get_price_for_dealer
from dms_erp.sales import drop_ship
from dms_erp.sales.advance import advance_status_for_order
from dms_erp.sales.order_channel import (
	assert_valid_channel,
	auto_classify_channel,
	gate_channel_override,
)
from dms_erp.sales.payment_terms import apply_terms, assert_may_choose, reset_schedule
from dms_erp.sales.reservation import reservation_summary
from dms_erp.sales.setup import DELIVERY_MODES, ORDER_STAGES
from dms_erp.sales.utils import (
	apply_tax_template,
	assert_address_belongs_to,
	clear_unrequested_default_tax,
	dealer_gstin,
	dealer_place_of_supply,
	is_interstate_delivery,
	resolve_tax_template_arg,
	round_half_up,
)
from dms_erp.warehouse.utils import default_company

ORDER_WRITE_ROLES = {"DMS Sales", "DMS Management", "System Manager"}
# No DMS Finance role exists anywhere in this app's role model -- Management is the
# closest fit for a payment sign-off gate, deliberately narrower than
# ORDER_WRITE_ROLES (a salesperson shouldn't be able to self-certify their own
# order's advance payment).
ADVANCE_CONFIRM_ROLES = {"DMS Management", "System Manager"}
FORWARD_FLOW = ["Confirmed", "Picking", "Ready to Dispatch", "Dispatched", "Delivered"]
# Stages at which update_order_details may still change the expected dispatch / dealer PO.
EDITABLE_DETAIL_STAGES = {"Confirmed", "Picking", "Ready to Dispatch"}

# Child-row fields a mapped draft row (make_sales_invoice/make_delivery_note) carries
# that must NOT follow the row into a different/split row: each is either an identity
# Frappe assigns fresh on insert/append (name/idx), a linkage field Frappe sets itself
# when the row is appended (parent/parentfield/parenttype), or bookkeeping that belongs
# to the eventual actual insert, not the as-yet-unsaved source draft (owner/creation/
# modified/modified_by/docstatus). Shared by create_consolidated_sales_invoice (merging
# several orders' Sales Invoice Item rows onto one invoice) and _create_delivery_note
# (ISS-2026-00712 -- splitting one Delivery Note Item row across more than one bay/batch)
# -- same problem, same generic Frappe child-table fields either way, not doctype-specific.
_MAPPED_ITEM_ROW_SYSTEM_FIELDS = {
	"name",
	"parent",
	"parentfield",
	"parenttype",
	"idx",
	"owner",
	"creation",
	"modified",
	"modified_by",
	"docstatus",
}


def _assert_can_manage_orders():
	if not set(frappe.get_roles(frappe.session.user)) & ORDER_WRITE_ROLES:
		frappe.throw(_("Only Sales or Management can manage orders."), frappe.PermissionError)


def _assert_can_advance_stage(next_stage: str):
	"""Sales and Management move an order through every stage. Warehouse may take it to Dispatched only:
	they are the ones who load the lorry, and the scan-gated dispatch (every line loaded) is the
	confirmation. They still cannot cancel an order, change its dates or prices, or move it through
	the earlier stages -- those stay with whoever owns the order."""
	roles = set(frappe.get_roles(frappe.session.user))
	if roles & ORDER_WRITE_ROLES:
		return
	if next_stage == "Dispatched" and "DMS Warehouse" in roles:
		return
	frappe.throw(_("Only Sales or Management can manage orders."), frappe.PermissionError)


def _assert_can_confirm_advance():
	if not set(frappe.get_roles(frappe.session.user)) & ADVANCE_CONFIRM_ROLES:
		frappe.throw(_("Only Management can confirm advance payment."), frappe.PermissionError)


def _serialize(doc, context: dict | None = None) -> dict:
	"""`context` is _order_context for a page of orders: the invoices, delivery notes, invoiced quantities,
	drop-ship POs and item images looked up once for all of them instead of once per order. Without it
	(one order at a time, as get_order and the dealer portal call this) each is looked up here."""
	batched = context is not None
	invoiced_by_line = context["invoiced"].get(doc.name, {}) if batched else _invoiced_qty_by_line(doc.name)
	interstate = is_interstate_delivery(doc.shipping_address_name, doc.company)
	return {
		"id": doc.name,
		"number": doc.name,
		"date": doc.transaction_date,
		"createdAt": doc.creation,
		"dealerId": doc.customer,
		"sourceType": doc.custom_source_type,
		"sourceRef": doc.custom_source_ref,
		"channel": doc.custom_order_channel,
		"lines": [
			{
				**_serialize_line(row, invoiced_by_line.get(row.name, 0), context["images"].get(row.item_code, []) if batched else None),
				# Whether the supplier sends this line to the dealer, and whether its goods have gone (by
				# our dispatch or theirs) so it can be invoiced. See sales.drop_ship.
				"dropShip": bool(row.delivered_by_supplier),
				"dropShipDelivered": drop_ship.is_delivered(row),
				"billable": doc.docstatus == 1 and drop_ship.is_billable(doc, row),
			}
			for row in doc.items
		],
		"supplyMode": drop_ship.supply_mode(doc),
		# Server-computed only — every line's rate came from get_price_for_dealer at
		# creation time, never a client-supplied value, so this total is trustworthy.
		"total": doc.grand_total,
		"netTotal": doc.net_total,
		# Which Sales Taxes and Charges Template (if any) priced the tax rows below —
		# never computed here, only ever copied from that template (see sales.utils.
		# apply_tax_template) and totalled by ERPNext's own calculate_taxes_and_totals.
		"taxesAndCharges": doc.taxes_and_charges,
		"taxes": [
			{"accountHead": row.account_head, "description": row.description, "rate": row.rate, "amount": row.tax_amount}
			for row in doc.taxes
		],
		"totalTaxesAndCharges": doc.total_taxes_and_charges,
		# Already one of the tax rows above (sales/freight.py); repeated so the builder can refill it.
		"freight": flt(doc.get("custom_freight")),
		"deliveryPincode": doc.get("custom_delivery_pincode"),
		# A saved-but-unsubmitted order is "Draft" whatever its stage field holds (finalize_new_order).
		"stage": "Draft" if doc.docstatus == 0 else doc.custom_fulfillment_stage,
		"amendedFrom": doc.get("amended_from"),
		"paymentTerms": doc.get("payment_terms_template"),
		# ISS-2026-00710 -- native ERPNext field, kept in sync by core on every Sales
		# Invoice submit/cancel against this order; never computed here. "Partly
		# Billed" is what create_sales_invoice's partial-qty support (see below)
		# actually produces now that a second invoice against the same order is
		# allowed.
		"billingStatus": doc.billing_status,
		"customerPo": doc.po_no,
		"expectedDispatch": doc.delivery_date,
		"vehicle": doc.custom_vehicle,
		"driverMobile": doc.get("custom_driver_mobile"),
		"deliveryMode": doc.get("custom_delivery_mode"),
		"transporter": doc.get("custom_outward_transporter"),
		"lrNo": doc.get("custom_lr_no"),
		# BRD C.3.4 — interim manual gate ahead of VALS API. See advance_order_stage.
		"advanceConfirmed": bool(doc.custom_advance_confirmed),
		"advance": advance_status_for_order(doc),
		"owner": doc.owner,
		"history": [
			{"stage": row.stage, "at": row.at, "by": row.by, "note": row.note}
			for row in sorted(doc.custom_stage_history, key=lambda r: r.idx)
		],
		"invoices": context["invoices"].get(doc.name, []) if batched else _order_invoices(doc.name),
		"deliveryNotes": context["notes"].get(doc.name, []) if batched else _order_delivery_notes(doc.name),
		# ISS-2026-00635 -- 21-day reservation timeline; see sales.reservation.
		"reservation": reservation_summary(doc),
		# BRD C.3.3 -- mandatory bill-to/ship-to; isInterstate/ewayBillLikely are
		# tri-state (None = unknown, never guessed False) and purely informational
		# -- dms_erp makes no GSP/NIC call itself, india_compliance's own already-
		# configured e-Way Bill module owns actual generation.
		"customerAddress": doc.customer_address,
		"shippingAddressName": doc.shipping_address_name,
		"isSiteDelivery": bool(doc.shipping_address_name) and doc.shipping_address_name != doc.customer_address,
		"isInterstate": interstate,
		"ewayBillLikely": _eway_bill_likely(doc, interstate),
		"dropShipPurchaseOrders": context["drop_ship"].get(doc.name, []) if batched else _drop_ship_purchase_orders(doc.name),
	}


def _order_context(docs) -> dict:
	"""What _serialize looks up for each order, fetched once for the whole page. Loading one order cost
	about 36 queries, most of them these lookups repeated per order and, worse, a full get_doc of every
	invoice and delivery note against it (each pulling every child table). Here an invoice or a delivery
	note is read as its header plus its item rows in three queries for the page, then handed to the same
	serializer the one-at-a-time path uses, so the two cannot drift apart."""
	names = [d.name for d in docs]
	context = {"invoiced": {}, "invoices": {}, "notes": {}, "drop_ship": {}, "images": {}}
	if not names:
		return context
	for r in frappe.db.sql(
		"""
		select sii.sales_order as sales_order, sii.so_detail as so_detail, sum(sii.qty) as qty
		from `tabSales Invoice Item` sii
		inner join `tabSales Invoice` si on si.name = sii.parent
		where sii.sales_order in %(orders)s and si.docstatus = 1
		group by sii.sales_order, sii.so_detail
		""",
		{"orders": names},
		as_dict=True,
	):
		context["invoiced"].setdefault(r.sales_order, {})[r.so_detail] = flt(r.qty)
	context["invoices"] = _invoices_by_order(names)
	context["notes"] = _delivery_notes_by_order(names)
	for r in frappe.get_all(
		"Purchase Order",
		filters={"custom_drop_ship_sales_order": ["in", names], "docstatus": ["!=", 2]},
		fields=["name", "custom_drop_ship_sales_order"],
	):
		context["drop_ship"].setdefault(r.custom_drop_ship_sales_order, []).append(r.name)
	context["images"] = item_images_for(row.item_code for d in docs for row in d.items)
	return context


def _invoices_by_order(orders: list[str]) -> dict[str, list[dict]]:
	"""{order: [serialized live invoice, ...]}, the batch form of _order_invoices (oldest invoice first;
	_order_invoices never promised an order). Cancelled invoices are left out, as there."""
	pairs = frappe.db.sql(
		"select distinct sales_order, parent from `tabSales Invoice Item` where sales_order in %(orders)s",
		{"orders": orders},
		as_dict=True,
	)
	if not pairs:
		return {}
	meta = frappe.get_meta("Sales Invoice")
	head_fields = ["name", "docstatus", "posting_date", "customer", "grand_total", "outstanding_amount", "status"]
	if meta.has_field("custom_order_channel"):
		head_fields.append("custom_order_channel")
	heads = {
		h.name: h
		for h in frappe.get_all(
			"Sales Invoice", filters={"name": ["in", sorted({p.parent for p in pairs})], "docstatus": ["!=", 2]}, fields=head_fields
		)
	}
	items: dict[str, list] = {}
	for r in frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": ["in", list(heads)]},
		fields=["parent", "item_code", "qty", "rate", "amount", "sales_order"],
		order_by="idx asc",
	):
		r.qty, r.rate, r.amount = flt(r.qty), flt(r.rate), flt(r.amount)
		items.setdefault(r.parent, []).append(r)
	clubbed: dict[str, list] = {}
	if heads and meta.has_field("custom_clubbed_orders"):
		for r in frappe.get_all(
			"Invoice Clubbed Order",
			filters={"parent": ["in", list(heads)], "parenttype": "Sales Invoice", "parentfield": "custom_clubbed_orders"},
			fields=["parent", "sales_order", "billing_address", "shipping_address"],
			order_by="idx asc",
		):
			clubbed.setdefault(r.parent, []).append(r)
	out: dict[str, list[dict]] = {}
	for pair in sorted(pairs, key=lambda p: p.parent):
		head = heads.get(pair.parent)
		if head is None:
			continue
		doc = Loaded(
			**{**head, "grand_total": flt(head.grand_total), "outstanding_amount": flt(head.outstanding_amount)},
			items=items.get(head.name, []),
			custom_clubbed_orders=clubbed.get(head.name, []),
		)
		out.setdefault(pair.sales_order, []).append(_serialize_invoice(doc))
	return out


def _delivery_notes_by_order(orders: list[str]) -> dict[str, list[dict]]:
	"""{order: [serialized live delivery note, ...]}, the batch form of _order_delivery_notes."""
	pairs = frappe.db.sql(
		"select distinct against_sales_order, parent from `tabDelivery Note Item` where against_sales_order in %(orders)s",
		{"orders": orders},
		as_dict=True,
	)
	if not pairs:
		return {}
	heads = {
		h.name: h
		for h in frappe.get_all(
			"Delivery Note", filters={"name": ["in", sorted({p.parent for p in pairs})], "docstatus": ["!=", 2]}, fields=["name", "posting_date"]
		)
	}
	items: dict[str, list] = {}
	for r in frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ["in", list(heads)]},
		fields=["parent", "item_code", "qty", "warehouse", "batch_no"],
		order_by="idx asc",
	):
		r.qty = flt(r.qty)
		items.setdefault(r.parent, []).append(r)
	out: dict[str, list[dict]] = {}
	for pair in sorted(pairs, key=lambda p: p.parent):
		head = heads.get(pair.parent)
		if head is not None:
			out.setdefault(pair.against_sales_order, []).append(_serialize_delivery_note(Loaded(**head, items=items.get(head.name, []))))
	return out


def _serialize_delivery_note(doc) -> dict:
	return {
		"id": doc.name,
		"postingDate": doc.posting_date,
		"lines": [{"itemCode": row.item_code, "qty": row.qty, "warehouse": row.warehouse, "batchNo": row.batch_no} for row in doc.items],
	}


def _order_delivery_notes(order: str) -> list[dict]:
	"""Real data the moment a Dispatch has actually posted one (see advance_order_stage /
	_create_delivery_note); [] before then. Mirrors _order_invoices below -- same
	exclude-cancelled, one-frappe.get_doc-per-row shape."""
	names = frappe.db.sql(
		"select distinct parent from `tabDelivery Note Item` where against_sales_order=%s", (order,), as_dict=True
	)
	notes = []
	for row in names:
		docstatus = frappe.db.get_value("Delivery Note", row.parent, "docstatus")
		if docstatus != 2:
			notes.append(_serialize_delivery_note(frappe.get_doc("Delivery Note", row.parent)))
	return notes


DEFAULT_EWAY_BILL_THRESHOLD = 50000


_UNSET = object()


def _eway_bill_likely(doc, interstate=_UNSET) -> bool | None:
	"""A value-threshold crossing is its own independent trigger (True regardless
	of whether interstate-ness is even knowable); only when under threshold does
	an unresolved interstate state degrade this to unknown rather than False."""
	threshold = frappe.db.get_single_value("DMS Sales Settings", "eway_bill_threshold_amount") or DEFAULT_EWAY_BILL_THRESHOLD
	if flt(doc.grand_total) >= threshold:
		return True
	return is_interstate_delivery(doc.shipping_address_name, doc.company) if interstate is _UNSET else interstate


def _drop_ship_purchase_orders(order: str) -> list[str]:
	"""BRD C.3.3 -- the reverse of Purchase Order.custom_drop_ship_sales_order
	(purchase/po_api.py), computed read-only here rather than a stored field on
	Sales Order -- the link is one-directional (PO -> SO)."""
	return frappe.get_all("Purchase Order", filters={"custom_drop_ship_sales_order": order, "docstatus": ["!=", 2]}, pluck="name")


def _order_invoices(order: str) -> list[dict]:
	"""BRD Figure 4's Sales Invoice step (see create_sales_invoice) — real data
	the moment one exists for this order, empty list until then. Cancelled
	invoices are excluded; a cancelled-and-reinvoiced order should read as
	invoiced against the live one, not double-counted or hidden. Reuses
	_serialize_invoice (one frappe.get_doc per invoice -- normally 0-1 per
	order) rather than duplicating its field list, so weight (BRD C.1.3) and
	anything else added there stays consistent everywhere an invoice shows up,
	not just right after create_sales_invoice runs."""
	names = frappe.db.sql(
		"select distinct parent from `tabSales Invoice Item` where sales_order=%s", (order,), as_dict=True
	)
	invoices = []
	for row in names:
		docstatus = frappe.db.get_value("Sales Invoice", row.parent, "docstatus")
		if docstatus != 2:
			invoices.append(_serialize_invoice(frappe.get_doc("Sales Invoice", row.parent)))
	return invoices


def _invoiced_qty_by_line(order: str) -> dict:
	"""ISS-2026-00710 -- per-Sales-Order-Item-row invoiced qty, summed across every
	live (submitted, not cancelled) Sales Invoice against this order, keyed by that
	row's own name (so_detail). A line billed twice -- once partially, then the
	remainder later -- reports its true running total here, not just the latest
	invoice's qty. Same key ERPNext's own make_sales_invoice mapper groups
	billed_qty_by_item on internally, so this always agrees with what that mapper
	would itself offer to invoice next."""
	rows = frappe.db.sql(
		"""
		select sii.so_detail as so_detail, sum(sii.qty) as qty
		from `tabSales Invoice Item` sii
		inner join `tabSales Invoice` si on si.name = sii.parent
		where sii.sales_order = %s and si.docstatus = 1
		group by sii.so_detail
		""",
		(order,),
		as_dict=True,
	)
	return {row.so_detail: flt(row.qty) for row in rows}


def _serialize_line(row, qty_invoiced: float = 0, images: list | None = None) -> dict:
	weight_per_box_kg = item_weight_per_box_kg(row.item_code)
	pieces_per_box = item_pieces_per_box(row.item_code)
	sqft_per_box = item_sqft_per_box(row.item_code)
	sqm_per_box = item_sqm_per_box(row.item_code)
	return {
		# ISS-2026-00710 -- this row's own Sales Order Item name, the exact key
		# create_sales_invoice's qty_by_item expects (so_detail) -- with no row
		# identifier at all, the UI would have no way to say which line a partial
		# qty is for.
		"lineId": row.name,
		"itemCode": row.item_code,
		# Client request, 12 Nov 2026 -- the dealer portal's order detail page showed
		# only the bare code before this (no other line on any dealer-facing document
		# did); itemName/images let it match the tap-to-zoom + item-name-links-to-
		# detail-page treatment the Enquiry/Quotation/Invoice lines now all share.
		"itemName": row.item_name,
		"images": images if images is not None else item_images(row.item_code),
		"qty": row.qty,
		# qtyInvoiced/qtyPending exist so the UI can show a partially-invoiced
		# line without re-deriving it from the order's invoice list itself;
		# qty_invoiced is the sum of every live Sales Invoice's qty for this
		# exact row (see _invoiced_qty_by_line), the same total ERPNext's own
		# make_sales_invoice mapper already uses to decide what's left to bill.
		"qtyInvoiced": qty_invoiced,
		"qtyPending": max(flt(row.qty) - flt(qty_invoiced), 0),
		# priceListRate is the undiscounted dealer-tier rate get_price_for_dealer
		# resolved; rate is what's actually charged after discountPercentage.
		# Both are always server-derived — discountPercentage is the only
		# caller-supplied number in this line, and it only ever scales the
		# already-approved rate down, never replaces it.
		"priceListRate": row.price_list_rate,
		"discountPercentage": row.discount_percentage,
		"rate": row.rate,
		"amount": row.amount,
		"deliveryDate": row.delivery_date,
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * row.qty if weight_per_box_kg is not None else None,
		"piecesPerBox": pieces_per_box,
		"totalPieces": (pieces_per_box or 0) * row.qty if pieces_per_box is not None else None,
		"sqftPerBox": sqft_per_box,
		"totalSqft": (sqft_per_box or 0) * row.qty if sqft_per_box is not None else None,
		"sqmPerBox": sqm_per_box,
		"totalSqm": round((sqm_per_box or 0) * row.qty, 4) if sqm_per_box is not None else None,
		# Sheet 7.8 -- the originally entered qty/unit, only when it wasn't Box.
		# The Float column reads 0 on a line typed in boxes; that means "nothing entered".
		"enteredQty": row.get("custom_entered_qty") or None,
		"enteredUom": row.get("custom_entered_uom") if row.get("custom_entered_qty") else None,
		# ISS-2026-00678 -- this line is against damaged/insurance-claim bay stock the
		# dealer explicitly asked for, not regular inventory -- see picking_api.
		# ensure_pick_tasks, which reads this same field to route picking accordingly.
		"damagedStock": bool(row.get("custom_damaged_stock")),
		# ISS-2026-00712 -- the dealer's own batch choice at order time, if any;
		# None/"Auto" means _resolve_delivery_picks draws whichever batch(es) are
		# on hand, largest lot first, at actual dispatch time.
		"preferredBatchNo": row.get("custom_preferred_batch_no"),
	}


def finalize_new_order(
	so, source_type: str, source_ref: str | None, channel: str = "Retail", draft: bool = False
) -> dict:
	"""Insert + submit a freshly-built (unsaved) Sales Order doc, stamping Pacific's
	fulfillment-stage bookkeeping. Shared by create_order and quotation_api.convert_to_order.

	`so` may also be an existing DRAFT being submitted (create_order's `draft_order`): it is
	saved instead of inserted, and keeps the "Created" history entry it got when it was drafted.
	`draft` stops after the insert/save -- a saved, unsubmitted order: no stock reserved, no
	duplicate flag, nothing a dealer can see (every reservation, dashboard and dealer-facing
	query reads docstatus = 1 only)."""
	assert_valid_channel(channel)

	so.custom_source_type = source_type
	so.custom_source_ref = source_ref
	so.custom_order_channel = channel
	# The Select has no "Draft" option (adding one needs a migrate); a draft keeps the field's
	# default and _serialize reports it as "Draft" from docstatus instead.
	so.custom_fulfillment_stage = "Confirmed"

	now = now_datetime()
	if not any(row.stage == "Created" for row in so.get("custom_stage_history") or []):
		created_note = f"Converted from {source_ref}" if source_ref else "Created directly, no source Inquiry/Quotation"
		if draft:
			created_note = f"{created_note} -- saved as draft"
		so.append("custom_stage_history", {"stage": "Created", "at": now, "by": frappe.session.user, "note": created_note})

	if draft:
		if so.is_new():
			so.insert(ignore_permissions=True)
		else:
			so.save(ignore_permissions=True)
		clear_unrequested_default_tax(so)
		out = _serialize(so)
		out["possibleDuplicates"] = []
		return out

	duplicates = _possible_duplicate_orders(so)
	# The flag rides on the Confirmed entry's note rather than an extra history row, so
	# the stage history stays one row per stage.
	confirmed_note = (
		_("Possible duplicate of {0}: same dealer, items and quantities").format(", ".join(duplicates))
		if duplicates
		else None
	)
	so.append("custom_stage_history", {"stage": "Confirmed", "at": now, "by": frappe.session.user, "note": confirmed_note})

	if so.is_new():
		so.insert(ignore_permissions=True)
	else:
		so.save(ignore_permissions=True)
	clear_unrequested_default_tax(so)
	if frappe.flags.get("dms_credit_limit_approved"):
		# BRD C.11: Management approved this order over the credit limit (see
		# sales.credit_limit.credit_limit_approved) -- don't let ERPNext's own check refuse it.
		so.check_credit_limit = lambda: None
	so.flags.dms_prevalidated = True
	so.submit()
	out = _serialize(so)
	out["possibleDuplicates"] = duplicates
	return out


# Same window the duplicate-inquiry check uses (sales.utils.DUPLICATE_INQUIRY_WINDOW_DAYS).
DUPLICATE_ORDER_WINDOW_DAYS = 7


def _possible_duplicate_orders(so) -> list[str]:
	"""BRD C.2.4: "flags duplicate customer POs (same dealer, same quantity and material,
	different PO number) so the same order is not reserved or procured twice." Another
	live (submitted, not cancelled) order from the same dealer in the last
	DUPLICATE_ORDER_WINDOW_DAYS with exactly the same items and quantities, whatever its
	PO number (a different number is the BRD's case; the same one reused is just as
	suspect). A flag only -- noted on the order and returned to the
	caller, never a block: a dealer genuinely re-ordering the same thing is normal."""
	def signature(rows) -> tuple:
		qty: dict[str, float] = {}
		for r in rows:
			qty[r.item_code] = qty.get(r.item_code, 0) + flt(r.qty)
		return tuple(sorted(qty.items()))

	mine = signature(so.items)
	if not mine:
		return []
	since = add_days(today(), -DUPLICATE_ORDER_WINDOW_DAYS)
	candidates = frappe.get_all(
		"Sales Order",
		filters={
			"customer": so.customer,
			"docstatus": 1,
			"transaction_date": [">=", since],
			"custom_fulfillment_stage": ["!=", "Cancelled"],
		},
		pluck="name",
	)
	out = []
	for name in candidates:
		rows = frappe.get_all("Sales Order Item", filters={"parent": name}, fields=["item_code", "qty"])
		if signature([frappe._dict(r) for r in rows]) == mine:
			out.append(name)
	return out


@frappe.whitelist(methods=["GET"])
def list_orders(
	dealer: str | None = None,
	stage: str | None = None,
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	from_date: str | None = None,
	to_date: str | None = None,
):
	"""One page of orders. Stage, date range (the order date) and search are all applied here, so a
	filter reaches the whole history and "Load more" continues that same filtered list."""
	limit, offset = clamp(limit, offset)
	filters = {}
	if dealer:
		filters["customer"] = dealer
	if stage == "Draft":
		filters["docstatus"] = 0
	elif stage:
		# A draft's stage field still reads "Confirmed" (finalize_new_order), so a stage filter
		# means submitted orders only.
		filters["custom_fulfillment_stage"] = stage
		filters["docstatus"] = ["!=", 0]
	if from_date and to_date:
		filters["transaction_date"] = ["between", [from_date, to_date]]
	elif from_date:
		filters["transaction_date"] = [">=", from_date]
	elif to_date:
		filters["transaction_date"] = ["<=", to_date]
	if search:
		# ISS-2026-00630 / BRD §C.12: outward search is primarily by lorry number or
		# driver mobile, secondarily by Sales Invoice number. The invoice match goes
		# through Sales Invoice Item.sales_order -- the same link _order_invoices reads
		# -- since a Sales Order carries no invoice field of its own. Tally-migrated
		# invoices have no sales_order on their lines, so they never match here; they
		# stay findable from the Invoices screen (invoice_api.list_sales_invoices).
		pattern = ["like", f"%{search}%"]
		# One query for the six fields on the order itself (an OR of LIKEs), one for the invoice number.
		# They were seven queries, one per field. Every one is a leading-wildcard LIKE, which no index can
		# serve, so each was a full scan of the order table: seven passes over it for one search box.
		matches = set(
			frappe.get_all(
				"Sales Order",
				or_filters={
					"name": pattern,
					"custom_vehicle": pattern,
					"custom_driver_mobile": pattern,
					# The order screen's search box also promises dealer and source (quotation / inquiry) --
					# these used to be matched only in the browser, on the orders already loaded.
					"customer": pattern,
					"customer_name": pattern,
					"custom_source_ref": pattern,
				},
				pluck="name",
			)
		) | set(
			frappe.get_all(
				"Sales Invoice Item",
				filters={"parent": pattern, "sales_order": ["is", "set"], "docstatus": ["!=", 2]},
				pluck="sales_order",
			)
		)
		filters["name"] = ["in", list(matches) or [""]]
	total = frappe.db.count("Sales Order", filters=filters)
	names = frappe.get_all(
		"Sales Order", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	docs = [frappe.get_doc("Sales Order", name) for name in names]
	context = _order_context(docs)
	return {
		"items": [_serialize(doc, context) for doc in docs],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def order_facets() -> dict:
	"""The three figures above the Orders list, over every order (they used to be counted from
	whichever page of the list had been loaded): open orders, their value before tax, and how
	many are on the road."""
	open_count, open_value = frappe.db.sql(
		"""select count(*), coalesce(sum(net_total), 0) from `tabSales Order`
		where docstatus = 1 and custom_fulfillment_stage not in ('Delivered', 'Cancelled')"""
	)[0]
	dispatched = frappe.db.count("Sales Order", {"docstatus": 1, "custom_fulfillment_stage": "Dispatched"})
	return {"open": open_count, "openValue": open_value, "dispatched": dispatched}


@frappe.whitelist(methods=["GET"])
def get_order(order: str):
	return _serialize(frappe.get_doc("Sales Order", order))


def guard_native_submit(doc, method=None):
	"""Sales Order `before_submit` hook (hooks.py) -- see quotation_api.
	guard_native_submit's own docstring for the shared reasoning: the native
	"Create > Order" mapped-doc draft (inquiry_api.make_order) is a real,
	freely-editable unsaved Desk form with no create_order call behind it, so
	nothing else re-checks addresses/discount/channel before a plain native
	Save+Submit the way _create_order already does for every other entry
	point. Skips entirely when `doc.flags.dms_prevalidated` is set --
	finalize_new_order (every other order-creating path) sets it right before
	its own `.submit()`.

	Also stamps `custom_stage_history` -- the bookkeeping finalize_new_order
	normally adds at creation time, which a mapped draft never went through,
	and which every later stage (advance_order_stage, picking, dispatch)
	depends on already being there. Only when custom_stage_history is still
	empty -- checked instead of custom_fulfillment_stage, which defaults to
	"Confirmed" on the field itself (sales/setup.py) regardless of how the
	document was created, so an unset check against it would never fire.

	Credit limit is NOT re-checked here -- ERPNext's own native Sales Order
	submit-time check already runs regardless of path (see sales.
	credit_limit's own module docstring); duplicating it here would just be a
	second copy of the same check. Catalog visibility/sellability are also not
	checked here, for the same reason: _priced_order_line/create_order don't
	check them either (see inquiry_api's own module docstring on ISS-2026-00644) --
	this hook validates what create_order validates, not more."""
	if doc.flags.get("dms_prevalidated"):
		return

	# An order pulled from Tally (a Proforma) was booked and priced there; the checks on what staff type here do
	# not apply to it. It still gets its stage history below, which picking and dispatch depend on.
	if not doc.get("tally_guid"):
		if not doc.customer_address:
			frappe.throw(_("A bill-to (billing) address is required."), frappe.ValidationError)
		if not doc.shipping_address_name:
			frappe.throw(_("A ship-to (shipping) address is required."), frappe.ValidationError)
		assert_address_belongs_to(doc.customer_address, "Customer", doc.customer)
		assert_address_belongs_to(doc.shipping_address_name, "Customer", doc.customer)
		if not doc.delivery_date:
			frappe.throw(_("Expected Dispatch is required."), frappe.ValidationError)

		from dms_erp.approvals.api import _discount_approval_threshold_pct

		threshold = _discount_approval_threshold_pct()
		for row in doc.items:
			if flt(row.discount_percentage) > threshold:
				frappe.throw(
					_("{0}'s discount needs Management approval -- press Discount > Submit for Approval.").format(row.item_code),
					frappe.ValidationError,
				)

		default_channel = auto_classify_channel(doc.customer, [{"item": row.item_code, "qty": row.qty} for row in doc.items])
		if doc.custom_order_channel and doc.custom_order_channel != default_channel:
			frappe.throw(
				_("Channel {0} differs from the auto-classified {1} -- channel overrides need to go through the staff app.").format(
					doc.custom_order_channel, default_channel
				),
				frappe.ValidationError,
			)

	if not doc.get("custom_stage_history"):
		now = now_datetime()
		created_note = (
			_("Converted from {0}").format(doc.custom_source_ref)
			if doc.custom_source_ref
			else _("Created directly, no source Inquiry/Quotation")
		)
		doc.custom_source_type = doc.custom_source_type or ("Inquiry" if doc.custom_source_ref else "Direct")
		doc.custom_order_channel = doc.custom_order_channel or default_channel
		doc.custom_fulfillment_stage = "Confirmed"
		doc.append("custom_stage_history", {"stage": "Created", "at": now, "by": frappe.session.user, "note": created_note})
		doc.append("custom_stage_history", {"stage": "Confirmed", "at": now, "by": frappe.session.user, "note": None})


def _priced_order_line(item: str, dealer: str, line: dict, default_delivery_date, lenient: bool = False) -> dict:
	"""discount_percentage (0-100, optional) only ever scales down the server-
	resolved dealer-tier rate -- it's never a substitute for it. price_list_rate
	keeps the undiscounted rate on the row (native Sales Order Item field, same
	as ERPNext's own discount UI) so the discount is always auditable against
	what the dealer's tier actually approved. delivery_date (optional) overrides
	the order-level expected_dispatch for just this line -- a part shipment on a
	different date than the rest of the order.

	`lenient` is for saving a DRAFT (same rule as quotation_api._priced_items): an item with no
	approved price is saved at 0 and the batch / stock checks are skipped. Submitting the draft
	re-prices every line through here without `lenient`, so the same checks and messages apply
	before anything is reserved."""
	price_list_rate = get_price_for_dealer(item, dealer)
	unpriced = price_list_rate is None
	if unpriced:
		# Same rule as a quotation (quotation_api._priced_items): staff may order an item that has no approved
		# dealer price at a rate they type, and the rate is gated for approval like any typed rate. The order form
		# has a Rate box, but the server refused the order whatever was typed in it. No rate: still refused.
		typed = line.get("rate")
		if not lenient and (typed in (None, "") or float(typed) <= 0):
			frappe.throw(_("{0} has no approved dealer price yet.").format(item), frappe.ValidationError)
		price_list_rate = 0
	discount_pct = float(line.get("discount_percentage") or 0)
	if not 0 <= discount_pct <= 100:
		frappe.throw(_("Discount for {0} must be between 0 and 100%.").format(item), frappe.ValidationError)
	# No discount -> pass the approved rate through byte-for-byte, same as before
	# discount existed here; only an actual discount introduces new rounding.
	rate = round_half_up(price_list_rate * (1 - discount_pct / 100), 2) if discount_pct else price_list_rate
	from dms_erp.sales.quotation_api import _typed_rate

	typed_rate = _typed_rate(item, line, discount_pct, unpriced=unpriced)
	if typed_rate is not None:
		rate = typed_rate  # BRD C.11 #3, gated before creation (see create_order)
		if unpriced:
			# The typed rate is the base for a priced-by-hand line, kept as the price list rate so a discount
			# comes off it and a reload shows the same line instead of repricing it from 0.
			price_list_rate = typed_rate
			rate = round_half_up(typed_rate * (1 - discount_pct / 100), 2)

	# ISS-2026-00712 -- a dealer may ask for a specific batch instead of leaving
	# it on Auto. Checked against real on-hand stock at order time so a doomed
	# choice is rejected immediately rather than only failing later at dispatch;
	# _resolve_delivery_picks re-checks it again at dispatch time regardless,
	# since stock can move between order and dispatch.
	preferred_batch_no = line.get("preferred_batch_no") or None
	if lenient:
		pass
	elif preferred_batch_no:
		from dms_erp.warehouse.utils import all_batches

		available = next((b["boxes"] for b in all_batches(item) if b["batchNumber"] == preferred_batch_no), 0)
		if available < line["qty"]:
			frappe.throw(
				_("Batch {0} only has {1} boxes of {2} on hand -- not enough for the {3} requested.").format(
					preferred_batch_no, available, item, line["qty"]
				),
				frappe.ValidationError,
			)
	elif not line.get("damaged_stock"):
		# BRD C.3.1 -- "stock is reserved on confirmation": a line left on Auto must
		# actually be covered by what's still free, not just what's physically on
		# hand -- another dealer's own open (not yet Dispatched/Delivered/
		# Cancelled) order may already have a claim on some of it. Damaged-stock
		# lines skip this: they draw from the Damages Bay, a separate pool
		# available_to_promise already excludes, not this one. A specific
		# preferred_batch_no skips this too -- it already got its own, more
		# precise check above (that batch's own on-hand qty), not the item-wide one.
		#
		# Client decision, 6 Nov 2026: an item that's never had any stock at all
		# (sellable_stock_for_item == 0) is a genuine backorder, not a double-
		# booking -- it stays orderable, same as it always has been (an Inquiry
		# can already be raised the same way, "Out of Stock" status, no block).
		# This check only ever fires once the item has real stock that's already
		# spoken for by someone else's open order.
		from dms_erp.warehouse.utils import (
			available_to_promise,
			sellable_stock_for_item,
		)

		total = sellable_stock_for_item(item)
		free = available_to_promise(item)
		if total > 0 and free < line["qty"]:
			frappe.throw(
				_("{0} only has {1} available -- the rest is already committed to another open order.").format(
					item, free
				),
				frappe.ValidationError,
			)

	return {
		"item_code": item,
		"qty": line["qty"],
		"price_list_rate": price_list_rate,
		"discount_percentage": discount_pct,
		"rate": rate,
		"delivery_date": line.get("delivery_date") or default_delivery_date,
		# Sheet 7.8 -- only set when the line was actually entered in a non-Box unit
		# (see catalog.utils.normalize_order_line_uoms); None/None for a plain box order.
		"custom_entered_qty": line.get("entered_qty"),
		"custom_entered_uom": line.get("entered_uom"),
		# ISS-2026-00678 -- same field/meaning as quotation_api._priced_items' own; read by
		# picking_api.ensure_pick_tasks to route this line to a Damages Bay.
		"custom_damaged_stock": bool(line.get("damaged_stock")),
		"custom_preferred_batch_no": preferred_batch_no,
	}


def _create_order(
	dealer: str,
	lines: list[dict],
	expected_dispatch,
	customer_address: str,
	shipping_address_name: str,
	inquiry: str | None = None,
	channel: str | None = None,
	customer_po: str | None = None,
	taxes_and_charges: str | None = None,
	draft: bool = False,
	draft_order: str | None = None,
	payment_terms: str | None = None,
	freight: float | None = None,
	delivery_pincode: str | None = None,
) -> dict:
	"""`draft` saves the order without submitting it (create_order's `save_as_draft`). `draft_order`
	names an existing draft to fill with these lines/header and submit IN PLACE rather than
	building a new Sales Order -- what submit_draft_order does, through create_order's full gates.
	Being a plain kwarg, it survives the JSON round trip an Approval Request makes, so a draft whose
	submit needed Management's approval is the same draft that gets submitted once approved.

	Unguarded core of create_order -- also called directly by
	sales.dealer_portal_api.convert_to_order, whose own DMS Dealer session (scoped
	to its own dealer identity) is the authorization for that path, not
	ORDER_WRITE_ROLES. `customer_po` (BRD C.13.1 — the dealer's own PO number) sets
	the native Sales Order.po_no and closes the source Inquiry (BRD C.3.1) when
	there is one. `inquiry` is optional -- a staff-raised order with no prior
	Inquiry/Quotation behind it (a walk-in or phone sale) is source_type "Direct",
	same rate/catalog rules as any other order, just nothing to close on creation.
	`taxes_and_charges` (optional) names an existing Sales Taxes and Charges
	Template -- see sales.utils.apply_tax_template; left unset, the order is
	simply untaxed, same as any ERPNext site with no GST template configured.

	`customer_address`/`shipping_address_name` (BRD C.3.3) are mandatory on every
	order, not just interstate/site deliveries -- the BRD says "mandatory" with no
	qualifier, and you can't know an order is interstate without the address
	already captured, so partial enforcement would be circular. Both must be a
	real Address already on file for `dealer` (sales.utils.
	assert_address_belongs_to) -- never silently created here. A "site delivery"
	is simply shipping_address_name != customer_address; no separate flag needed.

	`channel` here is always already resolved (never None) -- create_order (the
	whitelisted wrapper) resolves and gates it before this ever runs; only
	dealer_portal_api.convert_to_order still calls this directly with channel
	unset, since a dealer's self-service order was never a BRD C.11#6 override
	candidate in the first place."""
	if not lines:
		frappe.throw(_("At least one line is required."), frappe.ValidationError)
	if not customer_address:
		frappe.throw(_("A bill-to (billing) address is required."), frappe.ValidationError)
	if not shipping_address_name:
		frappe.throw(_("A ship-to (shipping) address is required."), frappe.ValidationError)
	assert_address_belongs_to(customer_address, "Customer", dealer)
	assert_address_belongs_to(shipping_address_name, "Customer", dealer)
	if channel is None:
		channel = auto_classify_channel(dealer, lines)

	items = [_priced_order_line(line["item"], dealer, line, expected_dispatch, lenient=draft) for line in lines]

	if draft_order:
		# Saving a draft may move it to another dealer; submitting it may not.
		so = _load_draft_order(draft_order, None if draft else dealer)
		if so.customer != dealer:
			_change_draft_dealer(so, dealer)
		so.update(
			{
				"transaction_date": today(),
				"delivery_date": expected_dispatch,
				"po_no": customer_po,
				"customer_address": customer_address,
				"shipping_address_name": shipping_address_name,
			}
		)
		so.items = []
		for item in items:
			so.append("items", item)
		# apply_tax_template leaves an existing tax table alone; start from empty so a changed
		# template (or none) is what the order ends up with.
		so.taxes = []
		so.taxes_and_charges = None
		# Due dates counted from the day it was drafted could now fall before the order date.
		reset_schedule(so)
	else:
		so = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": dealer,
				"company": default_company(),
				"transaction_date": today(),
				"delivery_date": expected_dispatch,
				"po_no": customer_po,
				"customer_address": customer_address,
				"shipping_address_name": shipping_address_name,
				"items": items,
			}
		)
	if freight is not None:
		so.custom_freight = flt(freight)
	if delivery_pincode is not None:
		so.custom_delivery_pincode = delivery_pincode.strip()
	apply_tax_template(so, resolve_tax_template_arg(dealer, taxes_and_charges))
	apply_terms(so, payment_terms)

	order = finalize_new_order(
		so, source_type="Inquiry" if inquiry else "Direct", source_ref=inquiry, channel=channel, draft=draft
	)
	# The source Inquiry is only closed when the order is really placed, not when it's drafted.
	if inquiry and not draft:
		values = {"status": "Converted to Order", "linked_sales_order": order["id"]}
		if customer_po:
			values["customer_po"] = customer_po
		frappe.db.set_value("Inquiry", inquiry, values)

	return order


@frappe.whitelist(methods=["POST"])
def create_order(
	dealer: str,
	lines: list[dict],
	expected_dispatch,
	customer_address: str,
	shipping_address_name: str,
	inquiry: str | None = None,
	channel: str | None = None,
	customer_po: str | None = None,
	taxes_and_charges: str | None = None,
	save_as_draft: bool = False,
	draft_order: str | None = None,
	payment_terms: str | None = None,
	freight: float | None = None,
	delivery_pincode: str | None = None,
):
	"""`save_as_draft` saves the order without submitting it, same as the Quotation Builder's
	Save as draft: no approval gates, no price/stock checks, no stock reserved, the Inquiry is not
	closed. Everything skipped runs when the draft is submitted (submit_draft_order), which comes
	back through here with `draft_order` set so every gate below applies unchanged.

	Direct Inquiry -> Order conversion (no Quotation, no retail markup — matches
	how o1/o4/o6 in the frontend's seed data go straight from Inquiry to Order at
	plain approved dealer-price rates). The Quotation-sourced path is
	quotation_api.convert_to_order.

	`inquiry` left unset creates a standalone order with no Inquiry/Quotation
	behind it (source_type "Direct") -- a walk-in or phone sale a dealer never
	raised a formal enquiry for. `customer_po` is the caller's PO number
	reference, same field an inquiry-sourced order sets via its own PO.

	`channel` left unset auto-classifies from the dealer's type / item Series
	thresholds (BRD C.4.3); passing one explicitly (including "Retail") is the
	audit-locked manual override (BRD C.11 trigger #6) -- an unauthorized caller
	gets `{"approvalRequired": True, "approval": {...}}` back instead of a
	serialized order, and the Sales Order isn't created until Management approves
	the queued Approval Request (see sales.order_channel.gate_channel_override).

	Each line in `lines` may carry `discount_percentage` (0-100) and/or
	`delivery_date` -- see _priced_order_line. A line whose discount is above
	`DMS Sales Settings.discount_approval_threshold_pct` (0 by default -- see
	approvals.api.gate_discount_over_price_list) is BRD C.11 trigger #4 and
	gates the same way channel override does.
	So does a dealer whose committed order value (this order's own estimated
	value included) would exceed their configured credit limit (BRD C.11
	trigger #1 -- see sales.credit_limit.gate_credit_limit). `taxes_and_charges`
	names an existing Sales Taxes and Charges Template; see
	sales.utils.apply_tax_template.

	A line may also carry `uom` (sheet 7.8 -- Box/Pcs/Sqft/Sqm/Kg/Gram; Box when
	left unset), converted to boxes by normalize_order_line_uoms before anything
	else -- channel classification, the credit-limit estimate, pricing -- ever
	sees `qty`, since every one of those is a box-qty rule.

	`freight` is before GST (sales/freight.py). Left unset, a draft keeps the freight it has."""
	_assert_can_manage_orders()
	if not lines:
		frappe.throw(_("At least one line is required."), frappe.ValidationError)
	lines = normalize_order_line_uoms(lines)

	default_channel = auto_classify_channel(dealer, lines)
	resolved_channel = channel if channel is not None else default_channel

	create_kwargs = dict(
		dealer=dealer,
		lines=lines,
		expected_dispatch=expected_dispatch,
		customer_address=customer_address,
		shipping_address_name=shipping_address_name,
		inquiry=inquiry,
		channel=resolved_channel,
		customer_po=customer_po,
		taxes_and_charges=taxes_and_charges,
	)
	if draft_order:
		# Only when submitting a draft, so an ordinary create's approval payload is unchanged.
		create_kwargs["draft_order"] = draft_order
	if payment_terms is not None and (payment_terms or draft_order):
		held = (
			frappe.db.get_value("Sales Order", draft_order, ["customer", "payment_terms_template"]) if draft_order else None
		)
		# Terms already on the draft are only a given while it stays with the same dealer.
		assert_may_choose(dealer, payment_terms, current=held[1] if held and held[0] == dealer else None)
		create_kwargs["payment_terms"] = payment_terms
	if draft_order and freight is None:
		# So the credit-limit estimate counts the freight the draft already carries.
		freight = flt(frappe.db.get_value("Sales Order", draft_order, "custom_freight")) or None
	if freight is not None and (flt(freight) or draft_order):
		create_kwargs["freight"] = flt(freight)
	if delivery_pincode is not None and (delivery_pincode or draft_order):
		create_kwargs["delivery_pincode"] = delivery_pincode

	if sbool(save_as_draft):
		return _create_order(**create_kwargs, draft=True)

	def _create_after_duplicate_gate(**kwargs):
		# Client request, 12 Nov 2026 -- innermost gate, nested same as the others:
		# see sales.duplicate_order's own module docstring for why this is narrower
		# than (and doesn't replace) BRD C.2.4's own 7-day duplicate-inquiry hint.
		from dms_erp.sales.duplicate_order import gate_duplicate_order

		return gate_duplicate_order(
			dealer=kwargs["dealer"],
			lines=kwargs["lines"],
			create_fn=_create_order,
			create_kwargs=kwargs,
		)

	def _create_after_discount_gate(**kwargs):
		# BRD C.7.3/C.11#4: see quotation_api.create_quotation's own copy of this
		# nested gate for why it's nested inside the other gates rather than
		# checked separately.
		from dms_erp.approvals.api import gate_discount_over_price_list

		return gate_discount_over_price_list(
			reference_doctype="Sales Order",
			lines=kwargs["lines"],
			create_fn=_create_after_duplicate_gate,
			create_kwargs=kwargs,
		)

	def _create_after_credit_gate(**kwargs):
		from dms_erp.sales.credit_limit import gate_credit_limit

		return gate_credit_limit(
			dealer=kwargs["dealer"],
			additional_value=_estimate_order_value(kwargs["dealer"], kwargs["lines"]) + flt(kwargs.get("freight")),
			reference_doctype="Sales Order",
			applier_action="create_order",
			create_fn=_create_after_discount_gate,
			create_kwargs=kwargs,
		)

	return gate_channel_override(
		requested_channel=resolved_channel,
		default_channel=default_channel,
		reference_doctype="Sales Order",
		create_fn=_create_after_credit_gate,
		create_kwargs=create_kwargs,
	)


def _load_draft_order(order: str, dealer: str | None = None):
	doc = frappe.get_doc("Sales Order", order)
	if doc.docstatus != 0:
		frappe.throw(_("{0} is not a draft any more.").format(order), frappe.ValidationError)
	if dealer and doc.customer != dealer:
		frappe.throw(_("{0} is a draft for {1}, not {2}.").format(order, doc.customer, dealer), frappe.ValidationError)
	return doc


def _change_draft_dealer(so, dealer: str):
	"""Moves a draft order to another dealer. What described the old one is cleared so ERPNext refills
	it; the caller replaces the lines (re-priced for the new dealer), addresses, tax and terms. An
	order from an enquiry or quotation stays with the dealer who asked."""
	if so.get("custom_source_type") in ("Inquiry", "Quotation"):
		frappe.throw(
			_("{0} comes from {1} {2}, so its dealer can't be changed. Raise a new order instead.").format(
				so.name, so.custom_source_type, so.custom_source_ref
			),
			frappe.ValidationError,
		)
	so.customer = dealer
	for field in (
		"customer_name", "title", "address_display", "shipping_address", "contact_person", "contact_display",
		"contact_mobile", "contact_email", "customer_group", "territory", "tax_category", "billing_address_gstin",
		"place_of_supply", "gst_category", "payment_terms_template",
	):
		if so.meta.has_field(field):
			so.set(field, None)
	so.set("payment_schedule", [])
	so.title = so.customer_name = frappe.db.get_value("Customer", dealer, "customer_name")


def _draft_order_lines(doc) -> list[dict]:
	"""The draft's lines back in create_order's own `lines` shape. A rate is carried over only
	when it isn't simply the price-list rate less the line's discount, i.e. when staff typed it
	(BRD C.11 #3) -- so submitting re-prices everything else from today's dealer price and still
	sends a typed rate through the discount gate."""
	lines = []
	for row in doc.items:
		line = {
			"item": row.item_code,
			"qty": row.qty,
			"discount_percentage": row.discount_percentage or 0,
			"delivery_date": row.delivery_date,
			"entered_qty": row.get("custom_entered_qty"),
			"entered_uom": row.get("custom_entered_uom"),
			"damaged_stock": bool(row.get("custom_damaged_stock")),
			"preferred_batch_no": row.get("custom_preferred_batch_no"),
		}
		computed = round(flt(row.price_list_rate) * (1 - flt(row.discount_percentage) / 100), 2)
		if not row.discount_percentage and flt(row.rate) > 0 and abs(flt(row.rate) - computed) > 0.005:
			line["rate"] = row.rate
		lines.append(line)
	return lines


def _refuse_amendment(doc):
	"""An amendment is edited through document_api, which keeps its links to what it amends and
	stops edits while it waits for approval; the order builder would do neither."""
	if doc.amended_from:
		frappe.throw(
			_("{0} is an amendment: edit it from the cancelled order {1}.").format(doc.name, doc.amended_from),
			frappe.ValidationError,
		)


@frappe.whitelist(methods=["POST", "PUT"])
def update_draft_order(
	order: str,
	lines: list[dict],
	expected_dispatch,
	customer_address: str,
	shipping_address_name: str,
	customer_po: str | None = None,
	taxes_and_charges: str | None = None,
	channel: str | None = None,
	payment_terms: str | None = None,
	freight: float | None = None,
	delivery_pincode: str | None = None,
	dealer: str | None = None,
):
	"""Saves a draft order in place from the order builder (reopened with ?draft=). Same rules as
	saving a new draft: no approval gates, no price/stock checks. The dealer can be changed unless the
	order came from an enquiry (see _change_draft_dealer); the source can't change."""
	_assert_can_manage_orders()
	doc = _load_draft_order(order)
	_refuse_amendment(doc)
	if doc.custom_source_type == "Quotation":
		# Rebuilding it would re-price every line from today's dealer price and lose what was quoted.
		frappe.throw(
			_("{0} carries the prices of quotation {1}, so it can't be rebuilt here. Submit it as it is.").format(order, doc.custom_source_ref),
			frappe.ValidationError,
		)
	inquiry = doc.custom_source_ref if doc.custom_source_type == "Inquiry" else None
	return create_order(
		dealer=dealer or doc.customer,
		lines=lines,
		expected_dispatch=expected_dispatch,
		customer_address=customer_address,
		shipping_address_name=shipping_address_name,
		inquiry=inquiry,
		channel=channel,
		customer_po=customer_po,
		taxes_and_charges=taxes_and_charges,
		save_as_draft=True,
		draft_order=order,
		payment_terms=payment_terms,
		freight=freight,
		delivery_pincode=delivery_pincode,
	)


@frappe.whitelist(methods=["POST"])
def submit_draft_order(order: str):
	"""Places a draft order: exactly what Create order does for a new one -- today's prices, the
	stock / batch checks, then the channel, credit-limit, discount and duplicate-order gates -- but
	the draft itself is what gets submitted, not a copy. If a gate needs Management's approval, the
	draft stays a draft and the approval, once given, submits this same draft."""
	_assert_can_manage_orders()
	doc = _load_draft_order(order)
	if doc.amended_from:
		from dms_erp.document_api import submit_amendment

		return submit_amendment("Sales Order", order)
	if not doc.items:
		frappe.throw(_("Add at least one line before submitting."), frappe.ValidationError)
	if doc.custom_source_type == "Quotation" and doc.custom_source_ref:
		# A draft made from a quotation keeps the quoted prices: submitted in place through the conversion's
		# own gate (credit limit), not re-priced like an order built by hand.
		from dms_erp.sales.quotation_api import convert_to_order

		return convert_to_order(doc.custom_source_ref)
	inquiry = doc.custom_source_ref if doc.custom_source_type == "Inquiry" else None
	# An explicit channel is the audited override (BRD C.11 #6); only pass one if the draft's
	# channel differs from what the order would be classified as anyway.
	lines = _draft_order_lines(doc)
	channel = doc.custom_order_channel
	if channel == auto_classify_channel(doc.customer, lines):
		channel = None
	return create_order(
		dealer=doc.customer,
		lines=lines,
		expected_dispatch=doc.delivery_date,
		customer_address=doc.customer_address,
		shipping_address_name=doc.shipping_address_name,
		inquiry=inquiry,
		channel=channel,
		customer_po=doc.po_no,
		taxes_and_charges=doc.taxes_and_charges or None,
		draft_order=order,
	)


def _estimate_order_value(dealer: str, lines: list[dict]) -> float:
	"""Pre-tax, pre-rounding approximate order value for the credit-limit gate
	(BRD C.11 trigger #1) -- the same kind of approximation dashboard.api.
	_credit_exposure_alerts already accepts for this app's whole credit-exposure
	signal (no Sales Invoice ledger exists to compute a true one from). Real
	per-line rate/rounding still happens in _priced_order_line at actual
	creation time; this is only ever used to decide whether to gate, never
	written anywhere."""
	total = 0.0
	for line in lines:
		price = get_price_for_dealer(line["item"], dealer) or 0
		discount_pct = float(line.get("discount_percentage") or 0)
		if line.get("rate") not in (None, ""):
			total += float(line["rate"]) * line["qty"]
			continue
		total += price * (1 - discount_pct / 100) * line["qty"]
	return total


@frappe.whitelist(methods=["POST", "PUT"])
def confirm_advance_payment(order: str, confirmed: bool = True, reason: str | None = None):
	"""BRD C.3.4 — interim manual gate ahead of the real VALS API integration
	(blocked on external credentials, not built here). No dealer-level "requires
	advance" concept exists in this app -- Management confirms (or reverses)
	per order, whenever, same as any other manual sign-off; advance_order_stage
	is what actually enforces it against Ready to Dispatch."""
	_assert_can_confirm_advance()

	frappe.db.set_value("Sales Order", order, "custom_advance_confirmed", 1 if confirmed else 0)
	# A one-click waiver of money the dealer owes left no trace of who did it or why. The reason is
	# optional here (the approvals replay and older callers send none) but the staff screen asks for one,
	# and the note goes on the order's own timeline either way.
	reason = (reason or "").strip()
	frappe.get_doc("Sales Order", order).add_comment(
		"Info",
		_("Advance payment {0} by {1}.{2}").format(
			_("confirmed manually") if confirmed else _("confirmation reversed"),
			frappe.session.user,
			f" {_('Reason')}: {reason}" if reason else "",
		),
	)
	return get_order(order)


@frappe.whitelist(methods=["POST", "PUT"])
def update_order_details(order: str, expected_dispatch=None, customer_po: str | None = None):
	"""BRD C.11's submit-freeze model: a submitted document is frozen except a short list
	of fields authorised users may change without cancelling -- the BRD's own example is
	the delivery date. Every order here is submitted the moment it's created (there's no
	draft phase), so this is the whole "edit a live order" path for those fields; changing
	items/quantities is a full amendment and is deliberately not offered (that goes through
	Approvals, not a direct edit).

	Only while the order hasn't left the warehouse (Confirmed/Picking/Ready to Dispatch):
	after Dispatched a new date or PO number would rewrite history. Both fields are
	allow_on_submit natively on Sales Order, so no schema change is involved.

	A line's own delivery date is moved along with the header only if it still equals the
	old header date -- a line the dealer committed to a specific date for is left alone,
	same rule _convert_to_order already applies when it fills line dates."""
	_assert_can_manage_orders()

	doc = frappe.get_doc("Sales Order", order)
	stage = doc.custom_fulfillment_stage
	if doc.docstatus != 1 or stage not in EDITABLE_DETAIL_STAGES:
		frappe.throw(
			_("{0} can only be edited while it is Confirmed, Picking or Ready to Dispatch (it is {1}).").format(order, stage),
			frappe.ValidationError,
		)

	changes = []
	if expected_dispatch:
		new_date = getdate(expected_dispatch)
		if new_date < getdate(today()):
			frappe.throw(_("Expected dispatch can't be in the past."), frappe.ValidationError)
		old_date = getdate(doc.delivery_date) if doc.delivery_date else None
		if old_date != new_date:
			for row in doc.items:
				if row.delivery_date and getdate(row.delivery_date) == old_date:
					row.delivery_date = new_date
			doc.delivery_date = new_date
			changes.append(_("Expected dispatch {0} -> {1}").format(old_date or "-", new_date))

	if customer_po is not None:
		new_po = customer_po.strip() or None
		if (doc.po_no or None) != new_po:
			changes.append(_("Dealer PO {0} -> {1}").format(doc.po_no or "-", new_po or "-"))
			doc.po_no = new_po

	if changes:
		doc.save(ignore_permissions=True)
		# A native timeline comment, not a custom_stage_history row: flow_api reads the latest
		# row per stage as "when the order reached that stage", so a same-stage edit row would
		# silently move that timestamp.
		doc.add_comment("Info", "; ".join(changes))
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def advance_order_stage(
	order: str,
	next_stage: str,
	note: str | None = None,
	vehicle: str | None = None,
	driver_mobile: str | None = None,
	delivery_mode: str | None = None,
	transporter: str | None = None,
	lr_no: str | None = None,
):
	"""Moving to "Cancelled" is BRD C.11 trigger #5 (amend/cancel of a submitted
	document is audit-locked) -- an unauthorized caller gets
	`{"approvalRequired": True, "approval": {...}}` back instead of the updated
	order, and the order isn't actually cancelled until Management approves it
	(see approvals.api.gate_authorized_action / APPLIERS). Every other forward
	step is unaffected -- that's routine fulfillment progress, not a
	cancellation.

	`vehicle`/`driver_mobile` (ISS-2026-00630) are optional on every forward step,
	not just "Dispatched" -- the actual vehicle/driver is sometimes known earlier
	(e.g. at Ready to Dispatch) and whoever's progressing the order can record it
	as soon as it's known rather than being forced to wait for a specific stage.

	`delivery_mode`/`transporter`/`lr_no` say *who* is carrying it: "Our Transporter"
	(a Transporter from the master, and one of that transporter's own vehicles) or
	"Dealer Own Vehicle" (a typed vehicle number, no transporter). They're optional
	here -- this endpoint predates them and other callers don't send them -- but the
	combination is checked when given, and the staff app's dispatch step requires it."""
	_assert_can_advance_stage(next_stage)

	if next_stage not in ORDER_STAGES:
		frappe.throw(_("Invalid stage: {0}").format(next_stage), frappe.ValidationError)

	doc = frappe.get_doc("Sales Order", order)
	if doc.docstatus == 0:
		frappe.throw(_("{0} is still a draft -- submit it before moving it on.").format(order), frappe.ValidationError)
	current = doc.custom_fulfillment_stage

	is_forward_step =current in FORWARD_FLOW and next_stage in FORWARD_FLOW and FORWARD_FLOW.index(next_stage) == FORWARD_FLOW.index(current) + 1
	is_cancel = next_stage == "Cancelled" and current != "Delivered" and current != "Cancelled"
	if not (is_forward_step or is_cancel):
		frappe.throw(_("Cannot move an order from {0} to {1}.").format(current, next_stage), frappe.ValidationError)

	if next_stage == "Ready to Dispatch":
		advance = advance_status_for_order(doc)
		if not advance["satisfied"]:
			frappe.throw(
				_("{0} needs an advance of {1} ({2}% under {3}); {4} received. Record the payment or have Management confirm it before Ready to Dispatch.").format(
					order, advance["required"], advance["percent"], advance["template"], advance["received"]
				),
				frappe.ValidationError,
			)

	if is_cancel:
		drop_ship.assert_order_cancellable(order)
		from dms_erp.approvals.api import gate_authorized_action

		return gate_authorized_action(
			trigger_type="Amend Or Cancel Submitted Document",
			reference_doctype="Sales Order",
			reference_name=order,
			reason=f"{frappe.session.user} is cancelling Sales Order {order} (was {current}).",
			action_fn=_cancel_order_action,
			action_kwargs=dict(order=order, note=note),
			applier_action="cancel",
		)

	if not is_cancel:
		mode = drop_ship.supply_mode(doc)
		if mode == "supplier":
			frappe.throw(
				_("The supplier delivers the whole of {0}. Mark it delivered on its supplier delivery order.").format(order),
				frappe.ValidationError,
			)
		if next_stage == "Delivered" and mode == "mixed":
			waiting = [row.item_code for row in doc.items if row.delivered_by_supplier and not drop_ship.is_delivered(row)]
			if waiting:
				frappe.throw(
					_("The supplier hasn't delivered {0} yet. Mark that supplier delivery order delivered first.").format(", ".join(waiting)),
					frappe.ValidationError,
				)

		# Before anything is written, like the picked check below: a bad vehicle should
		# leave the order as it was.
		vehicle = _check_transport(doc, delivery_mode, transporter, vehicle)

	if next_stage == "Dispatched":
		# Validated before anything is written: a blocked dispatch should leave the
		# order exactly as it was, not half-advanced with no stock movement to match.
		_assert_lines_ready_for_delivery(doc)

	doc.custom_fulfillment_stage = next_stage
	if vehicle:
		doc.custom_vehicle = vehicle
	if driver_mobile:
		doc.custom_driver_mobile = driver_mobile
	if delivery_mode:
		doc.custom_delivery_mode = delivery_mode
		# Switching to the dealer's own vehicle must not leave a stale transporter behind.
		doc.custom_outward_transporter = transporter if delivery_mode == "Our Transporter" else None
	if lr_no:
		doc.custom_lr_no = lr_no.strip()
	doc.append("custom_stage_history", {"stage": next_stage, "at": now_datetime(), "by": frappe.session.user, "note": note})
	doc.save(ignore_permissions=True)

	if next_stage == "Picking":
		from dms_erp.sales.picking_api import ensure_pick_tasks

		ensure_pick_tasks(order)
	elif next_stage == "Dispatched":
		_create_delivery_note(order)

	return _serialize(doc)


def _check_transport(doc, delivery_mode: str | None, transporter: str | None, vehicle: str | None) -> str | None:
	"""Returns the vehicle number to store (trimmed, upper-cased: a lorry number typed in
	lower case would not match the master's or an e-Way Bill's). Nothing given means
	nothing to check -- an order can still be moved forward before the carrier is known."""
	vehicle = (vehicle or "").strip().upper() or None
	if not delivery_mode:
		if transporter:
			frappe.throw(_("Say who carries it (Our Transporter or Dealer Own Vehicle) before naming a transporter."), frappe.ValidationError)
		return vehicle
	if delivery_mode not in DELIVERY_MODES:
		frappe.throw(_("Invalid delivery mode: {0}").format(delivery_mode), frappe.ValidationError)
	if delivery_mode == "Dealer Own Vehicle":
		if transporter:
			frappe.throw(_("A dealer's own vehicle has no transporter."), frappe.ValidationError)
		if not vehicle and not doc.get("custom_vehicle"):
			frappe.throw(_("Enter the dealer's vehicle number."), frappe.ValidationError)
		return vehicle
	if not transporter or not frappe.db.exists("Transporter", transporter):
		frappe.throw(_("Pick the transporter from the Transporter list."), frappe.ValidationError)
	if not vehicle:
		frappe.throw(_("Pick the transporter's vehicle."), frappe.ValidationError)
	own = {
		(v or "").strip().upper()
		for v in frappe.get_all("Transporter Vehicle", filters={"parent": transporter}, pluck="vehicle_number")
	}
	if vehicle not in own:
		frappe.throw(_("Vehicle {0} is not on {1}'s vehicle list.").format(vehicle, transporter), frappe.ValidationError)
	return vehicle


def _stamp_transport(target, so) -> None:
	"""Copies who-carried-it from the Sales Order onto its Delivery Note / Sales Invoice.
	vehicle_no / lr_no / transporter_name are the core fields india_compliance's e-Way Bill
	reads; the tally_* twins are what the invoice list, search and the Tally push already
	show, so the carrier appears there without a second place to look."""
	vehicle, lr_no = so.get("custom_vehicle"), so.get("custom_lr_no")
	mode = so.get("custom_delivery_mode")
	name = so.get("custom_outward_transporter") or ("Dealer's own vehicle" if mode == "Dealer Own Vehicle" else None)
	if not (vehicle or lr_no or name):
		return
	target.vehicle_no = vehicle
	target.lr_no = lr_no
	target.transporter_name = name
	carrier = so.get("custom_outward_transporter")
	supplier = frappe.db.get_value("Transporter", carrier, "supplier") if carrier else None
	if supplier:
		# The e-Way Bill takes the transporter from the Supplier, not from this app's fleet master.
		target.transporter = supplier
		target.gst_transporter_id = frappe.db.get_value("Supplier", supplier, "gst_transporter_id")
	target.tally_vehicle_no = vehicle
	target.tally_lr_no = lr_no
	target.tally_transporter = name


def _assert_lines_ready_for_delivery(doc) -> None:
	"""Every Sales Order line needs a Pick Task that's actually Picked -- staff's own
	"Mark picked" confirmation (picking.tsx) -- before dispatch can post a real stock
	movement against it. `suggested_bay` starts as ensure_pick_tasks's guess (the bay holding
	the most of the item) and is whatever the picker left or changed it to by "Mark picked" --
	_resolve_delivery_picks draws from that bay/batch first, and from real on-hand stock for
	whatever it cannot cover.
	A line with no Pick Task, or one not yet Picked, blocks the move rather than
	silently skipping the stock effect of a real dispatch."""
	picked = set(
		frappe.get_all("Pick Task", filters={"sales_order": doc.name, "status": "Picked"}, pluck="sales_order_item")
	)
	missing = [row.item_code for row in doc.items if not row.delivered_by_supplier and row.name not in picked]
	if missing:
		frappe.throw(
			_("{0} has {1} not yet marked picked -- confirm picking before dispatch.").format(doc.name, ", ".join(missing)),
			frappe.ValidationError,
		)


def _resolve_delivery_picks(
	item: str,
	qty: float,
	preferred_batch_no: str | None = None,
	picked_bay: str | None = None,
	picked_batch: str | None = None,
) -> list[tuple[str, str, float]]:
	"""Which bay(s)+batch(es) a Delivery Note line should actually draw `qty` of
	`item` from. Reads the same ground truth the Stock View page already uses
	(warehouse.utils.list_stock_lots) rather than Pick Task's own `suggested_bay`,
	which is only ever an unconfirmed initial guess (see
	_assert_lines_ready_for_delivery).

	ISS-2026-00712: used to only auto-resolve the unambiguous case (exactly one
	bay+batch with enough on hand alone) and refuse anything split, telling staff
	to manually consolidate picking first. Now actually draws from more than one
	lot when it has to -- largest lot first, same greedy rule warehouse.utils.
	suggest_batch_combination already applies to the WhatsApp quoting flow, now
	actually used at dispatch instead of just suggested there. Returns one
	(bay, batch, qty) tuple per lot drawn from -- a single-element list for the
	still-common case where one lot alone covers it.

	A dealer's own preferred_batch_no (set at order time, see _priced_order_line)
	is honoured first: every lot of that exact batch, across whichever bays it's
	split over, drawn the same greedy way, large enough combined or not -- never
	silently spilling into a different batch the dealer didn't choose. Re-checked
	here even though _priced_order_line already checked it at order time, since
	stock can move between order and dispatch.

	`picked_bay` / `picked_batch` are what the picker recorded on the line's Pick Task. Dispatch used
	to ignore them and draw largest lot first, so the Delivery Note could name a bay the boxes were
	never taken from. The picked lot now goes first and only what it cannot cover spills to the
	largest-first rule -- never refused for a short lot, because the picker's bay may simply hold less
	than the order needs. The dealer's preferred batch still wins over the picker's: a dealer who chose
	a batch is never given a different one just because the picker's task names another."""
	from dms_erp.warehouse.utils import list_stock_lots

	lots = [l for l in list_stock_lots(item=item) if l["boxes"] > 0]
	if preferred_batch_no:
		lots = [l for l in lots if l["batchNumber"] == preferred_batch_no]

	def _is_pickers_lot(lot) -> bool:
		if not (picked_bay or picked_batch):
			return False
		return (not picked_bay or lot["bayId"] == picked_bay) and (not picked_batch or lot["batchNumber"] == picked_batch)

	lots = sorted(lots, key=lambda l: (not _is_pickers_lot(l), -l["boxes"]))
	picks: list[tuple[str, str, float]] = []
	remaining = qty
	for lot in lots:
		if remaining <= 0:
			break
		take = min(lot["boxes"], remaining)
		picks.append((lot["bayId"], lot["batchNumber"], take))
		remaining -= take

	if remaining > 0:
		if preferred_batch_no:
			frappe.throw(
				_("Batch {0} only has {1} of the {2} boxes of {3} needed -- pick a different batch or switch this line to Auto.").format(
					preferred_batch_no, qty - remaining, qty, item
				),
				frappe.ValidationError,
			)
		frappe.throw(
			_("Only {0} of the {1} boxes of {2} needed are on hand across every bay/batch -- check stock before dispatching.").format(
				qty - remaining, qty, item
			),
			frappe.ValidationError,
		)
	return picks


def _create_delivery_note(order: str) -> dict:
	"""BRD C.3.1 / Figure 4 -- "if stock is available it converts to delivery [...]":
	the real stock-decrement event for this order, which nothing in this app's order
	lifecycle had ever actually posted (Bin.actual_qty only ever went up, via
	allocation_api's Purchase Receipt at inward, never down for a sale going out).
	Posted automatically the instant an order reaches Dispatched (see
	advance_order_stage) -- the same "the real stock-effecting event happens on its
	own, not a separate manual step staff can forget" pattern allocation_api already
	uses for receipt, rather than a second button for staff to remember to click.

	Uses ERPNext's own Sales Order -> Delivery Note mapper (ERPNext's actual
	stock-ledger-posting document) so items/rates are carried over from the
	already-approved order, never re-derived; each line's warehouse and batch come
	from _resolve_delivery_picks (every line must already be Picked -- see
	_assert_lines_ready_for_delivery, called first).

	ISS-2026-00712 -- a mapped row that needs more than one (bay, batch) pick to
	cover its qty becomes that many Delivery Note Item rows instead of one, each a
	straight slice of the original row (rate/item unchanged, only qty/warehouse/
	batch_no differ per slice -- it's the same order line, just physically drawn
	from more than one lot). Built via each row's own as_dict() minus the system
	fields ERPNext assigns fresh on insert/append, the same pattern
	create_consolidated_sales_invoice already uses for the identical problem on
	Sales Invoice Item rows. Final amounts are never hand-summed here -- only
	ERPNext's own calculate_taxes_and_totals, re-run after the split, derives
	them."""
	doc = frappe.get_doc("Sales Order", order)
	_assert_lines_ready_for_delivery(doc)

	# Who may dispatch was decided before this point (the role gate, every line picked). Building and posting
	# the note then reads the Sales Order, Customer, addresses, Items and accounts, and ERPNext checks a read
	# right on each as the signed-in user -- rights a warehouse user does not hold and should not be given just
	# so a dispatch can post. So it runs as the system, and the note is then stamped with the person who
	# dispatched, so its owner is still them.
	user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		dn = _build_delivery_note(doc)
		# Checked above (advance, picked), so the guard on hand-made delivery notes has nothing to add.
		dn.flags.dms_prevalidated = True
		dn.insert(ignore_permissions=True)
		dn.submit()
	finally:
		frappe.set_user(user)
	if user != "Administrator":
		frappe.db.set_value("Delivery Note", dn.name, {"owner": user, "modified_by": user}, update_modified=False)
	return {"id": dn.name}


def guard_native_delivery_note(doc, method=None):
	"""Delivery Note `before_submit` hook (hooks.py), for ERPNext's own "Create > Delivery Note" button
	on a Sales Order in ERP Desk. That route skips everything Dispatch checks -- the advance, that every
	line is picked, the bay and batch the goods leave from -- and leaves the order at Confirmed in the
	staff app although its goods have gone. Refused rather than patched up afterwards: the order's
	Dispatch action (also on the Sales Order form in Desk, public/js/dms_order_actions.js) posts the same
	note with those rules applied and moves the order on. Once an order is Dispatched or Delivered a
	further note against it (a second delivery) is a plain ERPNext document and passes, as does a
	return. `flags.dms_prevalidated` is set by _create_delivery_note, the one app path that has already
	made those checks."""
	if doc.flags.get("dms_prevalidated") or doc.get("is_return"):
		return
	for order in sorted({row.against_sales_order for row in doc.items if row.get("against_sales_order")}):
		stage = frappe.db.get_value("Sales Order", order, "custom_fulfillment_stage")
		if stage in ("Dispatched", "Delivered"):
			continue
		frappe.throw(
			_("{0} is {1}. Use Dispatch on the order to post its delivery note: it checks the advance and that every line is picked, takes the stock from the bays it was picked from, and moves the order on.").format(
				order, stage
			),
			frappe.ValidationError,
		)


def _build_delivery_note(doc):
	"""The unsaved Delivery Note of an order: ERPNext's mapping, split by the bays and batches the
	goods will be drawn from. Shared with preview_delivery_note, so what is shown before Dispatch
	is what Dispatch posts."""
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	dn = make_delivery_note(doc.name)
	mapped_rows = list(dn.items)
	dn.items = []
	for row in mapped_rows:
		preferred_batch_no = (
			frappe.db.get_value("Sales Order Item", row.so_detail, "custom_preferred_batch_no") if row.so_detail else None
		)
		picked = (
			frappe.db.get_value(
				"Pick Task",
				{"sales_order": doc.name, "sales_order_item": row.so_detail, "status": "Picked"},
				["suggested_bay", "batch_no"],
				as_dict=True,
			)
			if row.so_detail
			else None
		)
		picks = _resolve_delivery_picks(
			row.item_code,
			row.qty,
			preferred_batch_no,
			picked_bay=picked.suggested_bay if picked else None,
			picked_batch=picked.batch_no if picked else None,
		)
		row_fields = {k: v for k, v in row.as_dict().items() if k not in _MAPPED_ITEM_ROW_SYSTEM_FIELDS}
		for bay, batch, pick_qty in picks:
			split_fields = dict(row_fields)
			split_fields["qty"] = pick_qty
			split_fields["warehouse"] = bay
			split_fields["batch_no"] = batch
			dn.append("items", split_fields)

	_stamp_transport(dn, doc)
	dn.run_method("calculate_taxes_and_totals")
	return dn


def _document_preview(doc) -> dict:
	"""An unsaved Delivery Note or Sales Invoice, as the staff app's form shows it."""
	bays = dict(
		frappe.get_all(
			"Warehouse",
			filters={"name": ["in", [row.warehouse for row in doc.items if row.get("warehouse")] or [""]]},
			fields=["name", "custom_bay_code"],
			as_list=True,
		)
	)
	return {
		"customer": doc.customer,
		"customerName": doc.get("customer_name"),
		"customerGstin": dealer_gstin(doc.customer, doc.get("billing_address_gstin")),
		"billingAddress": doc.get("address_display") or None,
		"shippingAddress": doc.get("shipping_address") or None,
		"company": doc.company,
		"companyGstin": doc.get("company_gstin") or None,
		"placeOfSupply": dealer_place_of_supply(doc),
		"poNumber": doc.get("po_no") or None,
		"paymentTerms": doc.get("payment_terms_template") or None,
		"dueDate": doc.get("due_date"),
		"currency": doc.currency,
		"items": [
			{
				"line": row.get("dn_detail") or row.get("so_detail"),
				"salesOrder": row.get("sales_order") or row.get("against_sales_order"),
				"itemCode": row.item_code,
				"itemName": row.item_name,
				"hsn": row.get("gst_hsn_code") or None,
				"qty": row.qty,
				"uom": row.uom,
				"rate": row.rate,
				"amount": row.amount,
				"bay": bays.get(row.get("warehouse")) or row.get("warehouse"),
				"batchNo": row.get("batch_no") or None,
			}
			for row in doc.items
		],
		"taxes": [
			{"description": t.description or t.account_head, "rate": t.rate, "amount": t.tax_amount} for t in doc.taxes or []
		],
		"netTotal": doc.net_total,
		"taxTotal": doc.total_taxes_and_charges,
		"roundingAdjustment": doc.get("rounding_adjustment") or 0,
		"roundedTotal": doc.get("rounded_total") or doc.grand_total,
		"advance": advance_of(doc),
	}


@frappe.whitelist(methods=["GET"])
def preview_delivery_note(order: str):
	"""What moving the order to Dispatched would post, without posting it. `reason` says why it
	can't be dispatched yet; the lines are then shown as ordered, without bays and batches."""
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	_assert_can_manage_orders()
	doc = frappe.get_doc("Sales Order", order)
	reason = None
	if doc.custom_fulfillment_stage != "Ready to Dispatch":
		reason = _("{0} is {1}. It can be dispatched once it is Ready to Dispatch.").format(
			order, doc.custom_fulfillment_stage or _("a draft")
		)
	dn = None
	if not reason:
		try:
			_assert_lines_ready_for_delivery(doc)
			dn = _build_delivery_note(doc)
		except frappe.ValidationError as e:
			reason = str(e)
			frappe.clear_last_message()
	if dn is None:
		dn = make_delivery_note(order) if doc.docstatus == 1 else None
	return {"reason": reason, **(_document_preview(dn) if dn is not None else {})}


def reopen_inquiry_of(order: str) -> None:
	"""A cancelled order must not leave its Inquiry saying "Converted to Order": the dealer's request is
	live again and staff would never see it in the Open list. The link to the cancelled order stays as the
	record (an amendment re-points it, see desk_rules.on_submit), only the status goes back."""
	for inquiry in frappe.get_all("Inquiry", filters={"linked_sales_order": order, "status": "Converted to Order"}, pluck="name"):
		frappe.db.set_value("Inquiry", inquiry, "status", "Open")


def _cancel_order_action(order: str, note: str | None = None) -> dict:
	"""Unguarded core of the Cancelled transition -- see gate_authorized_action.
	Re-checks the order's current stage at call time (not just at gate time),
	since nothing stops it moving on between an unauthorized request being
	queued and Management deciding it."""
	doc = frappe.get_doc("Sales Order", order)
	if doc.docstatus == 0:
		frappe.throw(_("{0} is still a draft -- there is nothing to cancel.").format(order), frappe.ValidationError)
	current = doc.custom_fulfillment_stage
	if current in ("Delivered", "Cancelled"):
		frappe.throw(_("Cannot move an order from {0} to Cancelled.").format(current), frappe.ValidationError)
	drop_ship.assert_order_cancellable(order)

	doc.custom_fulfillment_stage = "Cancelled"
	doc.append("custom_stage_history", {"stage": "Cancelled", "at": now_datetime(), "by": frappe.session.user, "note": note})
	doc.save(ignore_permissions=True)
	reopen_inquiry_of(order)
	return _serialize(doc)


def _serialize_invoice(doc) -> dict:
	"""BRD C.1.3 -- "Weight (in the correct UOM) must be displayed on every
	relevant document... invoice..." -- per-line and invoice-total weight,
	same item_weight_per_box_kg derivation every other document here already
	uses (Inquiry/Quotation/Sales Order/Purchase Order/Bay Allocation/
	stickers/Pickup Run all had this; this was the one left out when Sales
	Invoice itself was first built)."""
	lines = []
	total_weight_kg = 0.0
	any_weight = False
	for row in doc.items:
		weight_per_box_kg = item_weight_per_box_kg(row.item_code)
		line_weight_kg = (weight_per_box_kg or 0) * row.qty if weight_per_box_kg is not None else None
		if line_weight_kg is not None:
			any_weight = True
			total_weight_kg += line_weight_kg
		lines.append(
			{
				"itemCode": row.item_code,
				"qty": row.qty,
				"rate": row.rate,
				"amount": row.amount,
				"weightPerBoxKg": weight_per_box_kg,
				"totalWeightKg": line_weight_kg,
			}
		)
	return {
		"id": doc.name,
		"date": doc.posting_date,
		"dealerId": doc.customer,
		"salesOrder": doc.items[0].sales_order if doc.items else None,
		# Several orders' worth of items can share one invoice (create_consolidated_sales_invoice)
		# -- every distinct source order, not just the first one salesOrder above reports.
		"salesOrders": sorted({row.sales_order for row in doc.items if row.sales_order}),
		"clubbedOrders": [
			{
				"salesOrder": row.sales_order,
				"billingAddress": row.billing_address,
				"shippingAddress": row.shipping_address,
			}
			for row in doc.get("custom_clubbed_orders") or []
		],
		"grandTotal": doc.grand_total,
		"outstandingAmount": doc.outstanding_amount,
		"status": doc.status,
		"draft": doc.docstatus == 0,
		"channel": doc.get("custom_order_channel"),
		"lines": lines,
		"totalWeightKg": round(total_weight_kg, 2) if any_weight else None,
	}


@frappe.whitelist(methods=["POST"])
def create_sales_invoice(
	order: str, qty_by_item: dict | None = None, payment_terms: str | None = None, delivery_note: str | None = None
):
	"""BRD Figure 4's order-to-cash flow (Sales Order -> reserve stock -> Delivery
	Note -> Sales Invoice + e-Way bill -> Payment Tracking) has never had a Sales
	Invoice step anywhere in this app -- every "this app posts no Sales Invoice"
	caveat across sales.credit_limit, dashboard.api, dealer_portal_api.my_dues
	and approvals.api's trigger #2 note is about this exact gap. This uses
	ERPNext's own Sales Order -> Sales Invoice mapper (make_sales_invoice) so
	items/rates/taxes are carried over from the already-approved order, never
	re-derived, then saves it as a DRAFT (ignore_permissions=True, gated by
	role instead). Staff check it, adjust its payment terms if needed, and
	post it with invoice_api.submit_sales_invoice.

	Gated to Dispatched/Delivered -- billing an order that hasn't actually
	started moving has no basis in the BRD's own diagram or in ordinary
	invoicing practice.

	ISS-2026-00710: partial invoicing. make_sales_invoice already only ever maps
	each line's *pending* qty (qty still not covered by a live Sales Invoice) --
	that's native ERPNext behaviour (get_pending_qty), not something built here.
	What actually blocked a second invoice against the same order before this was
	purely this function's own guard, which this now narrows: still rejected once
	the order is fully billed (doc.billing_status), but a second, third, etc. call
	against an order with qty left over is allowed, each one covering whatever is
	still pending. qty_by_item optionally asks for less than the mapped pending
	qty per row -- {sales_order_item_row_name: qty_to_invoice} (the row's own
	`name`/so_detail, the same key _invoiced_qty_by_line and ERPNext's own mapper
	use) -- so a dealer can be billed for 5 of 10 now and the rest on a later
	invoice; a row left out of qty_by_item, or qty_by_item left out entirely,
	bills that row's full pending qty exactly as before this existed.

	The Delivery Note step the BRD diagram shows ahead of this now posts
	automatically at Dispatched (see _create_delivery_note) -- this function only
	ever handles the Sales Invoice. Real payment/AR tracking after it remains its
	own separate, larger, not-yet-scoped piece of work. _order_invoices (see
	_serialize) starts returning real rows for this order the moment this runs."""
	_assert_can_manage_orders()

	from dms_erp.sales.invoice_api import as_billing_system, record_author

	with as_billing_system() as user:
		invoice = _build_sales_invoice(order, qty_by_item, payment_terms, delivery_note)
		invoice.insert(ignore_permissions=True)
	record_author(invoice.name, user, created=True)

	return _serialize_invoice(invoice)


def _map_delivery_note(order: str, delivery_note: str):
	"""ERPNext's Delivery Note -> Sales Invoice mapper, so the invoice names the note it bills.

	It only knows what was billed against the note's own rows, not what was billed from the order,
	so each row is capped at what the order line still has pending; otherwise boxes already billed
	from the order screen would be offered a second time."""
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

	note = frappe.get_doc("Delivery Note", delivery_note)
	if note.docstatus != 1 or note.is_return or {row.against_sales_order for row in note.items} != {order}:
		frappe.throw(
			_("{0} is not a posted delivery note of {1} alone.").format(delivery_note, order), frappe.ValidationError
		)
	invoice = make_sales_invoice(delivery_note)
	billed = _invoiced_qty_by_line(order)
	left = {
		row.name: flt(row.qty) - billed.get(row.name, 0)
		for row in frappe.get_all("Sales Order Item", filters={"parent": order}, fields=["name", "qty"])
	}
	rows = []
	for row in invoice.items:
		qty = min(flt(row.qty), left.get(row.so_detail, 0))
		if qty <= 0:
			continue
		left[row.so_detail] -= qty
		if qty != flt(row.qty):
			row.qty = qty
			row.amount = flt(row.rate) * qty
			row.base_amount = row.amount * flt(invoice.conversion_rate)
		rows.append(row)
	invoice.items = rows
	return invoice


def _build_sales_invoice(order: str, qty_by_item: dict | None, payment_terms: str | None, delivery_note: str | None = None):
	"""The unsaved invoice of an order, or of one delivery note of it, with every check
	create_sales_invoice makes. Call it inside as_billing_system.

	qty_by_item is keyed by the delivery note row when billing a note (one order line can leave in
	several batches), else by the order line."""
	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

	doc = frappe.get_doc("Sales Order", order)
	billable = {row.name for row in doc.items if drop_ship.is_billable(doc, row)}
	if not billable:
		frappe.throw(
			_("{0} must be Dispatched or Delivered before it can be invoiced (currently {1}).").format(
				order, doc.custom_fulfillment_stage
			),
			frappe.ValidationError,
		)
	if doc.billing_status in ("Fully Billed", "Closed"):
		frappe.throw(_("{0} is already fully invoiced.").format(order), frappe.ValidationError)
	# ERPNext counts only submitted invoices as billed, so a second draft would bill the same boxes.
	pending = _draft_invoice_of(order)
	if pending:
		frappe.throw(
			_("{0} already has a draft invoice, {1}. Submit or delete it first.").format(order, pending),
			frappe.ValidationError,
		)

	invoice = (
		_map_delivery_note(order, delivery_note) if delivery_note else make_sales_invoice(order, ignore_permissions=True)
	)
	# On a part supplier-delivered order, bill only what has gone, from either side.
	mapped = len(invoice.items)
	asked = qty_by_item or {}
	# A line asked for at 0 stays off this invoice and open on the order.
	invoice.items = [
		row
		for row in invoice.items
		if row.so_detail in billable and not (_bill_key(row) in asked and flt(asked[_bill_key(row)]) == 0)
	]
	if not invoice.items:
		frappe.throw(_("Nothing left to invoice on {0}.").format(order), frappe.ValidationError)
	# The note's rows may have been capped after the mapper totalled them.
	changed = bool(delivery_note) or len(invoice.items) != mapped
	for index, row in enumerate(invoice.items, start=1):
		row.idx = index
		requested = asked.get(_bill_key(row))
		if requested is None:
			continue
		requested = flt(requested)
		if requested <= 0 or requested > row.qty:
			frappe.throw(
				_("Qty to invoice for {0} must be more than 0 and at most the pending qty ({1}).").format(
					row.item_code, row.qty
				),
				frappe.ValidationError,
			)
		row.qty = requested
		row.amount = flt(row.rate) * requested
		row.base_amount = row.amount * flt(invoice.conversion_rate)
		changed = True
	if changed:
		# Never hand-summed -- same rule create_consolidated_sales_invoice's own docstring states:
		# only ERPNext's calculate_taxes_and_totals derives totals, re-run because the changes above
		# land after make_sales_invoice already ran it once.
		invoice.run_method("calculate_taxes_and_totals")

	# BRD C.4.3 -- the retail/bulk tag follows the order onto its invoice.
	invoice.custom_order_channel = doc.custom_order_channel
	invoice.customer_address = doc.customer_address
	invoice.shipping_address_name = doc.shipping_address_name
	_stamp_transport(invoice, doc)
	apply_terms(invoice, payment_terms or doc.payment_terms_template or None)
	invoice.run_method("calculate_taxes_and_totals")

	apply_order_advances(invoice)
	return invoice


@frappe.whitelist(methods=["GET", "POST"])
def preview_sales_invoice(
	order: str, qty_by_item: dict | None = None, payment_terms: str | None = None, delivery_note: str | None = None
):
	"""The invoice create_sales_invoice would save, with ERPNext's own taxes and totals, without
	saving it."""
	_assert_can_manage_orders()

	from dms_erp.sales.invoice_api import as_billing_system

	with as_billing_system():
		invoice = _build_sales_invoice(order, qty_by_item, payment_terms, delivery_note)
		invoice.run_method("set_missing_values")
		invoice.run_method("calculate_taxes_and_totals")
		return _document_preview(invoice)


def _bill_key(row) -> str:
	return row.get("dn_detail") or row.so_detail


def _draft_invoice_of(order: str) -> str | None:
	rows = frappe.db.sql("select parent from `tabSales Invoice Item` where sales_order=%s and docstatus=0 limit 1", (order,))
	return rows[0][0] if rows else None


@frappe.whitelist(methods=["POST"])
def create_consolidated_sales_invoice(orders: list[str] | str):
	"""Client request (Oct 2026, Vijay/Karthik over WhatsApp): several Sales Orders billed as
	one Sales Invoice. Delivery Notes are deliberately left out of scope -- Karthik's own point
	in that chat was that clubbing those too "will change the current system flow" and isn't
	needed now, so _create_delivery_note keeps firing one per order exactly as it already does;
	nothing here touches it.

	Reuses create_sales_invoice's own per-order gating (Dispatched/Delivered, not already
	invoiced) against every order in the batch up front, so a bad order in the selection fails
	loudly before anything is built, rather than invoicing part of the batch.

	A Sales Invoice has exactly one customer_address/shipping_address_name pair (and one po_no),
	so unlike the single-order flow this can't just copy each order's own fields across --
	orders[0] (whichever the caller lists first; the staff-app selection bar uses selection
	order) wins for the invoice's real customer_address/shipping_address_name/po_no, since those
	drive GST-state and e-Way-Bill logic and need exactly one value. Every clubbed order's own
	billing/shipping address is still recorded on custom_clubbed_orders so nothing is silently
	dropped, even though only orders[0]'s pair is what tax/e-Way-Bill calculation actually sees
	-- callers are expected to warn staff about any address or PO-number mismatch before calling
	this, same as the dealer-mismatch check below, since the UI can see that without a round trip.

	Builds the merged invoice via make_sales_invoice per order (so each line's rate/tax/account
	are resolved exactly as the single-order flow already trusts), then appends every order
	after the first one's mapped item rows onto the first order's own mapped invoice -- never
	manually recomputed, only ERPNext's own calculate_taxes_and_totals (run automatically at
	insert/submit) ever derives the totals, same as every other document this app creates."""
	orders = frappe.parse_json(orders) if isinstance(orders, str) else orders
	_assert_can_manage_orders()

	orders = list(dict.fromkeys(orders or []))
	if len(orders) < 2:
		frappe.throw(_("Select at least two orders to club into one invoice."), frappe.ValidationError)

	docs = [frappe.get_doc("Sales Order", o) for o in orders]
	if len({d.customer for d in docs}) > 1:
		frappe.throw(
			_("Selected orders are for different dealers — can't merge into one invoice."), frappe.ValidationError
		)
	for d in docs:
		if d.custom_fulfillment_stage not in ("Dispatched", "Delivered"):
			frappe.throw(
				_("{0} must be Dispatched or Delivered before it can be invoiced (currently {1}).").format(
					d.name, d.custom_fulfillment_stage
				),
				frappe.ValidationError,
			)
		if any(row.delivered_by_supplier and not drop_ship.is_delivered(row) for row in d.items):
			frappe.throw(_("{0} has items the supplier hasn't delivered yet; invoice it on its own.").format(d.name), frappe.ValidationError)
		if _order_invoices(d.name):
			frappe.throw(_("{0} is already invoiced.").format(d.name), frappe.ValidationError)

	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
	from dms_erp.sales.invoice_api import as_billing_system, record_author

	with as_billing_system() as user:
		base = docs[0]
		invoice = make_sales_invoice(base.name, ignore_permissions=True)
		for d in docs[1:]:
			mapped = make_sales_invoice(d.name, ignore_permissions=True)
			for row in mapped.items:
				row_fields = {k: v for k, v in row.as_dict().items() if k not in _MAPPED_ITEM_ROW_SYSTEM_FIELDS}
				invoice.append("items", row_fields)

		invoice.custom_order_channel = base.custom_order_channel
		invoice.customer_address = base.customer_address
		invoice.shipping_address_name = base.shipping_address_name
		# One invoice, one carrier field: the first clubbed order that has one wins, like the addresses.
		_stamp_transport(invoice, next((d for d in docs if d.get("custom_vehicle") or d.get("custom_lr_no") or d.get("custom_outward_transporter")), base))
		for d in docs:
			invoice.append(
				"custom_clubbed_orders",
				{
					"sales_order": d.name,
					"billing_address": d.customer_address,
					"shipping_address": d.shipping_address_name,
				},
			)
		apply_terms(invoice, base.payment_terms_template or None)
		invoice.run_method("calculate_taxes_and_totals")
		apply_order_advances(invoice)
		invoice.insert(ignore_permissions=True)
	record_author(invoice.name, user, created=True)

	return _serialize_invoice(invoice)
