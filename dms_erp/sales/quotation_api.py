"""Quotation Builder (BRD §7.6 retail markup) — ERPNext's native Quotation doctype,
submitted immediately on creation (same one-action pattern as Phase 4's Purchase
Order — the frontend's builder has no separate draft step either). Rates are always
computed server-side from the approved dealer price (never client-supplied), and
every line must be in the dealer's assigned catalog and currently sellable — all
BRD-mandated gates, not just report-time checks. Sellability is checked here
directly (not just via Phase 11's `catalog_for` filter) because `is_visible` is a
pure per-dealer assignment flag — an item pulled back after being assigned visible
stays "visible" until Purchase removes it, so a line-level check is the real gate.

Line editing (Phase 12) can't just mutate `doc.items` in place — a submitted native
Quotation is immutable outside `allow_on_submit` fields, and `items` isn't one.
`add_quotation_line`/`remove_quotation_line`/`update_quotation_line_qty` all go
through ERPNext's standard amend cycle instead: cancel the current submission,
`frappe.copy_doc` it forward with `amended_from` set (giving the new document
Frappe's normal "-1" amended name), rebuild every line's rate from the *current*
approved dealer price and the quotation's own stored markup — never just editing the
one line asked for and leaving the rest stale — then insert and resubmit. The
quotation's `id` changes on every edit, same as amending any other submitted
ERPNext document; callers should always use the `id` a write endpoint returns, not
the one they started with.

list_quotations is paginated (`limit`/`offset`) and returns `{"items", "total",
"limit", "offset"}`, not a bare list.

An explicit `channel` differing from auto-classification (BRD C.11 trigger #6)
goes through sales.order_channel.gate_channel_override, and any line whose
`discount_percentage` is above `DMS Sales Settings.discount_approval_
threshold_pct` (BRD C.11 trigger #4 / C.7.3 -- Pacific's own default is 0,
"even a one-rupee change", but this is a per-site config, not hardcoded)
goes through approvals.api.gate_discount_over_price_list -- either way, an
unauthorized caller gets
`{"approvalRequired": True, "approval": {...}}` back instead of a serialized
quotation, and the Quotation itself isn't created until Management approves the
queued Approval Request (approvals.api.decide_approval).
"""

import re

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate, sbool, today

from dms_erp.catalog.dealer_catalog_api import is_visible
from dms_erp.catalog.utils import (
	is_sellable,
	item_pieces_per_box,
	item_sqft_per_box,
	item_sqm_per_box,
	item_weight_per_box_kg,
	normalize_order_line_uoms,
	status_label,
)
from dms_erp.pagination import clamp
from dms_erp.pricing.api import get_price_for_dealer
from dms_erp.sales import freight as freight_rules
from dms_erp.sales.order_channel import (
	assert_valid_channel,
	auto_classify_channel,
	gate_channel_override,
)
from dms_erp.sales.payment_terms import apply_terms, assert_may_choose, reset_schedule
from dms_erp.sales.utils import (
	apply_tax_template,
	assert_address_belongs_to,
	clear_unrequested_default_tax,
	default_billing_shipping_for,
	resolve_tax_template_arg,
	round_half_up,
)
from dms_erp.warehouse.utils import default_company

# Accounts reviews and sends the quotations dealers ask for (sales/quote_requests.py).
QUOTATION_WRITE_ROLES = {"DMS Sales", "DMS Management", "System Manager", "Accounts User", "Accounts Manager"}
NON_EDITABLE_STATUSES = {"Ordered", "Lost", "Cancelled", "Expired"}


def _assert_can_manage_quotations():
	if not set(frappe.get_roles(frappe.session.user)) & QUOTATION_WRITE_ROLES:
		frappe.throw(_("Only Sales or Management can manage quotations."), frappe.PermissionError)


def _linked_sales_order(quotation: str) -> str | None:
	"""The Sales Order this quotation became, if any -- convert_to_order stamps the
	new order's custom_source_type/custom_source_ref back to this quotation (see
	finalize_new_order's call there), so this is a reverse lookup on that, not a
	stored field here. A cancelled order is excluded so a since-cancelled
	conversion reads as not-yet-ordered again, matching quotation.status."""
	return frappe.db.get_value(
		"Sales Order",
		{"custom_source_type": "Quotation", "custom_source_ref": quotation, "docstatus": ["!=", 2]},
		"name",
	)


def _serialize(doc) -> dict:
	return {
		"id": doc.name,
		"number": doc.name,
		"date": doc.transaction_date,
		"createdAt": doc.creation,
		"dealerId": doc.party_name,
		"validTill": doc.valid_till,
		"markupPct": doc.custom_markup_pct,
		"freight": doc.custom_freight,
		"deliveryPincode": doc.get("custom_delivery_pincode"),
		"inquiryId": doc.custom_inquiry,
		"linkedSalesOrder": _linked_sales_order(doc.name),
		"channel": doc.custom_order_channel,
		"customerAddress": doc.customer_address,
		"shippingAddressName": doc.shipping_address_name,
		"lines": [_serialize_line(row) for row in doc.items],
		# Items quoted at a typed rate with no approved dealer price: the apps warn about them.
		"noApprovedPriceItems": [row.item_code for row in doc.items if _quoted_without_price(row)],
		# Without the freight charge: the apps show freight on its own line and add it to this.
		"total": flt(doc.grand_total) - freight_rules.charged(doc),
		"netTotal": doc.net_total,
		# See order_api._serialize's matching fields -- same "never computed here,
		# only ever copied from the template and totalled by ERPNext" contract.
		"taxesAndCharges": doc.taxes_and_charges,
		"taxes": [
			{"accountHead": row.account_head, "description": row.description, "rate": row.rate, "amount": row.tax_amount}
			for row in freight_rules.tax_rows(doc)
		],
		"totalTaxesAndCharges": flt(doc.total_taxes_and_charges) - freight_rules.charged(doc),
		"status": doc.status,
		"paymentTerms": doc.get("payment_terms_template"),
		"amendedFrom": doc.get("amended_from"),
	}


def _serialize_line(row) -> dict:
	weight_per_box_kg = item_weight_per_box_kg(row.item_code)
	pieces_per_box = item_pieces_per_box(row.item_code)
	sqft_per_box = item_sqft_per_box(row.item_code)
	sqm_per_box = item_sqm_per_box(row.item_code)
	purchase_cost = _purchase_cost(row.item_code)
	return {
		"itemCode": row.item_code,
		"qty": row.qty,
		# priceListRate is the pre-discount marked-up rate (dealer_price * (1 +
		# markup_pct/100)); rate is what's actually quoted after discountPercentage.
		"priceListRate": row.price_list_rate,
		"noApprovedPrice": _quoted_without_price(row),
		"discountPercentage": row.discount_percentage,
		"rate": row.rate,
		"amount": row.amount,
		"deliveryDate": row.custom_delivery_date,
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * row.qty if weight_per_box_kg is not None else None,
		"piecesPerBox": pieces_per_box,
		"totalPieces": (pieces_per_box or 0) * row.qty if pieces_per_box is not None else None,
		"sqftPerBox": sqft_per_box,
		"totalSqft": (sqft_per_box or 0) * row.qty if sqft_per_box is not None else None,
		"sqmPerBox": sqm_per_box,
		"totalSqm": round((sqm_per_box or 0) * row.qty, 4) if sqm_per_box is not None else None,
		# ISS-2026-00633 -- flag (never block) a line quoted under the item's standard
		# purchase price; see _purchase_cost for where that number comes from.
		"purchaseCost": purchase_cost,
		"belowPurchaseCost": purchase_cost is not None and flt(row.rate) < purchase_cost,
		# Sheet 7.8 -- the originally entered qty/unit, only when it wasn't Box.
		# The Float column reads 0 on a line typed in boxes; that means "nothing entered".
		"enteredQty": row.get("custom_entered_qty") or None,
		"enteredUom": row.get("custom_entered_uom") if row.get("custom_entered_qty") else None,
		# ISS-2026-00678 -- see order_api._serialize_line's matching field.
		"damagedStock": bool(row.get("custom_damaged_stock")),
		# ISS-2026-00712 -- the dealer's own batch choice, carried from the source
		# Inquiry when this quotation was built from one; see order_api._serialize_line's
		# matching field. None/"Auto" means dispatch draws whichever batch(es) are on
		# hand once this becomes a Sales Order.
		"preferredBatchNo": row.get("custom_preferred_batch_no"),
	}


