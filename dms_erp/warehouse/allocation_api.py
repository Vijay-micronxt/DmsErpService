"""Bay Allocation (BRD §10.4-10.5) and scan-confirmed put-away (§11).

Confirming an allocation is the actual stock-effecting event: it posts a native
Purchase Receipt (one item row per bay split) so Bin/Stock Ledger Entry — not a
custom table — become the source of truth for what's on hand where. Scan-confirmed
put-away happens *after* that (the floor check that material actually landed where
the slip said) and does not move stock again; it just closes out the truck/slip.

When the Inward Truck carries a real `purchase_order`/`purchase_order_item` (Phase
4), the posted Purchase Receipt links back to that PO line too — so ERPNext's own
`received_qty` tracking on the PO Item updates automatically, and the receipt rate
prefers the PO line's negotiated rate over the Phase 2 price proposal's purchaseCost.
A truck with no PO (poId is optional in the frontend too) still posts a standalone
receipt against just the supplier.

`get_allocation_qr_codes` (Phase 13) generates one QR image per bay split, encoding
the exact "PI-ITEM|<item>|<batch>|<bayCode>" string `resolve_scan` below already
parses — so a scan straight off the printed slip resolves the lot with no new scan
format to support. Codes are generated on demand from `qrcode` (declared as this
app's own dependency in pyproject.toml/requirements.txt -- it's genuinely not
bundled by ERPNext itself, despite ERPNext having its own UPI/e-invoice QR
features; a prior version of this comment wrongly assumed it was, which left
`import qrcode` failing with ModuleNotFoundError on every site until fixed)
rather than stored: the payload is fully determined by the
allocation's own fields, so there's nothing here worth persisting.
"""

from html import escape as _esc

import frappe
from frappe import _
from frappe.utils import today

from dms_erp.catalog.utils import (
	item_pieces_per_box,
	item_sqft_per_box,
	item_sqm_per_box,
	item_weight_per_box_kg,
)
from dms_erp.pagination import clamp
from dms_erp.pricing.api import get_price_record
from dms_erp.qr_utils import qr_data_uri
from dms_erp.warehouse.bay_api import BAY_WRITE_ROLES
from dms_erp.warehouse.utils import default_company, ensure_batch, get_bay, list_stock_lots, validate_allocation


def _assert_can_allocate():
	if not set(frappe.get_roles(frappe.session.user)) & BAY_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can allocate bays."), frappe.PermissionError)


def _batch_weight_per_box_kg(batch_no: str | None) -> float | None:
	if not batch_no:
		return None
	return frappe.db.get_value("Batch", batch_no, "custom_batch_weight_kg")


def _supplier_invoice_ref(purchase_receipt: str | None) -> dict:
	# Lives on the Purchase Receipt, not the allocation slip -- claims_api reads the same
	# fields for a Shortage claim. Imported here because the two modules import each other.
	from dms_erp.finance.claims_api import _supplier_invoice_ref as read_ref

	return read_ref(purchase_receipt)


def _serialize(doc) -> dict:
	weight_per_box_kg = _batch_weight_per_box_kg(doc.batch_no)
	if weight_per_box_kg is None:
		weight_per_box_kg = item_weight_per_box_kg(doc.item)
	pieces_per_box = item_pieces_per_box(doc.item)
	sqft_per_box = item_sqft_per_box(doc.item)
	sqm_per_box = item_sqm_per_box(doc.item)
	return {
		"id": doc.name,
		"slipNumber": doc.name,
		"inwardTruck": doc.inward_truck,
		"purchaseOrder": doc.purchase_order,
		"itemCode": doc.item,
		"batchNumber": doc.batch_no,
		"totalQty": doc.total_qty,
		"status": doc.status,
		"purchaseReceipt": doc.purchase_receipt,
		"shortageQty": doc.shortage_qty or 0,
		"damagedQty": doc.damaged_qty or 0,
		"claim": doc.claim,
		**_supplier_invoice_ref(doc.purchase_receipt),
		"weightPerBoxKg": weight_per_box_kg,
		"totalWeightKg": (weight_per_box_kg or 0) * doc.total_qty if weight_per_box_kg is not None else None,
		"piecesPerBox": pieces_per_box,
		"totalPieces": (pieces_per_box or 0) * doc.total_qty if pieces_per_box is not None else None,
		"sqftPerBox": sqft_per_box,
		"totalSqft": (sqft_per_box or 0) * doc.total_qty if sqft_per_box is not None else None,
		"sqmPerBox": sqm_per_box,
		"totalSqm": round((sqm_per_box or 0) * doc.total_qty, 4) if sqm_per_box is not None else None,
		"allocations": [
			{"bayId": row.bay, "bayCode": frappe.db.get_value("Warehouse", row.bay, "custom_bay_code"), "qty": row.qty, "confirmed": bool(row.confirmed)}
			for row in doc.lines
		],
		"createdAt": doc.creation,
	}