def _typed_rate(item: str, line: dict, discount_pct: float, unpriced: bool = False) -> float | None:
	"""A rate typed by staff (BRD C.7.3 / C.11 #3), or None. Gated for approval by
	approvals.api.gate_discount_over_price_list before any document is created.

	A typed rate replaces the dealer's price, so a discount on top of it is refused -- except for an item
	with no approved price, where the typed rate IS the price and a discount off it is the only way staff
	can quote "500 less 4%". Refusing that left the discount applied to a price of 0, so the line read 0."""
	if line.get("rate") in (None, ""):
		return None
	rate = float(line["rate"])
	if rate <= 0:
		frappe.throw(_("The rate for {0} must be more than zero.").format(item), frappe.ValidationError)
	if discount_pct and not unpriced:
		frappe.throw(_("Give {0} either a discount or a rate, not both.").format(item), frappe.ValidationError)
	return round(rate, 2)


def _priced_items(dealer: str, markup_pct: float, lines: list[dict], lenient: bool = False) -> list[dict]:
	"""`lenient` is for saving a DRAFT: the catalog, sellability, price and stock checks are skipped
	and an item with no approved price is saved at 0. Those same checks run in full, with the same
	messages, when the draft is submitted (submit_draft_quotation re-prices through here without
	`lenient`), so nothing unchecked can ever become a submitted quotation."""
	items = []
	for line in lines:
		item = line["item"]
		if lenient:
			found_price = get_price_for_dealer(item, dealer)
			dealer_price = found_price or 0
			discount_pct = float(line.get("discount_percentage") or 0)
			if not 0 <= discount_pct <= 100:
				frappe.throw(_("Discount for {0} must be between 0 and 100%.").format(item), frappe.ValidationError)
			price_list_rate = round_half_up(dealer_price * (1 + float(markup_pct) / 100))
			rate = round_half_up(price_list_rate * (1 - discount_pct / 100))
			typed_rate = _typed_rate(item, line, discount_pct, unpriced=found_price is None)
			if typed_rate is not None:
				rate = typed_rate
				if found_price is None:
					# No approved price: the typed rate is the base the discount comes off. It is kept as the price
					# list rate so a reload shows the same line instead of repricing it from 0.
					price_list_rate = typed_rate
					rate = round_half_up(typed_rate * (1 - discount_pct / 100), 2)
			items.append(
				{
					"item_code": item,
					"qty": line["qty"],
					"price_list_rate": price_list_rate,
					"discount_percentage": discount_pct,
					"rate": rate,
					"custom_delivery_date": line.get("delivery_date"),
					"custom_entered_qty": line.get("entered_qty"),
					"custom_entered_uom": line.get("entered_uom"),
					"custom_damaged_stock": bool(line.get("damaged_stock")),
					"custom_preferred_batch_no": line.get("preferred_batch_no") or None,
				}
			)
			continue
		if not is_visible(dealer, item):
			frappe.throw(_("{0} is not in this dealer's assigned catalog.").format(item), frappe.PermissionError)
		status = frappe.get_cached_value("Item", item, "custom_discontinuation_status") or "Active"
		if not is_sellable(status):
			frappe.throw(_("{0} is {1} and can no longer be quoted.").format(item, status_label(status)), frappe.ValidationError)
		dealer_price = get_price_for_dealer(item, dealer)
		own_rate = line.get("rate") if line.get("rate") not in (None, "") else line.get("carried_rate")
		unpriced = dealer_price is None
		if unpriced:
			# Staff may quote an item that has no approved dealer price at the rate they typed. It goes out
			# with a warning (the apps show it from the line's noApprovedPrice flag), never silently, and with
			# the typed rate kept as the line's base (its price list rate) so a discount comes off it. No rate: still refused.
			if own_rate in (None, "") or float(own_rate) <= 0:
				frappe.throw(_("{0} has no approved dealer price yet.").format(item), frappe.ValidationError)
			dealer_price = 0
			line = {**line, "rate": own_rate}
		# ISS-2026-00712 -- see order_api._priced_order_line's matching check; re-checked
		# again at actual dispatch time regardless, since stock can move between
		# quotation and order and dispatch.
		preferred_batch_no = line.get("preferred_batch_no") or None
		if preferred_batch_no:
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
			# BRD C.3.1 -- see order_api._priced_order_line's matching check (including
			# the never-stocked-item exception); re-checked again if/when this
			# quotation becomes an order and again at dispatch, since stock can move
			# at every one of those later points too.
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
		price_list_rate = round_half_up(dealer_price * (1 + float(markup_pct) / 100))
		discount_pct = float(line.get("discount_percentage") or 0)
		if not 0 <= discount_pct <= 100:
			frappe.throw(_("Discount for {0} must be between 0 and 100%.").format(item), frappe.ValidationError)
		rate = round_half_up(price_list_rate * (1 - discount_pct / 100))
		typed_rate = _typed_rate(item, line, discount_pct, unpriced=unpriced)
		if typed_rate is not None:
			# BRD C.11 #3 -- the price list rate stays on the row, so the override is
			# always visible against what the dealer's price actually was.
			rate = typed_rate
			if unpriced:
				price_list_rate = typed_rate
				rate = round_half_up(typed_rate * (1 - discount_pct / 100), 2)
		items.append(
			{
				"item_code": item,
				"qty": line["qty"],
				"price_list_rate": price_list_rate,
				"discount_percentage": discount_pct,
				"rate": rate,
				# custom_delivery_date, not delivery_date -- Quotation Item has no
				# native delivery_date field (unlike Sales Order Item, which does);
				# writing the wrong key here silently no-ops on insert (Frappe's
				# append() just sets a throwaway Python attribute for an unknown
				# field) and only surfaces as a real AttributeError the next time
				# this document is reloaded and something reads it back -- see
				# _lines_from_items below and sales/setup.py's own docstring.
				"custom_delivery_date": line.get("delivery_date"),
				# Sheet 7.8 -- only set when entered in a non-Box unit (see
				# catalog.utils.normalize_order_line_uoms).
				"custom_entered_qty": line.get("entered_qty"),
				"custom_entered_uom": line.get("entered_uom"),
				# ISS-2026-00678 -- carried from the source Inquiry's damaged_stock (the
				# quotation builder pre-fills this per line when built from a flagged
				# inquiry, see pacific-tileflow's quotations.new.tsx); same fieldname as
				# Sales Order Item's own, so _convert_to_order's native mapper carries it
				# across automatically.
				"custom_damaged_stock": bool(line.get("damaged_stock")),
				"custom_preferred_batch_no": preferred_batch_no,
			}
		)
	return items


def _quoted_without_price(row) -> bool:
	"""A line charged at a rate with no approved dealer price behind it. Asked of the price list, not read
	off the row: the row keeps the typed rate as its price list rate (so a discount can come off it), which
	makes it look priced, and a price approved later should clear the warning."""
	if flt(row.get("rate")) <= 0:
		return False
	dealer = frappe.db.get_value("Quotation", row.parent, "party_name") if row.get("parent") else None
	return bool(dealer) and get_price_for_dealer(row.item_code, dealer) is None


def _lines_from_items(rows) -> list[dict]:
	"""Reconstructs an editable `lines` list from a Quotation's current items --
	used by add/remove/update_quotation_line_qty before calling _amend_with_lines,
	which reprices from scratch. Rate/price_list_rate are deliberately NOT carried
	over (that's the whole point of re-pricing on every edit), but
	discount_percentage and delivery_date are a viewer's own choice, not something
	editing an unrelated line should silently reset to 0/unset."""
	return [
		{
			"item": row.item_code,
			"qty": row.qty,
			"discount_percentage": row.discount_percentage,
			"delivery_date": row.custom_delivery_date,
			"entered_qty": row.get("custom_entered_qty"),
			"entered_uom": row.get("custom_entered_uom"),
			"preferred_batch_no": row.get("custom_preferred_batch_no"),
			# What staff typed for a line that had no approved price. Used only if there is still none, so a
			# price approved since takes over and the typed rate never overrides it by accident.
			"carried_rate": (flt(row.price_list_rate) or flt(row.rate)) if _quoted_without_price(row) else None,
		}
		for row in rows
	]


def _is_draft(quotation: str) -> bool:
	return frappe.db.get_value("Quotation", quotation, "docstatus") == 0


def _guard_editable(doc):
	# BRD C.11 submit-freeze: a draft is freely editable (and edited in place -- see
	# _amend_with_lines); only a submitted quotation needs the cancel+amend cycle and
	# the Approvals gate.
	if doc.docstatus == 0:
		return
	if doc.docstatus != 1:
		frappe.throw(_("Only a draft or a submitted, open quotation can be edited."), frappe.ValidationError)
	if doc.status in NON_EDITABLE_STATUSES:
		frappe.throw(_("Quotation {0} is {1} and can no longer be edited.").format(doc.name, doc.status), frappe.ValidationError)


def _apply_detail_edits(doc, edits: dict) -> None:
	"""Sets the header fields update_quotation_details may change on `doc` (an unsaved
	amended copy, or a draft about to be saved). Only the keys present in `edits` are
	touched. An empty `taxes_and_charges` means "no tax", handled exactly as create_quotation
	does it (see sales.utils.apply_tax_template) so a site's default template can't sneak in."""
	if "freight" in edits:
		doc.custom_freight = edits["freight"]
	if "delivery_pincode" in edits:
		doc.custom_delivery_pincode = edits["delivery_pincode"] or None
	if "valid_till" in edits:
		doc.valid_till = edits["valid_till"]
	if "taxes_and_charges" in edits:
		doc.set("taxes", [])
		doc.taxes_and_charges = None
		apply_tax_template(doc, edits["taxes_and_charges"] or None)


def _amend_with_lines(
	doc, lines: list[dict], markup_pct: float | None = None, edits: dict | None = None
) -> dict:
	"""Cancel `doc` and resubmit an amended copy with `lines` — every rate is
	recomputed from the current approved price, not just the one line that changed.
	`markup_pct`, when given, replaces the quotation's stored markup (every line is
	re-priced against it); left None, the existing markup is kept. `edits` carries the
	header-field changes from update_quotation_details (freight/pincode/valid_till/tax)."""
	markup = float(doc.custom_markup_pct or 0) if markup_pct is None else float(markup_pct)
	items = _priced_items(doc.party_name, markup, lines)

	if doc.docstatus == 0:
		# A draft was never submitted, so there's nothing to cancel/amend: replace its rows
		# in place. Same repricing as the amend path, so a draft's numbers are real too.
		doc.custom_markup_pct = markup
		if edits:
			_apply_detail_edits(doc, edits)
		doc.items = []
		for item in items:
			doc.append("items", item)
		doc.save(ignore_permissions=True)
		clear_unrequested_default_tax(doc)
		return _serialize(doc)

	original_name = doc.name
	doc.flags.dms_amending = True
	doc.cancel()

	amended = frappe.copy_doc(doc)
	amended.custom_markup_pct = markup
	if edits:
		_apply_detail_edits(amended, edits)
	# copy_doc only resets docstatus outside tests (it keeps it when frappe.flags.in_test),
	# so under tests the copy stayed Cancelled and insert() refused it -- set it explicitly
	# so both run the same path.
	amended.docstatus = 0
	amended.amended_from = original_name
	amended.items = []
	for item in items:
		amended.append("items", item)
	amended.insert(ignore_permissions=True)
	clear_unrequested_default_tax(amended)
	amended.flags.dms_prevalidated = True
	amended.submit()

	return _serialize(amended)


# What the Quotations screen's Status filter offers. "Open" is ERPNext's name for a submitted
# quotation (the staff app shows it as "Submitted"). Cancelled ones are listed only when asked for,
# which is where a cancelled quotation is found to be amended.
QUOTATION_LIST_STATUSES = ["Draft", "Open", "Partially Ordered", "Ordered", "Lost", "Expired", "Cancelled"]