@frappe.whitelist(methods=["GET"])
def list_allocations(
	inward_truck: str | None = None,
	status: str | None = None,
	item: str | None = None,
	search: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	limit, offset = clamp(limit, offset)
	filters = {}
	if inward_truck:
		filters["inward_truck"] = inward_truck
	if status:
		filters["status"] = status
	if item:
		filters["item"] = item
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		# The allocation number or the item: staff look an allocation up by what was put away.
		matches = set(frappe.get_all("Bay Allocation", filters={"name": pattern}, pluck="name")) | set(
			frappe.get_all("Bay Allocation", filters={"item": pattern}, pluck="name")
		)
		filters["name"] = ["in", list(matches) or [""]]
	total = frappe.db.count("Bay Allocation", filters=filters)
	names = frappe.get_all(
		"Bay Allocation", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize(frappe.get_doc("Bay Allocation", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_allocation(allocation: str):
	return _serialize(frappe.get_doc("Bay Allocation", allocation))


@frappe.whitelist(methods=["POST"])
def create_allocation(
	item: str,
	total_qty: float,
	lines: list[dict],
	batch_no: str | None = None,
	inward_truck: str | None = None,
	supplier: str | None = None,
	weight_per_box_kg: float | None = None,
	shortage_qty: float = 0,
	damaged_qty: float = 0,
	responsibility: str | None = None,
	supplier_invoice_no: str | None = None,
	supplier_invoice_date: str | None = None,
):
	"""7.11 -- batch_no is now optional here: inward_api.add_truck/
	update_truck_batch is the preferred place to capture it, "while purchase
	of that item," rather than this (a separate, later, purely internal
	warehouse-placement step) being the first time it's ever asked for. A
	caller-supplied batch_no still wins when given (e.g. no inward_truck at
	all -- unallocated_stock_api's resolution path -- or correcting it here).

	BRD C.4.4 -- "shortage and damaged quantity" are captured at the same
	receipt moment this function already posts a Purchase Receipt at; on
	either being > 0, "responsibility is recorded ... [and] a claim ... is
	initiated" -- responsibility is required in that case, and a real
	Shortage claim (same claim_type/responsibility this app's Insurance
	Claim already modelled for exactly this, BRD C.8.3) is auto-filed
	against this receipt, not left as a manual follow-up step.

	BRD C.4.4 also lists the "supplier invoice reference" among what receipt captures:
	`supplier_invoice_no`/`supplier_invoice_date` go onto this Purchase Receipt's own
	custom fields (purchase/setup.py). Both optional -- the supplier's invoice doesn't
	always travel with the truck."""
	_assert_can_allocate()

	if (shortage_qty or 0) + (damaged_qty or 0) > 0 and not responsibility:
		frappe.throw(
			_("Responsibility (Factory / Driver / Absorbed) is required when recording a shortage or damage."),
			frappe.ValidationError,
		)

	if not lines:
		frappe.throw(_("At least one bay allocation line is required."), frappe.ValidationError)

	line_total = sum(float(l["qty"]) for l in lines)
	if abs(line_total - float(total_qty)) > 0.01:
		frappe.throw(_("Allocation lines ({0}) must add up to the total quantity ({1}).").format(line_total, total_qty), frappe.ValidationError)

	item_group = frappe.get_cached_value("Item", item, "item_group")
	resolved_lines = []
	for line in lines:
		# `bay` is always the human bay code (e.g. "A-01"), never the Warehouse doc's
		# own (company-abbreviation-suffixed) name — resolve it once, up front.
		bay = get_bay(line["bay"])
		errors = [i for i in validate_allocation(bay.custom_bay_code, float(line["qty"]), item_group) if i["level"] == "error"]
		if errors:
			frappe.throw(errors[0]["message"], frappe.ValidationError)
		resolved_lines.append({"bay_name": bay.name, "qty": float(line["qty"])})

	truck = frappe.get_doc("Inward Truck", inward_truck) if inward_truck else None
	supplier = supplier or (truck.supplier if truck else None)
	if not supplier:
		frappe.throw(_("A supplier is required (directly, or via inward_truck)."), frappe.ValidationError)

	batch_no = batch_no or (truck.batch_no if truck else None)
	if not batch_no:
		frappe.throw(_("A batch number is required (directly, or already captured on the inward_truck)."), frappe.ValidationError)

	ensure_batch(item, batch_no, weight_per_box_kg=weight_per_box_kg)
	if weight_per_box_kg is not None:
		# BRD C.6.1 -- "the actual batch weight ... is entered when inventory is received".
		# The batch usually exists already (inward_api creates it when the batch number is
		# captured on the truck, at the item's standard weight), and ensure_batch never
		# touches an existing batch -- so a weight entered here was silently dropped.
		frappe.db.set_value("Batch", batch_no, "custom_batch_weight_kg", weight_per_box_kg)

	alloc = frappe.get_doc(
		{
			"doctype": "Bay Allocation",
			"inward_truck": inward_truck,
			"item": item,
			"batch_no": batch_no,
			"total_qty": total_qty,
			"status": "Confirmed",
			# `purchase_order` has long existed as a real field here but was never
			# actually set -- BRD C.4.4's "shortage is linked to the PO" (and every
			# other reader of this field) needs it populated, not just present.
			"purchase_order": truck.purchase_order if truck else None,
			"shortage_qty": shortage_qty or 0,
			"damaged_qty": damaged_qty or 0,
			"lines": [{"bay": l["bay_name"], "qty": l["qty"], "confirmed": 1} for l in resolved_lines],
		}
	)
	alloc.insert(ignore_permissions=True)

	# Prefer the PO line's own negotiated rate (now that Phase 4 has real POs) over
	# the Phase 2 price proposal's purchaseCost, which was only ever a stand-in.
	po_item_row = frappe.db.get_value("Purchase Order Item", truck.purchase_order_item, "rate") if truck and truck.purchase_order_item else None
	if po_item_row is not None:
		rate = po_item_row
	else:
		price_record = get_price_record(item)
		rate = (price_record or {}).get("purchaseCost") or 0

	pr = frappe.get_doc(
		{
			"doctype": "Purchase Receipt",
			"supplier": supplier,
			"company": default_company(),
			"posting_date": today(),
			"custom_supplier_invoice_no": (supplier_invoice_no or "").strip() or None,
			"custom_supplier_invoice_date": supplier_invoice_date or None,
			"items": [
				{
					"item_code": item,
					"qty": l["qty"],
					"warehouse": l["bay_name"],
					"batch_no": batch_no,
					"rate": rate,
					**(
						{"purchase_order": truck.purchase_order, "purchase_order_item": truck.purchase_order_item}
						if truck and truck.purchase_order and truck.purchase_order_item
						else {}
					),
				}
				for l in resolved_lines
			],
		}
	)
	pr.insert(ignore_permissions=True)
	pr.submit()

	alloc.purchase_receipt = pr.name

	if (shortage_qty or 0) + (damaged_qty or 0) > 0:
		from dms_erp.finance.claims_api import file_claim

		claim = file_claim(
			# Real money, not guessed: the same rate this receipt itself was just
			# posted at for every box actually received, applied to the boxes that
			# weren't.
			claim_amount=(shortage_qty + damaged_qty) * rate,
			claim_type="Shortage",
			supplier=supplier,
			purchase_receipt=pr.name,
			responsibility=responsibility,
			remarks=(
				f"Auto-filed at receipt — {shortage_qty} short, {damaged_qty} damaged"
				f"{f' (PO {truck.purchase_order})' if truck and truck.purchase_order else ''}"
				f"{f', LR {truck.lr_number}' if truck else ''}."
			),
		)
		alloc.claim = claim["id"]

	alloc.save(ignore_permissions=True)

	if truck:
		truck.batch_no = batch_no
		truck.allocation_slip = alloc.name
		truck.save(ignore_permissions=True)

	return _serialize(alloc)


@frappe.whitelist(methods=["GET"])
def suggest_batch_weight(item: str, exclude_batch: str | None = None) -> dict:
	"""BRD C.6.1 -- "for a repeat PO, the system can reference the last received batch's
	weight." Received = has a Bay Allocation (the receipt this module posts), newest first,
	with a weight recorded. A suggestion to pre-fill the receipt form, never applied by
	itself: the manufacturer's material can change between batches. `exclude_batch` skips
	the batch being received now, which may already exist from inward."""
	_assert_can_allocate()
	filters = {"item": item}
	if exclude_batch:
		filters["batch_no"] = ["!=", exclude_batch]
	last = None
	for batch_no in frappe.get_all("Bay Allocation", filters=filters, pluck="batch_no", order_by="creation desc", limit=20):
		weight = frappe.db.get_value("Batch", batch_no, "custom_batch_weight_kg") if batch_no else None
		if weight:
			last = {"batch": batch_no, "weightPerBoxKg": weight}
			break
	return {
		"lastBatch": last["batch"] if last else None,
		"lastBatchWeightPerBoxKg": last["weightPerBoxKg"] if last else None,
		"standardWeightPerBoxKg": item_weight_per_box_kg(item) or None,
	}


@frappe.whitelist(methods=["POST", "PUT"])
def mark_allocation_printed(allocation: str):
	_assert_can_allocate()
	doc = frappe.get_doc("Bay Allocation", allocation)
	doc.status = "Printed"
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["GET"])
def get_allocation_qr_codes(allocation: str):
	"""One QR per bay split on this allocation slip — each encodes the same
	"PI-ITEM|<item>|<batch>|<bayCode>" format resolve_scan already parses."""
	doc = frappe.get_doc("Bay Allocation", allocation)
	out = []
	for row in doc.lines:
		bay_code = frappe.get_cached_value("Warehouse", row.bay, "custom_bay_code")
		payload = f"PI-ITEM|{doc.item}|{doc.batch_no}|{bay_code}"
		out.append(
			{
				"bayId": row.bay,
				"bayCode": bay_code,
				"qty": row.qty,
				"payload": payload,
				"qrCode": qr_data_uri(payload),
			}
		)
	return out


@frappe.whitelist(methods=["GET"])
def get_box_sticker_data(allocation: str):
	"""BRD C.6.4 box/inward sticker layout — one row per bay split, everything the
	sticker Print Format needs (company item code, product name, size/finish/series,
	batch + date of manufacture, bay, boxes, weight, PR + supplier references), on
	top of the same QR payload get_allocation_qr_codes already generates. This is the
	data layer only: the sticker's actual visual layout is a Frappe Print Format,
	whose label size/printer hardware the BRD itself leaves for setup-time
	confirmation with Pacific, not something this endpoint can decide.

	The dealer sample sticker (BRD C.10) is a separate layout — see
	catalog.sample_api.render_sample_sticker_html — built against the Sample &
	Display Management module instead of this one, since it has no batch/bay/PR
	fields to speak of, just a dealer-specific QR and the product name."""
	doc = frappe.get_doc("Bay Allocation", allocation)
	item_doc = frappe.get_cached_doc("Item", doc.item)
	batch = frappe.db.get_value("Batch", doc.batch_no, ["manufacturing_date", "custom_batch_weight_kg"], as_dict=True) or {}
	weight_per_box_kg = batch.get("custom_batch_weight_kg")
	if weight_per_box_kg is None:
		weight_per_box_kg = item_doc.custom_weight_per_box_kg

	po_supplier = None
	if doc.purchase_order:
		po_supplier = frappe.db.get_value("Purchase Order", doc.purchase_order, "supplier")

	rows = []
	for qr in get_allocation_qr_codes(allocation):
		rows.append(
			{
				**qr,
				"itemCode": doc.item,
				"itemName": item_doc.item_name,
				"size": item_doc.custom_size,
				"finish": item_doc.custom_finish,
				"series": item_doc.custom_series,
				"batchNumber": doc.batch_no,
				"dateOfManufacture": batch.get("manufacturing_date"),
				"piecesPerBox": item_doc.custom_pieces_per_box,
				"weightPerBoxKg": weight_per_box_kg,
				"purchaseReceipt": doc.purchase_receipt,
				"purchaseOrder": doc.purchase_order,
				"supplier": po_supplier,
			}
		)
	return rows


@frappe.whitelist(methods=["POST"])
def print_box_stickers(allocation: str, copies_per_box: int = 1):
	"""BRD C.6.4 "per-box print run" — one sticker entry per physical box (not per
	bay split), so a bay split of 60 boxes yields 60 (× copies_per_box) sticker
	entries the Print Format renders one-per-page from. `copies_per_box` covers a
	reprint (e.g. a damaged label) without re-running the whole allocation."""
	_assert_can_allocate()

	if copies_per_box < 1:
		frappe.throw(_("copies_per_box must be at least 1."), frappe.ValidationError)

	rows = get_box_sticker_data(allocation)
	stickers = []
	for row in rows:
		box_count = int(row["qty"]) * int(copies_per_box)
		stickers.extend([row] * box_count)
	return {"allocation": allocation, "count": len(stickers), "stickers": stickers}


_BOX_STICKER_CSS = """
	@page { size: 4in 2in; margin: 0.08in; }
	* { box-sizing: border-box; }
	body { margin: 0; font-family: -apple-system, Helvetica, Arial, sans-serif; }
	.sticker { width: 4in; height: 2in; padding: 0.1in 0.14in; display: flex; gap: 0.12in; page-break-after: always; }
	.sticker:last-child { page-break-after: auto; }
	.sticker .qr { width: 1in; height: 1in; flex-shrink: 0; }
	.sticker .info { font-size: 9pt; line-height: 1.35; overflow: hidden; }
	.sticker .info .code { font-size: 12pt; font-weight: 700; }
	.sticker .info .name { font-size: 10pt; font-weight: 600; }
	.sticker .info .row .k { color: #555; }
"""


@frappe.whitelist(methods=["GET", "POST"])
def render_box_stickers_html(allocation: str, copies_per_box: int = 1) -> str:
	"""BRD C.6.4's actual sticker layout — print_box_stickers' data (one entry per
	physical box) rendered as a real printable HTML sheet, sized to a standard 4x2in
	label via @page CSS. Returned as a plain HTML string in the ordinary JSON envelope
	(not a Desk Print Format, which this API-only app deliberately avoids — see the
	"no request from this app should ever redirect into /app" note in hooks.py) so the
	frontend can open it in a new tab/window and hand off to the browser's own
	Print / Save-as-PDF, which is also where the BRD's setup-time label size/printer
	confirmation with Pacific ultimately gets applied."""
	payload = print_box_stickers(allocation, copies_per_box)
	cards = []
	for s in payload["stickers"]:
		weight = s.get("weightPerBoxKg")
		weight_label = f"{weight} kg" if weight is not None else "—"
		dom = s.get("dateOfManufacture")
		series_label = f" &middot; {_esc(s['series'])}" if s.get("series") else ""
		cards.append(
			f"""<div class="sticker">
	<img class="qr" src="{s['qrCode']}" alt="QR">
	<div class="info">
		<div class="code">{_esc(s['itemCode'])}</div>
		<div class="name">{_esc(s.get('itemName') or '')}{series_label}</div>
		<div class="row"><span class="k">Size/Finish:</span> {_esc(s.get('size') or '—')} / {_esc(s.get('finish') or '—')}</div>
		<div class="row"><span class="k">Batch:</span> {_esc(s['batchNumber'] or '')}</div>
		<div class="row"><span class="k">DOM:</span> {_esc(str(dom) if dom else '—')}</div>
		<div class="row"><span class="k">Weight:</span> {weight_label}</div>
		<div class="row"><span class="k">Bay:</span> {_esc(s.get('bayCode') or '')} &middot; <span class="k">Boxes:</span> {_esc(str(s.get('qty') or '—'))}</div>
		<div class="row"><span class="k">PR:</span> {_esc(s.get('purchaseReceipt') or '—')} &middot; {_esc(s.get('supplier') or '—')}</div>
	</div>
</div>"""
		)
	return f"<!doctype html><html><head><meta charset='utf-8'><title>Box Stickers</title><style>{_BOX_STICKER_CSS}</style></head><body>{''.join(cards)}</body></html>"


@frappe.whitelist(methods=["GET"])
def resolve_scan(code: str):
	"""Read-only lookup mirroring the frontend's PI-BAY|/PI-ITEM|-prefixed codes, plus
	bare bay-code / item-code / batch-number manual entry."""
	code = (code or "").strip()
	if not code:
		return {"ok": False, "kind": "unknown", "message": "Enter or scan a code."}
	upper = code.upper()

	if upper.startswith("PI-BAY|"):
		bay_code = code[len("PI-BAY|"):]
		return _resolve_bay_code(bay_code)

	if upper.startswith("PI-ITEM|"):
		parts = code.split("|")
		item_code = parts[1] if len(parts) > 1 else ""
		batch = parts[2] if len(parts) > 2 else ""
		bay_code = parts[3] if len(parts) > 3 else None
		return _resolve_lot(item_code, batch, bay_code)

	bay_name = frappe.db.get_value("Warehouse", {"custom_bay_code": upper}, "name")
	if bay_name:
		return _resolve_bay_code(upper)

	lots = [l for l in list_stock_lots() if l["itemCode"].upper() == upper or l["batchNumber"].upper() == upper]
	if lots:
		lot = lots[0]
		return {"ok": True, "kind": "item", "lot": lot, "message": f"{lot['itemCode']} · {lot['batchNumber']} — {lot['boxes']} boxes in {lot['bayId']}"}

	return {"ok": False, "kind": "unknown", "message": f'No match for "{code}".'}


def _resolve_bay_code(bay_code: str):
	name = frappe.db.get_value("Warehouse", {"custom_bay_code": bay_code.upper()}, "name")
	if not name:
		return {"ok": False, "kind": "unknown", "message": f'No bay found for code "{bay_code}".'}
	bay = frappe.get_doc("Warehouse", name)
	return {"ok": True, "kind": "bay", "bay": {"id": bay.name, "code": bay.custom_bay_code, "type": bay.custom_bay_type}, "message": f"{bay.custom_bay_code} — {bay.custom_bay_type}"}


def _resolve_lot(item_code: str, batch: str, bay_code: str | None):
	lots = [
		l
		for l in list_stock_lots()
		if l["itemCode"].upper() == item_code.upper()
		and l["batchNumber"].upper() == batch.upper()
		and (not bay_code or frappe.get_cached_value("Warehouse", l["bayId"], "custom_bay_code") == bay_code.upper())
	]
	if not lots:
		return {"ok": False, "kind": "unknown", "message": f"No stock found for {item_code} · {batch}."}
	lot = lots[0]
	return {"ok": True, "kind": "item", "lot": lot, "message": f"{lot['itemCode']} · {lot['batchNumber']} — {lot['boxes']} boxes in {lot['bayId']}"}


@frappe.whitelist(methods=["POST"])
def confirm_putaway(allocation: str):
	"""Floor confirmation only — stock was already posted when the allocation was
	created (see create_allocation)."""
	_assert_can_allocate()

	doc = frappe.get_doc("Bay Allocation", allocation)
	doc.status = "Placed"
	doc.save(ignore_permissions=True)

	if doc.inward_truck:
		truck = frappe.get_doc("Inward Truck", doc.inward_truck)
		truck.status = "Put-away"
		truck.save(ignore_permissions=True)

	return _serialize(doc)