@frappe.whitelist(methods=["GET"])
def list_quotations(
	dealer: str | None = None,
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
):
	"""One page of quotations, with every filter the screen offers applied here (status, date range,
	search), so a filter reaches the whole history and "Load more" continues that same filtered list.
	`search` matches the quotation number, the dealer (id or name) and any item on it. Dates are the
	quotation date."""
	# Excludes cancelled quotations — an edited (Phase 12 amended) quotation leaves
	# its pre-edit version behind as docstatus=2, which is history, not a live document.
	limit, offset = clamp(limit, offset)
	filters = {"quotation_to": "Customer", "docstatus": 2 if status == "Cancelled" else ["!=", 2]}
	if dealer:
		filters["party_name"] = dealer
	if status:
		filters["status"] = status
	if from_date and to_date:
		filters["transaction_date"] = ["between", [from_date, to_date]]
	elif from_date:
		filters["transaction_date"] = [">=", from_date]
	elif to_date:
		filters["transaction_date"] = ["<=", to_date]
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		matches = (
			set(frappe.get_all("Quotation", filters={**filters, "name": pattern}, pluck="name"))
			| set(frappe.get_all("Quotation", filters={**filters, "party_name": pattern}, pluck="name"))
			| set(frappe.get_all("Quotation", filters={**filters, "customer_name": pattern}, pluck="name"))
			| set(
				frappe.get_all(
					"Quotation Item",
					filters={"parenttype": "Quotation", "item_code": pattern},
					pluck="parent",
				)
			)
			| set(
				frappe.get_all(
					"Quotation Item",
					filters={"parenttype": "Quotation", "item_name": pattern},
					pluck="parent",
				)
			)
		)
		filters["name"] = ["in", list(matches) or [""]]
	total = frappe.db.count("Quotation", filters=filters)
	names = frappe.get_all(
		"Quotation", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize(frappe.get_doc("Quotation", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def suggest_transport_rate(pincode: str, weight_kg: float | None = None) -> dict | None:
	"""ISS-2026-00633 -- "At quotation time, auto-fetch transport rate based on
	delivery address pincode." Every Transport Rate Zone whose pincode range covers
	`pincode` comes back as an option -- one per vehicle type, since the ticket
	prices by vehicle type and only staff know which vehicle this load needs.
	Still only a suggestion: the Quotation Builder shows it next to Freight and
	never writes Freight itself, because Pacific's real rate sheet isn't loaded yet
	and an empty or half-filled master must not silently price a quote.

	`weight_kg` is the quote's total weight, needed only for a Per Kg rate; when
	it's missing such an option's suggestedFreight is None rather than a guess.
	Returns None (not a placeholder/zero) when no zone covers this pincode --
	"honest stub", same convention as dashboard.api's outstandingReceivables."""
	pincode = (pincode or "").strip()
	if not re.match(r"^\d{6}$", pincode):
		return None
	rows = frappe.get_all(
		"Transport Rate Zone",
		filters={"from_pincode": ["<=", pincode], "to_pincode": [">=", pincode]},
		fields=["zone_name", "vehicle_type", "rate_basis", "rate", "distance_km", "notes"],
		order_by="vehicle_type asc, zone_name asc",
	)
	if not rows:
		return None
	weight = flt(weight_kg) if weight_kg not in (None, "") else None
	return {"pincode": pincode, "options": [_freight_option(row, weight) for row in rows]}


def _freight_option(row, weight_kg: float | None) -> dict:
	if row.rate_basis == "Per Kg":
		freight = row.rate * weight_kg if weight_kg else None
	elif row.rate_basis == "Per Km":
		freight = row.rate * (row.distance_km or 0)
	else:
		freight = row.rate
	return {
		"zone": row.zone_name,
		"vehicleType": row.vehicle_type,
		"rateBasis": row.rate_basis,
		"rate": row.rate,
		"distanceKm": row.distance_km,
		"suggestedFreight": round(freight, 2) if freight is not None else None,
		"notes": row.notes,
	}


def _purchase_cost(item: str) -> float | None:
	"""ISS-2026-00633 -- "If quoted price < standard purchase price, flag it." The
	standard purchase price is the Purchase Cost on the item's Item Price Proposal
	(pricing.api), the one place this app records it. No proposal, or a zero cost,
	means no flag at all -- never a comparison against a made-up number."""
	cost = frappe.db.get_value("Item Price Proposal", item, "purchase_cost")
	return flt(cost) or None


@frappe.whitelist(methods=["GET"])
def get_purchase_costs(items) -> dict:
	"""Purchase cost per item code for the Quotation Builder's below-cost warning,
	shown while the quote is still being built (the saved quotation's own lines
	carry the same check as belowPurchaseCost). Items with no recorded cost are
	left out."""
	codes = frappe.parse_json(items) if isinstance(items, str) else items
	costs = {}
	for code in codes or []:
		cost = _purchase_cost(code)
		if cost is not None:
			costs[code] = cost
	return costs


@frappe.whitelist(methods=["GET"])
def get_quotation(quotation: str):
	return _serialize(frappe.get_doc("Quotation", quotation))


@frappe.whitelist(methods=["GET"])
def price_preview(dealer: str, item: str, markup_pct: float = 0) -> float | None:
	"""Live price_list_rate preview for the native "Create > Quotation" mapped-doc
	draft (inquiry_api.make_quotation) -- the Quotation Client Script
	(sales/setup.py) calls this whenever Markup % changes on an unsaved draft, so
	the number on screen updates the same way _priced_items would compute it,
	without duplicating that formula in JS. None when the dealer has no approved
	price for this item yet -- same "don't fabricate a number" rule _priced_items
	itself enforces by throwing; a preview just can't throw mid-edit, so it
	returns nothing instead and Submit-time guard_native_submit is what actually
	blocks it."""
	dealer_price = get_price_for_dealer(item, dealer)
	if dealer_price is None:
		return None
	return round_half_up(dealer_price * (1 + float(markup_pct) / 100))


def round_discounted_rates(doc, method=None):
	"""Quotation `before_validate` hook: a line discounted in Desk is priced the way the staff app prices it.

	The staff app rounds a discounted rate to the whole rupee (price 465 less 5% is 442), so what the dealer is
	quoted never carries paise. Desk's own arithmetic keeps them (441.75), which made the same discount on the
	same line total differently depending on which screen it was typed on. A line is touched only when its rate
	is exactly what the discount gives; a rate staff typed over the price stays as typed. An item with no
	approved dealer price keeps paise, as the staff app does for a typed base rate."""
	if doc.docstatus != 0:
		return
	for row in doc.items:
		price, pct = flt(row.price_list_rate), flt(row.discount_percentage)
		if not price or not 0 < pct < 100 or abs(flt(row.rate) - flt(price * (1 - pct / 100), 2)) > 0.01:
			continue
		priced = get_price_for_dealer(row.item_code, doc.party_name) is not None
		row.rate = round_half_up(price * (1 - pct / 100), 0 if priced else 2)


def guard_native_submit(doc, method=None):
	"""Quotation `before_submit` hook (hooks.py) -- the one gate every Quotation
	passes through regardless of how it was created. Needed because the native
	"Create > Quotation" mapped-doc draft (inquiry_api.make_quotation) is a real,
	freely-editable unsaved Desk form, not a call to create_quotation -- nothing
	else re-checks catalog visibility/sellability/stock/addresses before a plain
	native Save+Submit the way _priced_items/create_quotation already does for
	every other entry point.

	Skips entirely when `doc.flags.dms_prevalidated` is set -- _create_quotation
	and _amend_with_lines both set it right before their own `.submit()`, since
	they've already run these exact checks (plus channel-override/discount-
	threshold approval gating, which this hook deliberately does NOT re-run: a
	Management-approved override replaying through approvals.api is legitimate,
	and this hook has no way to tell "already approved" apart from "never
	checked" other than that flag).

	For a draft that reaches here unflagged -- i.e. actually came from the native
	mapped-doc form -- channel overrides and above-threshold discounts are not
	something this hook can route to the approval queue (that queue is a
	create-time decision, not a submit-time one), so they're hard blocks instead:
	fails closed, same as every other check here, rather than silently letting
	an audit-locked override through unaudited."""
	if doc.flags.get("dms_prevalidated"):
		return

	if not doc.customer_address:
		frappe.throw(_("A bill-to (billing) address is required."), frappe.ValidationError)
	if not doc.shipping_address_name:
		frappe.throw(_("A ship-to (shipping) address is required."), frappe.ValidationError)
	assert_address_belongs_to(doc.customer_address, "Customer", doc.party_name)
	assert_address_belongs_to(doc.shipping_address_name, "Customer", doc.party_name)

	from dms_erp.approvals.api import _discount_approval_threshold_pct

	threshold = _discount_approval_threshold_pct()
	for row in doc.items:
		if not is_visible(doc.party_name, row.item_code):
			frappe.throw(_("{0} is not in this dealer's assigned catalog.").format(row.item_code), frappe.PermissionError)
		status = frappe.get_cached_value("Item", row.item_code, "custom_discontinuation_status") or "Active"
		if not is_sellable(status):
			frappe.throw(_("{0} is {1} and can no longer be quoted.").format(row.item_code, status_label(status)), frappe.ValidationError)
		if flt(row.discount_percentage) > threshold and not doc.flags.get("dms_discount_approved"):
			frappe.throw(
				_("{0}'s discount needs Management approval -- press Discount > Submit for Approval.").format(row.item_code),
				frappe.ValidationError,
			)

	default_channel = auto_classify_channel(doc.party_name, [{"item": row.item_code, "qty": row.qty} for row in doc.items])
	if doc.custom_order_channel and doc.custom_order_channel != default_channel:
		frappe.throw(
			_("Channel {0} differs from the auto-classified {1} -- channel overrides need to go through the Quotation Builder app.").format(
				doc.custom_order_channel, default_channel
			),
			frappe.ValidationError,
		)


@frappe.whitelist(methods=["POST"])
def create_quotation(
	dealer: str,
	lines: list[dict],
	markup_pct: float,
	customer_address: str,
	shipping_address_name: str,
	freight: float = 0,
	delivery_pincode: str | None = None,
	validity_days: int = 7,
	inquiries: list[str] | None = None,
	channel: str | None = None,
	taxes_and_charges: str | None = None,
	save_as_draft: bool = False,
	payment_terms: str | None = None,
):
	"""`save_as_draft` saves the quotation without submitting it: still editable (lines, markup,
	freight, tax, dates are all changed in place while it is a draft) and not yet visible to the
	dealer as an issued quotation. It skips the pricing, catalog, stock and approval-gate checks
	on purpose -- every one of them runs when the draft is submitted (submit_draft_quotation),
	which is where the audit-locked overrides are enforced.

	Each line in `lines` may carry `discount_percentage` (0-100) and/or
	`delivery_date` -- see _priced_items. `taxes_and_charges` names an existing
	Sales Taxes and Charges Template; see sales.utils.apply_tax_template. Both
	carry forward automatically into the resulting Sales Order on
	convert_to_order, via ERPNext's own make_sales_order field mapper.

	`customer_address`/`shipping_address_name` (BRD C.3.3) are mandatory, same as
	order_api.create_order -- must already be a real Address on file for `dealer`
	(sales.utils.assert_address_belongs_to). These are native Quotation fields
	too, identically named to Sales Order's, so convert_to_order's own field
	mapper carries them forward with no extra glue (unlike custom_delivery_date
	below, which Quotation Item doesn't natively have).

	`delivery_pincode` (ISS-2026-00633) is free text, stored as-is -- it's what
	suggest_transport_rate looks a freight SUGGESTION up against (see that
	function and Transport Rate Zone's own docstring); nothing here validates it
	against the rate table or auto-fills `freight` from it, since the whole point
	is that Sales decides whether to take the suggestion.

	`inquiries` closes out every Inquiry passed (status -> "Quoted",
	linked_quotation -> this quotation's name, mirroring order_api's
	linked_sales_order pattern in the opposite direction) -- lets several
	inquiries for the same dealer merge into one quotation, not just one. Every
	inquiry must belong to `dealer`: a Quotation has exactly one party, so a
	mixed-dealer selection can't be merged and is rejected outright rather than
	silently dropped or split. custom_inquiry (a single Link, unchanged) keeps
	pointing at the first inquiry in the list, for existing single-inquiry
	callers/reports.

	A line may also carry `uom` (sheet 7.8 -- Box/Pcs/Sqft/Sqm/Kg/Gram; Box when
	left unset), converted to boxes before anything else -- channel
	classification, pricing -- ever sees `qty` (see order_api.create_order's
	own copy of this same normalization)."""
	_assert_can_manage_quotations()

	if not lines:
		frappe.throw(_("At least one line is required."), frappe.ValidationError)
	if not customer_address:
		frappe.throw(_("A bill-to (billing) address is required."), frappe.ValidationError)
	if not shipping_address_name:
		frappe.throw(_("A ship-to (shipping) address is required."), frappe.ValidationError)
	assert_address_belongs_to(customer_address, "Customer", dealer)
	assert_address_belongs_to(shipping_address_name, "Customer", dealer)
	markup_pct = _checked_markup(markup_pct)
	lines = normalize_order_line_uoms(lines)
	if inquiries:
		mismatched = [
			i for i in inquiries if frappe.db.get_value("Inquiry", i, "dealer") != dealer
		]
		if mismatched:
			frappe.throw(
				_("{0} do not belong to {1} -- a quotation can only merge inquiries from one dealer.").format(
					", ".join(mismatched), dealer
				),
				frappe.ValidationError,
			)
	# BRD C.4.3/C.11#6: an explicit channel (including "Retail") is the audit-locked
	# manual override and always wins over auto-classification -- but *making it
	# stick* runs through gate_channel_override, which only lets it straight through
	# when the caller already holds an authorized role (see order_channel.py).
	default_channel = auto_classify_channel(dealer, lines)
	if channel is None:
		channel = default_channel
	else:
		assert_valid_channel(channel)

	create_kwargs = dict(
		dealer=dealer,
		lines=lines,
		markup_pct=markup_pct,
		customer_address=customer_address,
		shipping_address_name=shipping_address_name,
		freight=freight,
		delivery_pincode=delivery_pincode,
		validity_days=validity_days,
		inquiries=inquiries,
		channel=channel,
		taxes_and_charges=taxes_and_charges,
	)
	if payment_terms:
		# Only when chosen, so an ordinary quotation's approval payload is unchanged.
		assert_may_choose(dealer, payment_terms)
		create_kwargs["payment_terms"] = payment_terms

	if sbool(save_as_draft):
		return _create_quotation(**create_kwargs, draft=True)

	def _create_after_discount_gate(**kwargs):
		# BRD C.7.3/C.11#4: a discount above DMS Sales Settings.
		# discount_approval_threshold_pct is audit-locked -- 0 by default (see
		# gate_discount_over_price_list). Nested inside gate_channel_override so
		# an authorized caller who does BOTH in one call gets an audit record for
		# each; an unauthorized caller's channel override is what blocks document
		# creation first, so this never even runs for that call.
		from dms_erp.approvals.api import gate_discount_over_price_list

		return gate_discount_over_price_list(
			reference_doctype="Quotation",
			lines=kwargs["lines"],
			create_fn=_create_quotation,
			create_kwargs=kwargs,
		)

	return gate_channel_override(
		requested_channel=channel,
		default_channel=default_channel,
		reference_doctype="Quotation",
		create_fn=_create_after_discount_gate,
		create_kwargs=create_kwargs,
	)


def _create_quotation(
	dealer: str,
	lines: list[dict],
	markup_pct: float,
	customer_address: str,
	shipping_address_name: str,
	freight: float = 0,
	delivery_pincode: str | None = None,
	validity_days: int = 7,
	inquiries: list[str] | None = None,
	channel: str = "Retail",
	taxes_and_charges: str | None = None,
	draft: bool = False,
	payment_terms: str | None = None,
) -> dict:
	"""Unguarded core of create_quotation -- `channel` here is always already
	resolved (never None) and already past the audit-locked-override gate. Also
	called directly by approvals.api's Channel-Override applier once Management
	approves a previously-queued override request: replaying this function IS the
	gate's own resolution, so it must never call gate_channel_override itself.

	`draft` inserts the document and stops there (see create_quotation's `save_as_draft`)."""
	items = _priced_items(dealer, markup_pct, lines, lenient=draft)

	doc = frappe.get_doc(
		{
			"doctype": "Quotation",
			"quotation_to": "Customer",
			"party_name": dealer,
			"company": default_company(),
			"transaction_date": today(),
			"valid_till": add_days(today(), int(validity_days)),
			"custom_markup_pct": markup_pct,
			"custom_freight": freight,
			"custom_delivery_pincode": delivery_pincode,
			"custom_inquiry": inquiries[0] if inquiries else None,
			"custom_order_channel": channel,
			"customer_address": customer_address,
			"shipping_address_name": shipping_address_name,
			"items": items,
		}
	)
	apply_tax_template(doc, resolve_tax_template_arg(dealer, taxes_and_charges))
	apply_terms(doc, payment_terms or None)
	doc.insert(ignore_permissions=True)
	clear_unrequested_default_tax(doc)
	if draft:
		return _serialize(doc)
	doc.flags.dms_prevalidated = True
	doc.submit()

	for inquiry in inquiries or []:
		frappe.db.set_value("Inquiry", inquiry, {"status": "Quoted", "linked_quotation": doc.name})

	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def add_quotation_line(quotation: str, item: str, qty: float):
	"""BRD C.11 trigger #5: amending a submitted quotation is audit-locked, same as
	the Channel Override gate on create_quotation -- an unauthorized caller gets
	`{"approvalRequired": True, "approval": {...}}` back instead of the updated
	quotation, and nothing changes until Management approves it (see
	approvals.api.gate_authorized_action / APPLIERS)."""
	_assert_can_manage_quotations()
	if _is_draft(quotation):
		# Not a submitted document, so trigger #5 doesn't apply -- edit it directly.
		return _add_quotation_line_action(quotation=quotation, item=item, qty=qty)
	from dms_erp.approvals.api import gate_authorized_action

	return gate_authorized_action(
		trigger_type="Amend Or Cancel Submitted Document",
		reference_doctype="Quotation",
		reference_name=quotation,
		reason=f"{frappe.session.user} is adding line {item} (qty {qty}) to quotation {quotation}.",
		action_fn=_add_quotation_line_action,
		action_kwargs=dict(quotation=quotation, item=item, qty=qty),
		applier_action="add_line",
	)


def _add_quotation_line_action(quotation: str, item: str, qty: float) -> dict:
	"""Unguarded core of add_quotation_line -- see gate_authorized_action. Re-checks
	the quotation's current lines at call time (not just at gate time), since
	nothing stops them changing between an unauthorized request being queued and
	Management deciding it."""
	doc = frappe.get_doc("Quotation", quotation)
	_guard_editable(doc)

	if any(row.item_code == item for row in doc.items):
		frappe.throw(_("{0} is already a line on this quotation — use update_quotation_line_qty.").format(item), frappe.ValidationError)

	lines = _lines_from_items(doc.items) + [{"item": item, "qty": qty}]
	return _amend_with_lines(doc, lines)


@frappe.whitelist(methods=["POST"])
def remove_quotation_line(quotation: str, item: str):
	"""BRD C.11 trigger #5 -- see add_quotation_line's docstring."""
	_assert_can_manage_quotations()
	if _is_draft(quotation):
		return _remove_quotation_line_action(quotation=quotation, item=item)
	from dms_erp.approvals.api import gate_authorized_action

	return gate_authorized_action(
		trigger_type="Amend Or Cancel Submitted Document",
		reference_doctype="Quotation",
		reference_name=quotation,
		reason=f"{frappe.session.user} is removing line {item} from quotation {quotation}.",
		action_fn=_remove_quotation_line_action,
		action_kwargs=dict(quotation=quotation, item=item),
		applier_action="remove_line",
	)


def _remove_quotation_line_action(quotation: str, item: str) -> dict:
	"""Unguarded core of remove_quotation_line -- see gate_authorized_action."""
	doc = frappe.get_doc("Quotation", quotation)
	_guard_editable(doc)

	lines = [l for l in _lines_from_items(doc.items) if l["item"] != item]
	if not lines:
		frappe.throw(_("A quotation must have at least one line — cancel it instead of removing the last one."), frappe.ValidationError)
	if len(lines) == len(doc.items):
		frappe.throw(_("{0} is not a line on this quotation.").format(item), frappe.ValidationError)

	return _amend_with_lines(doc, lines)


@frappe.whitelist(methods=["POST", "PUT"])
def update_quotation_line_qty(quotation: str, item: str, qty: float):
	"""BRD C.11 trigger #5 -- see add_quotation_line's docstring."""
	_assert_can_manage_quotations()
	if _is_draft(quotation):
		return _update_quotation_line_qty_action(quotation=quotation, item=item, qty=qty)
	from dms_erp.approvals.api import gate_authorized_action

	return gate_authorized_action(
		trigger_type="Amend Or Cancel Submitted Document",
		reference_doctype="Quotation",
		reference_name=quotation,
		reason=f"{frappe.session.user} is changing line {item}'s qty to {qty} on quotation {quotation}.",
		action_fn=_update_quotation_line_qty_action,
		action_kwargs=dict(quotation=quotation, item=item, qty=qty),
		applier_action="update_qty",
	)


def _update_quotation_line_qty_action(quotation: str, item: str, qty: float) -> dict:
	"""Unguarded core of update_quotation_line_qty -- see gate_authorized_action."""
	doc = frappe.get_doc("Quotation", quotation)
	_guard_editable(doc)

	if not any(row.item_code == item for row in doc.items):
		frappe.throw(_("{0} is not a line on this quotation.").format(item), frappe.ValidationError)

	lines = _lines_from_items(doc.items)
	for l in lines:
		if l["item"] == item:
			# A direct box-qty override invalidates whatever unit this line was
			# originally entered in (sheet 7.8) -- the display annotation would
			# otherwise go stale against the new qty.
			l["qty"] = qty
			l["entered_qty"] = None
			l["entered_uom"] = None
	return _amend_with_lines(doc, lines)


def _checked_markup(markup_pct) -> float:
	"""A markup below 0 would quietly price under the approved dealer rate -- a discount
	with no discount approval (BRD C.7.3 / C.11 #4) -- so it's refused outright."""
	try:
		value = float(markup_pct)
	except (TypeError, ValueError):
		frappe.throw(_("Markup must be a number."), frappe.ValidationError)
	if not 0 <= value <= 100:
		frappe.throw(_("Markup must be between 0 and 100%."), frappe.ValidationError)
	return value


@frappe.whitelist(methods=["POST", "PUT"])
def update_quotation_markup(quotation: str, markup_pct: float):
	"""Retail markup is a quotation-level override (BRD C.7.2) that every line's price is
	built from, so changing it re-prices the whole quotation. A draft is edited in place; a
	submitted one goes through the same cancel+amend cycle -- and the same BRD C.11
	trigger #5 approval gate for non-Management callers -- as a line edit."""
	_assert_can_manage_quotations()
	markup_pct = _checked_markup(markup_pct)
	if _is_draft(quotation):
		return _update_quotation_markup_action(quotation=quotation, markup_pct=markup_pct)
	from dms_erp.approvals.api import gate_authorized_action

	return gate_authorized_action(
		trigger_type="Amend Or Cancel Submitted Document",
		reference_doctype="Quotation",
		reference_name=quotation,
		reason=f"{frappe.session.user} is changing the markup to {markup_pct}% on quotation {quotation}.",
		action_fn=_update_quotation_markup_action,
		action_kwargs=dict(quotation=quotation, markup_pct=markup_pct),
		applier_action="update_markup",
	)


def _update_quotation_markup_action(quotation: str, markup_pct: float) -> dict:
	"""Unguarded core of update_quotation_markup -- see gate_authorized_action."""
	doc = frappe.get_doc("Quotation", quotation)
	_guard_editable(doc)
	return _amend_with_lines(doc, _lines_from_items(doc.items), markup_pct=_checked_markup(markup_pct))


def _checked_detail_edits(freight, delivery_pincode, valid_till, taxes_and_charges) -> dict:
	"""Validates and normalises update_quotation_details' arguments into a JSON-safe dict
	holding only what the caller actually sent (None = leave alone; "" for pincode/tax
	means clear it). It's stored as-is in an Approvals request's payload, so every value
	here must survive a JSON round trip."""
	edits: dict = {}
	if freight is not None:
		try:
			value = float(freight)
		except (TypeError, ValueError):
			frappe.throw(_("Freight must be a number."), frappe.ValidationError)
		if value < 0:
			frappe.throw(_("Freight can't be negative."), frappe.ValidationError)
		edits["freight"] = value
	if delivery_pincode is not None:
		edits["delivery_pincode"] = str(delivery_pincode).strip()
	if valid_till:
		value = getdate(valid_till)
		if value < getdate(today()):
			frappe.throw(_("Valid till can't be in the past."), frappe.ValidationError)
		edits["valid_till"] = str(value)
	if taxes_and_charges is not None:
		template = str(taxes_and_charges).strip()
		if template and not frappe.db.exists("Sales Taxes and Charges Template", template):
			frappe.throw(_("Tax template {0} doesn't exist.").format(template), frappe.ValidationError)
		edits["taxes_and_charges"] = template
	return edits


def _describe_detail_edits(doc, edits: dict) -> str:
	"""Human-readable before -> after for the Approvals queue's reason line."""
	parts = []
	if "freight" in edits:
		parts.append(f"freight {flt(doc.custom_freight):g} -> {edits['freight']:g}")
	if "taxes_and_charges" in edits:
		parts.append(f"tax {doc.taxes_and_charges or 'none'} -> {edits['taxes_and_charges'] or 'none'}")
	if "valid_till" in edits:
		parts.append(f"valid till {doc.valid_till} -> {edits['valid_till']}")
	if "delivery_pincode" in edits:
		parts.append(f"delivery pincode {doc.custom_delivery_pincode or '-'} -> {edits['delivery_pincode'] or '-'}")
	return ", ".join(parts)


def _change_dealer(doc, dealer: str):
	"""Moves a draft to another dealer, keeping its lines. Everything that described the old dealer is
	replaced or cleared, so ERPNext refills it from the new one; the lines are re-priced by the
	caller. A quotation answering an enquiry stays with the dealer who enquired."""
	if doc.get("custom_inquiry"):
		frappe.throw(
			_("{0} answers enquiry {1}, so its dealer can't be changed. Raise a new quotation instead.").format(
				doc.name, doc.custom_inquiry
			),
			frappe.ValidationError,
		)
	billing, shipping = default_billing_shipping_for(dealer)
	if not billing:
		frappe.throw(_("{0} has no billing address. Add one to the dealer first.").format(dealer), frappe.ValidationError)
	doc.party_name = dealer
	doc.customer_address, doc.shipping_address_name = billing, shipping
	for field in (
		"customer_name", "title", "address_display", "shipping_address", "contact_person", "contact_display",
		"contact_mobile", "contact_email", "customer_group", "territory", "tax_category", "billing_address_gstin",
		"place_of_supply", "gst_category", "payment_terms_template",
	):
		if doc.meta.has_field(field):
			doc.set(field, None)
	doc.set("payment_schedule", [])
	doc.title = doc.customer_name = frappe.db.get_value("Customer", dealer, "customer_name")


@frappe.whitelist(methods=["POST", "PUT"])
def update_draft_quotation(
	quotation: str,
	lines: list[dict],
	markup_pct: float,
	freight: float = 0,
	delivery_pincode: str | None = None,
	validity_days: int = 7,
	taxes_and_charges: str | None = None,
	channel: str | None = None,
	payment_terms: str | None = None,
	dealer: str | None = None,
):
	"""Saves the whole draft in place from the Quotation Builder: every line, the markup, freight,
	pincode, validity, tax template and channel. This is what reopening a draft in the builder
	and pressing Save draft does -- the counterpart of create_quotation(save_as_draft=True).

	Same rule as saving a new draft: no pricing, stock, catalog or approval checks here; they all
	run, with their usual messages, when the draft is submitted (submit_draft_quotation). A
	submitted quotation can't be changed this way -- that is the amend path with its approval gate."""
	_assert_can_manage_quotations()
	doc = frappe.get_doc("Quotation", quotation)
	if doc.docstatus != 0:
		frappe.throw(_("Only a draft quotation can be saved this way."), frappe.ValidationError)
	if doc.amended_from:
		frappe.throw(
			_("{0} is an amendment: edit it from the cancelled quotation {1}.").format(quotation, doc.amended_from),
			frappe.ValidationError,
		)
	if not lines:
		frappe.throw(_("At least one line is required."), frappe.ValidationError)
	markup_pct = _checked_markup(markup_pct)
	lines = normalize_order_line_uoms(lines)
	if channel:
		assert_valid_channel(channel)
		doc.custom_order_channel = channel

	if dealer and dealer != doc.party_name:
		_change_dealer(doc, dealer)
		if not channel:
			doc.custom_order_channel = auto_classify_channel(dealer, lines)

	assert_may_choose(doc.party_name, payment_terms, current=doc.payment_terms_template)
	apply_terms(doc, payment_terms)
	items = _priced_items(doc.party_name, markup_pct, lines, lenient=True)
	doc.custom_markup_pct = markup_pct
	_apply_detail_edits(
		doc,
		{
			"freight": freight,
			"delivery_pincode": delivery_pincode,
			"valid_till": add_days(today(), int(validity_days)),
			"taxes_and_charges": resolve_tax_template_arg(doc.party_name, taxes_and_charges),
		},
	)
	doc.items = []
	for item in items:
		doc.append("items", item)
	doc.save(ignore_permissions=True)
	clear_unrequested_default_tax(doc)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_quotation_details(
	quotation: str,
	freight: float | None = None,
	delivery_pincode: str | None = None,
	valid_till=None,
	taxes_and_charges: str | None = None,
):
	"""Edits a quotation's own header fields: freight, delivery pincode, valid-till date and
	tax template. None of them changes a line's rate (the lines are re-priced unchanged);
	freight and tax do change what the dealer pays, and the staff app's Total is items +
	freight, same as the print and the dealer portal's "total payable".

	A draft is edited in place. A submitted quotation takes the same cancel+amend cycle -- and
	the same BRD C.11 trigger #5 approval gate for non-Management callers -- as a line or
	markup edit; none of these fields is allow_on_submit, and that's the BRD's rule for
	anything beyond a small named list of fields (delivery date is its example)."""
	_assert_can_manage_quotations()
	edits = _checked_detail_edits(freight, delivery_pincode, valid_till, taxes_and_charges)
	if not edits:
		frappe.throw(_("Nothing to change."), frappe.ValidationError)
	if _is_draft(quotation):
		return _update_quotation_details_action(quotation=quotation, edits=edits)
	from dms_erp.approvals.api import gate_authorized_action

	doc = frappe.get_doc("Quotation", quotation)
	return gate_authorized_action(
		trigger_type="Amend Or Cancel Submitted Document",
		reference_doctype="Quotation",
		reference_name=quotation,
		reason=f"{frappe.session.user} is changing {_describe_detail_edits(doc, edits)} on quotation {quotation}.",
		action_fn=_update_quotation_details_action,
		action_kwargs=dict(quotation=quotation, edits=edits),
		applier_action="update_details",
	)


def _update_quotation_details_action(quotation: str, edits: dict) -> dict:
	"""Unguarded core of update_quotation_details -- see gate_authorized_action. Re-validates
	`edits` too: for a queued request, Management may approve it days after it was raised."""
	doc = frappe.get_doc("Quotation", quotation)
	_guard_editable(doc)
	edits = _checked_detail_edits(
		edits.get("freight"), edits.get("delivery_pincode"), edits.get("valid_till"), edits.get("taxes_and_charges")
	)
	return _amend_with_lines(doc, _lines_from_items(doc.items), edits=edits)


AMEND_ACTIONS = {
	"add_line": _add_quotation_line_action,
	"remove_line": _remove_quotation_line_action,
	"update_qty": _update_quotation_line_qty_action,
	"update_markup": _update_quotation_markup_action,
	"update_details": _update_quotation_details_action,
}


def preview_amend(
	action: str,
	quotation: str,
	item: str | None = None,
	qty: float | None = None,
	markup_pct: float | None = None,
	edits: dict | None = None,
) -> dict:
	"""BRD C.11 -- the side-by-side version Management approves against. Applies the
	queued edit to a copy of the lines and re-prices them exactly as the amend would
	(every line from the current approved price, _amend_with_lines), but saves nothing.
	Re-pricing is why "after" can differ on lines the edit didn't touch."""
	doc = frappe.get_doc("Quotation", quotation)
	before = [
		{"item": row.item_code, "itemName": row.item_name, "qty": row.qty, "rate": row.rate, "amount": row.amount}
		for row in doc.items
	]
	lines = _lines_from_items(doc.items)
	markup = float(doc.custom_markup_pct or 0)
	if action == "add_line":
		lines.append({"item": item, "qty": qty})
	elif action == "remove_line":
		lines = [l for l in lines if l["item"] != item]
	elif action == "update_qty":
		for l in lines:
			if l["item"] == item:
				l["qty"] = qty
	elif action == "update_markup":
		markup = _checked_markup(markup_pct)
	elif action == "update_details":
		# Lines are re-priced unchanged; what moves is the header, listed under "changes".
		pass
	else:
		frappe.throw(_("Unknown quotation edit {0}.").format(action), frappe.ValidationError)

	error = None
	try:
		priced = _priced_items(doc.party_name, markup, lines)
		after = [
			{
				"item": p["item_code"],
				"itemName": frappe.get_cached_value("Item", p["item_code"], "item_name"),
				"qty": p["qty"],
				"rate": p["rate"],
				"amount": p["rate"] * float(p["qty"]),
			}
			for p in priced
		]
	except frappe.ValidationError as e:
		# Approving would fail the same way -- show why instead of a made-up "after".
		after, error = None, str(e)
	return {
		"before": before,
		"after": after,
		"beforeNetTotal": doc.net_total,
		"afterNetTotal": sum(l["amount"] for l in after) if after is not None else None,
		"error": error,
		"changes": _detail_changes(doc, edits) if action == "update_details" and edits else [],
	}


def _detail_changes(doc, edits: dict) -> list[dict]:
	"""The header fields an update_details edit would change, as before/after pairs, for the
	Approvals diff -- the line table alone shows nothing for a freight or tax change."""
	changes = []
	if "freight" in edits:
		changes.append({"field": "Freight", "before": flt(doc.custom_freight), "after": edits["freight"]})
	if "taxes_and_charges" in edits:
		changes.append(
			{"field": "Tax template", "before": doc.taxes_and_charges or None, "after": edits["taxes_and_charges"] or None}
		)
	if "valid_till" in edits:
		changes.append({"field": "Valid till", "before": str(doc.valid_till), "after": edits["valid_till"]})
	if "delivery_pincode" in edits:
		changes.append(
			{
				"field": "Delivery pincode",
				"before": doc.custom_delivery_pincode or None,
				"after": edits["delivery_pincode"] or None,
			}
		)
	return changes


@frappe.whitelist(methods=["POST"])
def submit_draft_quotation(quotation: str):
	"""Finishes a draft from the staff app (saved from the Builder, made for a dealer's quote request,
	or left by the native "Create > Quotation" flow) instead of sending staff into Desk to press
	Submit.

	A discount over the approval threshold is queued, the same as on a new quotation, and the draft
	stays a draft until Management decides: quote requests arrive as drafts, so refusing outright
	left Accounts no way to give one a discount."""
	_assert_can_manage_quotations()
	doc = frappe.get_doc("Quotation", quotation)
	if doc.docstatus != 0:
		frappe.throw(_("Only a draft quotation can be submitted."), frappe.ValidationError)
	if doc.amended_from:
		from dms_erp.document_api import submit_amendment

		return submit_amendment("Quotation", quotation)
	if not doc.items:
		frappe.throw(_("Add at least one line before submitting."), frappe.ValidationError)

	from dms_erp.approvals.api import _discount_approval_threshold_pct, gate_document_creation

	threshold = _discount_approval_threshold_pct()
	discounts = {row.item_code: flt(row.discount_percentage) for row in doc.items if flt(row.discount_percentage) > threshold}
	if not discounts:
		return _submit_draft(quotation)
	if frappe.db.exists("Approval Request", {"status": "Pending", "reference_doctype": "Quotation", "payload": ["like", f'%"quotation": "{quotation}"%']}):
		frappe.throw(_("{0} is already waiting for Management approval.").format(quotation), frappe.ValidationError)
	return gate_document_creation(
		trigger_type="Discount Over Price List",
		reference_doctype="Quotation",
		reason=f"{frappe.session.user} applied a discount on draft {quotation}: {', '.join(f'{item} {pct:g}%' for item, pct in discounts.items())}.",
		create_fn=_submit_draft,
		create_kwargs={"quotation": quotation, "approved_discounts": discounts},
		applier_action="submit_draft",
	)


def _submit_draft(quotation: str, approved_discounts: dict | None = None) -> dict:
	"""Unguarded core of submit_draft_quotation, also replayed by approvals once a discount is approved.

	Re-prices every line from today's approved dealer price first (same _priced_items every other entry
	point uses), so a draft can never go out at the stale/zero numbers it was saved with. It then submits
	WITHOUT dms_prevalidated, on purpose: guard_native_submit still runs its address, catalog, discount
	and channel-override checks, which _priced_items alone doesn't cover. `approved_discounts` is what
	Management agreed to: a draft edited to give more than that since is not covered by it.

	The source Inquiry becomes Quoted/linked only if it is still Open, so submitting a draft late never
	overwrites an Inquiry that has since moved on."""
	doc = frappe.get_doc("Quotation", quotation)
	if doc.docstatus != 0:
		frappe.throw(_("Only a draft quotation can be submitted."), frappe.ValidationError)
	if approved_discounts is not None:
		from dms_erp.approvals.api import _discount_approval_threshold_pct

		threshold = _discount_approval_threshold_pct()
		for row in doc.items:
			pct = flt(row.discount_percentage)
			if pct > threshold and pct > flt(approved_discounts.get(row.item_code)):
				frappe.throw(
					_("The discount on {0} was raised after approval was asked for. Submit the draft again.").format(row.item_code),
					frappe.ValidationError,
				)

	items = _priced_items(doc.party_name, doc.custom_markup_pct or 0, _lines_from_items(doc.items))
	doc.items = []
	for item in items:
		doc.append("items", item)
	doc.flags.dms_discount_approved = approved_discounts is not None
	doc.save(ignore_permissions=True)
	doc.submit()

	if doc.custom_inquiry and frappe.db.get_value("Inquiry", doc.custom_inquiry, "status") == "Open":
		frappe.db.set_value("Inquiry", doc.custom_inquiry, {"status": "Quoted", "linked_quotation": doc.name})

	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_quotation_status(quotation: str, status: str, lost_reasons: list[str] | None = None, detailed_reason: str | None = None):
	"""Lost is the only status this sets directly — every other status (Ordered,
	the amend-driven states, etc.) is a side effect of some other action, not
	something a caller sets by hand. Reuses ERPNext's own `declare_enquiry_lost`
	rather than writing `status` on a submitted document ourselves; that's the
	native, safe way this doctype supports a manual post-submit status change.

	`declare_enquiry_lost` is a whitelisted Quotation document method, not a
	standalone importable function — it must be called on a loaded doc instance,
	with each reason as a {"lost_reason": ...} dict matching an existing
	Quotation Lost Reason record, not a plain string."""
	_assert_can_manage_quotations()

	if status != "Lost":
		frappe.throw(
			_("Only 'Lost' can be set directly — other statuses follow from create/amend/convert_to_order."),
			frappe.ValidationError,
		)

	doc = frappe.get_doc("Quotation", quotation)
	doc.declare_enquiry_lost(
		lost_reasons_list=[{"lost_reason": reason} for reason in (lost_reasons or [])],
		competitors=[],
		detailed_reason=detailed_reason,
	)
	return get_quotation(quotation)


def _draft_order_for(quotation: str) -> str | None:
	"""The unsubmitted Sales Order already made from this quotation, if any."""
	return frappe.db.get_value("Sales Order", {"custom_source_type": "Quotation", "custom_source_ref": quotation, "docstatus": 0}, "name")


@frappe.whitelist(methods=["POST"])
def convert_to_order(quotation: str, expected_dispatch=None, save_as_draft: bool = False, payment_terms: str | None = None):
	"""BRD C.11 trigger #1: converting a quotation whose value would push the
	dealer's committed order value over their configured credit limit is
	audit-locked -- an unauthorized caller gets `{"approvalRequired": True,
	"approval": {...}}` back instead of the new order, and nothing is created
	until Management approves it (see sales.credit_limit.gate_credit_limit).
	The quotation's own `grand_total` is exact (it's already priced and
	submitted), so this is a real check, not order_api.create_order's
	pre-creation estimate."""
	_assert_can_manage_quotations()
	qtn = frappe.get_doc("Quotation", quotation)
	chosen = {}
	if payment_terms:
		assert_may_choose(qtn.party_name, payment_terms, current=qtn.payment_terms_template)
		chosen["payment_terms"] = payment_terms

	if sbool(save_as_draft):
		# Like any draft order: nothing is placed or reserved, so no approval gate until it is submitted.
		return _convert_to_order(quotation, expected_dispatch, draft=True, **chosen)

	from dms_erp.sales.credit_limit import gate_credit_limit

	return gate_credit_limit(
		dealer=qtn.party_name,
		additional_value=qtn.grand_total,
		reference_doctype="Sales Order",
		applier_action="convert_to_order",
		create_fn=_convert_to_order,
		create_kwargs=dict(quotation=quotation, expected_dispatch=expected_dispatch, **chosen),
	)


def _convert_to_order(
	quotation: str,
	expected_dispatch=None,
	customer_po: str | None = None,
	ignore_permissions: bool = False,
	draft: bool = False,
	payment_terms: str | None = None,
) -> dict:
	"""Unguarded core of convert_to_order -- see gate_credit_limit. Re-fetches
	the Quotation fresh (the wrapper above already loaded one, just for its
	party_name/grand_total) since this also has to run standalone when replayed
	from an approved request."""
	from erpnext.selling.doctype.quotation.quotation import (
		_make_sales_order,
		make_sales_order,
	)

	from dms_erp.sales.order_api import finalize_new_order

	qtn = frappe.get_doc("Quotation", quotation)
	existing = _draft_order_for(quotation)
	if existing and draft:
		frappe.throw(
			_("{0} is already saved as a draft order, {1}. Submit that one instead of making another.").format(quotation, existing),
			frappe.ValidationError,
		)
	if existing:
		# Submitting the draft that is already there, with the prices it was made with (the quotation's), rather than
		# a second order. It is placed as of today, as a new conversion would be.
		so = frappe.get_doc("Sales Order", existing)
		so.transaction_date = today()
		if so.payment_terms_template:
			# Due dates counted from the day it was drafted could now fall before the order date.
			reset_schedule(so)
		if expected_dispatch:
			so.delivery_date = expected_dispatch
		if customer_po:
			so.po_no = customer_po
	else:
		if ignore_permissions:
			# The dealer-portal caller (dealer_portal_api.accept_quotation) is a DMS Dealer
			# session with no read permission on Quotation at all -- ownership and expiry
			# are that endpoint's own checks. Skips make_sales_order's wrapper, which only
			# adds ERPNext's own "quotation validity ended" check on top of this exact call.
			so = _make_sales_order(quotation, ignore_permissions=True)
		else:
			so = make_sales_order(quotation)
		# make_sales_order carries taxes_and_charges/taxes across from the quotation
		# verbatim -- if the quotation was itself untaxed, this new Sales Order's taxes
		# table starts empty too, and is just as exposed to ERPNext's own validate()-time
		# default-template auto-population as a directly-created order. See
		# sales.utils.apply_tax_template's docstring.
		if not so.get("taxes_and_charges"):
			so.flags.dont_auto_add_taxes = True
		# The order keeps the terms that were quoted; ERPNext's mapper would otherwise swap in the
		# dealer's current default.
		apply_terms(so, qtn.get("payment_terms_template") or None)
		if customer_po:
			# The dealer's own PO number, given when they accept the quotation on the
			# portal (dealer_portal_api.accept_quotation) -- staff-side conversion never
			# passes one, exactly as before.
			so.po_no = customer_po
		# BRD C.3.1 -- a quotation line's own delivery date carries into its order line.
		# ERPNext's mapper only copies same-named fields, and Quotation Item keeps it as
		# custom_delivery_date (Sales Order Item's is delivery_date), so it was silently
		# dropped and every line got expected_dispatch instead. A date already in the past
		# (an old quotation) isn't carried -- ERPNext refuses a line due before the order.
		line_dates = {row.name: row.custom_delivery_date for row in qtn.items if row.custom_delivery_date}
		for row in so.items:
			line_date = line_dates.get(row.quotation_item)
			if line_date and getdate(line_date) >= getdate(so.transaction_date):
				row.delivery_date = line_date
		if expected_dispatch:
			so.delivery_date = expected_dispatch
			# Only fills the gap for a line that never had its own delivery_date on
			# the Quotation -- a line the dealer already committed to a specific date
			# for shouldn't get silently overwritten just because the order-level
			# date was set.
			for row in so.items:
				if not row.delivery_date:
					row.delivery_date = expected_dispatch

	apply_terms(so, payment_terms or None)
	order = finalize_new_order(so, source_type="Quotation", source_ref=quotation, channel=qtn.custom_order_channel, draft=draft)
	if draft:
		return order  # the quotation and its inquiries are only closed when the order is really placed

	# Every inquiry this quotation closed out, not only custom_inquiry (the first
	# one) -- a quotation merged from several inquiries (staff, or a multi-item
	# enquiry from the dealer portal) otherwise left all but the first stuck at
	# "Quoted" forever after the order was placed.
	inquiries = frappe.get_all("Inquiry", filters={"linked_quotation": quotation}, pluck="name")
	if qtn.custom_inquiry and qtn.custom_inquiry not in inquiries:
		inquiries.append(qtn.custom_inquiry)
	for inquiry in inquiries:
		frappe.db.set_value("Inquiry", inquiry, {"status": "Converted to Order", "linked_sales_order": order["id"]})

	return order
