"""Bay Allocation (BRD §10.4-10.5) and scan-confirmed put-away (§11).

One allocation covers one inward load: every item of one supplier on that truck, across
Purchase Orders, each bay line carrying its own item, batch and order.

Confirming an allocation is the actual stock-effecting event: it posts one native
Purchase Receipt (one item row per bay line) so Bin/Stock Ledger Entry — not a
custom table — become the source of truth for what's on hand where. Scan-confirmed
put-away happens *after* that (the floor check that material actually landed where
the slip said) and does not move stock again; it just closes out the truck/slip.

When an Inward Truck item carries a real `purchase_order`/`purchase_order_item` (Phase
4), the posted Purchase Receipt links back to that PO line too — so ERPNext's own
`received_qty` tracking on the PO Item updates automatically, and the receipt rate
prefers the PO line's negotiated rate over the Phase 2 price proposal's purchaseCost.
A truck with no PO (poId is optional in the frontend too) still posts a standalone
receipt against just the supplier.

`_lot_qr_rows` (Phase 13) generates one QR image per bay split, encoding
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

from dms_erp.catalog.box_qty import qty_text
from dms_erp.catalog.utils import (
	item_pieces_per_box,
	item_sqft_per_box,
	item_sqm_per_box,
	item_weight_per_box_kg,
)
from dms_erp.pagination import clamp
from dms_erp.purchase.rates import suggested_rate
from dms_erp.qr_utils import qr_data_uri
from dms_erp.warehouse.bay_api import BAY_WRITE_ROLES
from dms_erp.warehouse.utils import (
	default_company,
	ensure_batch,
	get_bay,
	list_stock_lots,
	validate_allocation,
)


def _assert_can_allocate():
	if not set(frappe.get_roles(frappe.session.user)) & BAY_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can allocate bays."), frappe.PermissionError)


def weight_required() -> bool:
	return bool(frappe.utils.cint(frappe.db.get_single_value("DMS Warehouse Settings", "require_batch_weight")))


def _batch_weight_per_box_kg(batch_no: str | None) -> float | None:
	if not batch_no:
		return None
	return frappe.db.get_value("Batch", batch_no, "custom_batch_weight_kg")


def _supplier_invoice_ref(purchase_receipt: str | None) -> dict:
	# Lives on the Purchase Receipt, not the allocation slip -- claims_api reads the same
	# fields for a Shortage claim. Imported here because the two modules import each other.
	from dms_erp.finance.claims_api import _supplier_invoice_ref as read_ref

	return read_ref(purchase_receipt)


def _per_box(item: str, batch_no: str | None) -> dict:
	weight_per_box_kg = _batch_weight_per_box_kg(batch_no)
	if weight_per_box_kg is None:
		weight_per_box_kg = item_weight_per_box_kg(item)
	return {
		"weightPerBoxKg": weight_per_box_kg,
		"piecesPerBox": item_pieces_per_box(item),
		"sqftPerBox": item_sqft_per_box(item),
		"sqmPerBox": item_sqm_per_box(item),
	}


_TOTAL_KEYS = (
	("totalWeightKg", "weightPerBoxKg"),
	("totalPieces", "piecesPerBox"),
	("totalSqft", "sqftPerBox"),
	("totalSqm", "sqmPerBox"),
)


def _items_of(doc) -> list[dict]:
	"""The bay lines gathered per item, batch and order: what arrived, whichever bays it went to."""
	grouped: dict[tuple, dict] = {}
	for row in doc.lines:
		entry = grouped.setdefault(
			(row.item, row.batch_no, row.purchase_order),
			{"itemCode": row.item, "batchNumber": row.batch_no, "purchaseOrder": row.purchase_order, "qty": 0, "shortageQty": 0, "damagedQty": 0},
		)
		entry["qty"] += row.qty
		entry["shortageQty"] += row.shortage_qty or 0
		entry["damagedQty"] += row.damaged_qty or 0
	for entry in grouped.values():
		per_box = _per_box(entry["itemCode"], entry["batchNumber"])
		entry.update(per_box)
		for total, each in _TOTAL_KEYS:
			entry[total] = round(per_box[each] * entry["qty"], 4) if per_box[each] is not None else None
	return list(grouped.values())


def _serialize(doc) -> dict:
	items = _items_of(doc)
	# Filled at the top level only when the slip holds a single item; null otherwise.
	only = items[0] if len(items) == 1 else {}
	totals = {}
	for total, _each in _TOTAL_KEYS:
		values = [entry[total] for entry in items]
		totals[total] = None if not values or None in values else round(sum(values), 4)
	return {
		"id": doc.name,
		"slipNumber": doc.name,
		"inwardTruck": doc.inward_truck,
		"items": items,
		**{k: only.get(k) for k in ("itemCode", "batchNumber", "purchaseOrder", "weightPerBoxKg", "piecesPerBox", "sqftPerBox", "sqmPerBox")},
		**totals,
		"totalQty": doc.total_qty,
		"status": doc.status,
		"purchaseReceipt": doc.purchase_receipt,
		"shortageQty": doc.shortage_qty or 0,
		"damagedQty": doc.damaged_qty or 0,
		"claim": doc.claim,
		**_supplier_invoice_ref(doc.purchase_receipt),
		"allocations": [
			{
				"bayId": row.bay,
				"bayCode": frappe.db.get_value("Warehouse", row.bay, "custom_bay_code"),
				"qty": row.qty,
				"confirmed": bool(row.confirmed),
				"itemCode": row.item,
				"batchNumber": row.batch_no,
			}
			for row in doc.lines
		],
		"createdAt": doc.creation,
	}


def _names_with_item(item) -> set:
	return set(frappe.get_all("Bay Allocation Line", filters={"parenttype": "Bay Allocation", "item": item}, pluck="parent"))


def _created_between(filters: dict, from_date: str | None, to_date: str | None) -> None:
	"""creation is a datetime, so a bare "to" date would stop at midnight and drop the whole last day."""
	if from_date and to_date:
		filters["creation"] = ["between", [f"{from_date} 00:00:00", f"{to_date} 23:59:59"]]
	elif from_date:
		filters["creation"] = [">=", f"{from_date} 00:00:00"]
	elif to_date:
		filters["creation"] = ["<=", f"{to_date} 23:59:59"]


@frappe.whitelist(methods=["GET"])
def list_allocations(
	inward_truck: str | None = None,
	status: str | None = None,
	item: str | None = None,
	search: str | None = None,
	bay: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	limit, offset = clamp(limit, offset)
	filters = {}
	_created_between(filters, from_date, to_date)
	if inward_truck:
		filters["inward_truck"] = inward_truck
	if status:
		filters["status"] = status
	if item:
		filters["name"] = ["in", list(_names_with_item(item)) or [""]]
	if bay:
		with_bay = set(frappe.get_all("Bay Allocation Line", filters={"parenttype": "Bay Allocation", "bay": bay}, pluck="parent"))
		if "name" in filters:
			with_bay &= set(filters["name"][1])
		filters["name"] = ["in", list(with_bay) or [""]]
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		# The allocation number or the item: staff look an allocation up by what was put away.
		matches = set(frappe.get_all("Bay Allocation", filters={"name": pattern}, pluck="name")) | _names_with_item(pattern)
		if item:
			matches &= _names_with_item(item)
		if bay:
			matches &= with_bay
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


@frappe.whitelist(methods=["GET"])
def get_putaway_guide(allocation: str) -> list[dict]:
	"""What the person putting the boxes away needs for each line, in plain words: which kind of bay it is and how
	to keep the boxes there. A floor or buffer bay (no stand) gets the stacking instruction the suggestion gave
	(placement.plan, with the item's own box thickness); a stand bay says how boxes lean on the stand; a wall bay
	says it is one stack. Read by the Desk Bay Allocation form so it does not leave the user to work it out."""
	from dms_erp.warehouse import placement
	from dms_erp.warehouse.bay_config import (
		bay_placement,
		config_for_bay,
		load_configs,
		tile_dims,
	)
	from dms_erp.warehouse.utils import item_packing

	doc = frappe.get_doc("Bay Allocation", allocation)
	configs = load_configs()
	settings = placement.placement_settings()
	guide = []
	for row in doc.lines:
		bay = frappe.get_doc("Warehouse", row.bay)
		config = config_for_bay(bay, configs)
		bay_type = bay.get("custom_bay_type")
		if bay_type == "wall":
			kind, how = _("Wall bay"), _("One stack against the wall, up to {0} boxes. Another batch or category cannot join it.").format(int((config or {}).get("wall_max_boxes") or 0))
		elif bay_placement(bay, configs) == "floor":
			kind = _("Buffer bay (floor)") if bay_type == "buffer" else _("Floor bay")
			dims, thickness = tile_dims(row.item), item_packing(row.item)["boxThicknessMm"]
			plan = placement.plan(dims, row.qty, config, settings, thickness)
			how = (plan or {}).get("text") or _("Pile the boxes on the floor, one lot per stack.")
		elif bay_type == "main":
			kind, how = _("Stand bay"), _("Stand the boxes on edge and lean them on the stand, one in front of the other across the bay, slot by slot from the wall. Keep the back and front margin boxes free on the upper levels.")
		else:
			kind, how = (bay_type or "").replace("_", " ").title(), ""
		guide.append(
			{
				"bay": bay.get("custom_bay_code"),
				"item": row.item,
				"batch": row.batch_no,
				"qty": row.qty,
				"kind": kind,
				"how": how,
				"confirmed": bool(row.confirmed),
			}
		)
	return guide


def _match_truck_rows(truck, entries: list[dict]) -> None:
	"""Ties each entry to its item on the truck, and insists every item on the truck is accounted for:
	the slip closes the truck, so an item left off would never be received or reported short."""
	waiting = list(truck.items)
	# Entries naming their row go first, so one without a name cannot take it from them.
	for entry in sorted(entries, key=lambda e: not e.get("truck_item")):
		wanted = entry.get("truck_item")
		row = next((r for r in waiting if (r.name == wanted if wanted else r.item == entry["item"])), None)
		if not row or row.item != entry["item"]:
			frappe.throw(_("{0} is not on this truck.").format(entry["item"]), frappe.ValidationError)
		waiting.remove(row)
		entry["truck_row"] = row
	if waiting:
		frappe.throw(
			_("Every item on the truck must be listed. Missing: {0}. Enter it as short if it did not arrive.").format(
				", ".join(row.item for row in waiting)
			),
			frappe.ValidationError,
		)


@frappe.whitelist(methods=["POST"])
def create_allocation(
	item: str | None = None,
	total_qty: float | None = None,
	lines: list[dict] | str | None = None,
	batch_no: str | None = None,
	inward_truck: str | None = None,
	supplier: str | None = None,
	weight_per_box_kg: float | None = None,
	shortage_qty: float = 0,
	damaged_qty: float = 0,
	responsibility: str | None = None,
	supplier_invoice_no: str | None = None,
	supplier_invoice_date: str | None = None,
	items: list[dict] | str | None = None,
):
	"""`items` is everything being received: {item, truck_item?, batch_no?, total_qty?,
	weight_per_box_kg?, shortage_qty?, damaged_qty?, lines: [{bay, qty}]} each. A single item may
	still be given as item/total_qty/lines/... directly.

	7.11 -- batch_no is optional here: inward_api.add_truck/
	update_truck_batch is the preferred place to capture it, "while purchase
	of that item," rather than this (a separate, later, purely internal
	warehouse-placement step) being the first time it's ever asked for. A
	caller-supplied batch_no still wins when given (e.g. no inward_truck at
	all -- unallocated_stock_api's resolution path -- or correcting it here).

	BRD C.4.4 -- "shortage and damaged quantity" are captured at the same
	receipt moment this function already posts a Purchase Receipt at; on
	either being > 0, "responsibility is recorded ... [and] a claim ... is
	initiated" -- responsibility is required in that case, and one real
	Shortage claim (same claim_type/responsibility this app's Insurance
	Claim already modelled for exactly this, BRD C.8.3) is auto-filed
	against this receipt, not left as a manual follow-up step.

	BRD C.4.4 also lists the "supplier invoice reference" among what receipt captures:
	`supplier_invoice_no`/`supplier_invoice_date` go onto this Purchase Receipt's own
	custom fields (purchase/setup.py). Both optional -- the supplier's invoice doesn't
	always travel with the truck."""
	_assert_can_allocate()
	# ERP Desk's frappe.call sends lists as JSON text; the staff app sends them as a JSON body.
	entries = [dict(entry) for entry in frappe.parse_json(items) or []] or [
		{
			"item": item,
			"batch_no": batch_no,
			"total_qty": total_qty,
			"lines": lines,
			"weight_per_box_kg": weight_per_box_kg,
			"shortage_qty": shortage_qty,
			"damaged_qty": damaged_qty,
		}
	]

	truck = frappe.get_doc("Inward Truck", inward_truck) if inward_truck else None
	supplier = supplier or (truck.supplier if truck else None)
	if not supplier:
		frappe.throw(_("A supplier is required (directly, or via inward_truck)."), frappe.ValidationError)
	if any(not entry.get("item") for entry in entries):
		frappe.throw(_("Each received line needs an item."), frappe.ValidationError)
	if truck:
		_match_truck_rows(truck, entries)

	bay_totals: dict[str, float] = {}
	for entry in entries:
		row = entry.get("truck_row")
		entry["lines"] = frappe.parse_json(entry.get("lines")) or []
		entry["short"] = float(entry.get("shortage_qty") or 0)
		entry["damaged"] = float(entry.get("damaged_qty") or 0)
		if entry["short"] + entry["damaged"] > 0 and not responsibility:
			frappe.throw(
				_("Responsibility (Factory / Driver / Absorbed) is required when recording a shortage or damage."),
				frappe.ValidationError,
			)
		# Nothing to place is only possible for an item reported as not arrived.
		if not entry["lines"] and not entry["short"] + entry["damaged"]:
			frappe.throw(_("At least one bay allocation line is required for {0}.").format(entry["item"]), frappe.ValidationError)

		line_total = sum(float(l["qty"]) for l in entry["lines"])
		stated = entry.get("total_qty")
		if stated is not None and abs(line_total - float(stated)) > 0.01:
			frappe.throw(_("Allocation lines ({0}) must add up to the total quantity ({1}).").format(line_total, stated), frappe.ValidationError)

		entry["batch"] = entry.get("batch_no") or (row.batch_no if row else None)
		if entry["lines"] and not entry["batch"]:
			frappe.throw(
				_("A batch number is required for {0} (directly, or already captured on the inward_truck).").format(entry["item"]),
				frappe.ValidationError,
			)

		item_group = frappe.get_cached_value("Item", entry["item"], "item_group")
		entry["placed"] = []
		for line in entry["lines"]:
			# `bay` is always the human bay code (e.g. "A-01"), never the Warehouse doc's
			# own (company-abbreviation-suffixed) name — resolve it once, up front.
			bay = get_bay(line["bay"])
			# Everything this slip puts in the bay counts against its free space, not each line alone.
			bay_totals[bay.name] = bay_totals.get(bay.name, 0) + float(line["qty"])
			errors = [i for i in validate_allocation(bay.custom_bay_code, bay_totals[bay.name], item_group, entry["item"], entry["batch"]) if i["level"] == "error"]
			if errors:
				frappe.throw(errors[0]["message"], frappe.ValidationError)
			entry["placed"].append({"bay": bay.name, "qty": float(line["qty"])})

		# The PO line's rate stands, even at zero: ERPNext checks a receipt's rate against its order.
		# Goods with no order take the best known cost instead of going into stock for nothing.
		po_rate = frappe.db.get_value("Purchase Order Item", row.purchase_order_item, "rate") if row and row.purchase_order_item else None
		entry["rate"] = po_rate if po_rate is not None else suggested_rate(entry["item"], supplier)

	if not any(entry["placed"] for entry in entries):
		frappe.throw(_("At least one bay allocation line is required."), frappe.ValidationError)

	for entry in entries:
		if not entry["batch"]:
			continue
		weight = entry.get("weight_per_box_kg")
		if weight is None and weight_required() and not (_batch_weight_per_box_kg(entry["batch"]) or item_weight_per_box_kg(entry["item"])):
			# BRD C.1.3: the batch's weight is captured at inward. Off by default because an item with no
			# standard weight would then not be receivable until someone types one; a client turns it on
			# (DMS Warehouse Settings) once its items carry weights.
			frappe.throw(
				_("Enter the weight per box for {0} (batch {1}): it has no weight on the batch or the item.").format(
					entry["item"], entry["batch"]
				),
				frappe.ValidationError,
			)
		ensure_batch(entry["item"], entry["batch"], weight_per_box_kg=weight)
		if weight is not None:
			# BRD C.6.1 -- "the actual batch weight ... is entered when inventory is received".
			# The batch usually exists already (inward_api creates it when the batch number is
			# captured on the truck, at the item's standard weight), and ensure_batch never
			# touches an existing batch -- so a weight entered here was silently dropped.
			frappe.db.set_value("Batch", entry["batch"], "custom_batch_weight_kg", weight)

	total_short = sum(entry["short"] for entry in entries)
	total_damaged = sum(entry["damaged"] for entry in entries)
	bay_lines, receipt_items = [], []
	for entry in entries:
		row = entry.get("truck_row")
		order = (
			{"purchase_order": row.purchase_order, "purchase_order_item": row.purchase_order_item}
			if row and row.purchase_order and row.purchase_order_item
			else {}
		)
		for index, placed in enumerate(entry["placed"]):
			bay_lines.append(
				{
					"item": entry["item"],
					"batch_no": entry["batch"],
					"bay": placed["bay"],
					"qty": placed["qty"],
					"confirmed": 1,
					# BRD C.4.4 "shortage is linked to the PO".
					"purchase_order": row.purchase_order if row else None,
					"purchase_order_item": row.purchase_order_item if row else None,
					"shortage_qty": entry["short"] if index == 0 else 0,
					"damaged_qty": entry["damaged"] if index == 0 else 0,
				}
			)
			receipt_items.append(
				{
					"item_code": entry["item"],
					"qty": placed["qty"],
					"warehouse": placed["bay"],
					"batch_no": entry["batch"],
					"rate": entry["rate"],
					**order,
				}
			)

	alloc = frappe.get_doc(
		{
			"doctype": "Bay Allocation",
			"inward_truck": inward_truck,
			"total_qty": sum(line["qty"] for line in bay_lines),
			"status": "Confirmed",
			"shortage_qty": total_short,
			"damaged_qty": total_damaged,
			"lines": bay_lines,
		}
	)
	alloc.flags.posts_stock = True  # the Purchase Receipt is posted just below
	alloc.insert(ignore_permissions=True)

	pr = frappe.get_doc(
		{
			"doctype": "Purchase Receipt",
			"supplier": supplier,
			"company": default_company(),
			"posting_date": today(),
			"custom_supplier_invoice_no": (supplier_invoice_no or "").strip() or None,
			"custom_supplier_invoice_date": supplier_invoice_date or None,
			"items": receipt_items,
		}
	)
	pr.insert(ignore_permissions=True)
	pr.submit()

	alloc.purchase_receipt = pr.name

	if total_short + total_damaged > 0:
		from dms_erp.finance.claims_api import file_claim

		affected = [entry for entry in entries if entry["short"] + entry["damaged"] > 0]
		orders = sorted({e["truck_row"].purchase_order for e in affected if e.get("truck_row") and e["truck_row"].purchase_order})
		claim = file_claim(
			# Real money, not guessed: the same rate this receipt itself was just
			# posted at for every box actually received, applied to the boxes that
			# weren't.
			claim_amount=sum((e["short"] + e["damaged"]) * e["rate"] for e in affected),
			claim_type="Shortage",
			supplier=supplier,
			purchase_receipt=pr.name,
			responsibility=responsibility,
			remarks=(
				"Auto-filed at receipt — "
				+ "; ".join(f"{e['item']}: {e['short']:g} short, {e['damaged']:g} damaged" for e in affected)
				+ (f" (PO {', '.join(orders)})" if orders else "")
				+ (f", LR {truck.lr_number}" if truck else "")
				+ "."
			),
		)
		alloc.claim = claim["id"]

	alloc.save(ignore_permissions=True)

	if truck:
		for entry in entries:
			if entry["batch"]:
				entry["truck_row"].batch_no = entry["batch"]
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
	filters = {"item": item, "parenttype": "Bay Allocation"}
	if exclude_batch:
		filters["batch_no"] = ["!=", exclude_batch]
	last = None
	for batch_no in frappe.get_all("Bay Allocation Line", filters=filters, pluck="batch_no", order_by="creation desc", limit=20):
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


def _lot_qr_rows(allocation: str):
	"""One QR per bay split on this allocation — each encodes the same
	"PI-ITEM|<item>|<batch>|<bayCode>" format resolve_scan already parses. Not an endpoint: nothing
	prints the QR codes on their own any more, only the box-sticker data builds on them."""
	doc = frappe.get_doc("Bay Allocation", allocation)
	out = []
	for row in doc.lines:
		bay_code = frappe.get_cached_value("Warehouse", row.bay, "custom_bay_code")
		payload = f"PI-ITEM|{row.item}|{row.batch_no}|{bay_code}"
		out.append(
			{
				"itemCode": row.item,
				"batchNumber": row.batch_no,
				"purchaseOrder": row.purchase_order,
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
	top of the same QR payload _lot_qr_rows already generates. This is the
	data layer only: the sticker's actual visual layout is a Frappe Print Format,
	whose label size/printer hardware the BRD itself leaves for setup-time
	confirmation with Pacific, not something this endpoint can decide.

	The dealer sample sticker (BRD C.10) is a separate layout — see
	print_api.render_sample_sticker_html (the ERP "Pacific - Dealer Sample Sticker 90x45" print format) — built against the Sample &
	Display Management module instead of this one, since it has no batch/bay/PR
	fields to speak of, just a dealer-specific QR and the product name."""
	doc = frappe.get_doc("Bay Allocation", allocation)
	rows = []
	for qr in _lot_qr_rows(allocation):
		item_doc = frappe.get_cached_doc("Item", qr["itemCode"])
		batch = frappe.db.get_value("Batch", qr["batchNumber"], ["manufacturing_date", "custom_batch_weight_kg"], as_dict=True) or {}
		weight_per_box_kg = batch.get("custom_batch_weight_kg")
		if weight_per_box_kg is None:
			weight_per_box_kg = item_doc.custom_weight_per_box_kg
		order = qr["purchaseOrder"]
		rows.append(
			{
				**qr,
				"itemName": item_doc.item_name,
				"size": item_doc.custom_size,
				"finish": item_doc.custom_finish,
				"series": item_doc.custom_series,
				"dateOfManufacture": batch.get("manufacturing_date"),
				"piecesPerBox": item_doc.custom_pieces_per_box,
				"weightPerBoxKg": weight_per_box_kg,
				"purchaseReceipt": doc.purchase_receipt,
				"supplier": frappe.db.get_value("Purchase Order", order, "supplier") if order else None,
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
	(not a Print Format) so the staff app and ERP Desk can both open the same sheet in a
	new tab/window and hand off to the browser's own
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
		<div class="row"><span class="k">Bay:</span> {_esc(s.get('bayCode') or '')} &middot; <span class="k">Boxes:</span> {_esc(qty_text(s['itemCode'], s['qty']) if s.get('qty') else '—')}</div>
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
		lot = _preferred_lot(lots)
		return {"ok": True, "kind": "item", "lot": lot, "message": f"{lot['itemCode']} · {lot['batchNumber']} — {qty_text(lot['itemCode'], lot['boxes'])} in {lot['bayId']}"}

	return {"ok": False, "kind": "unknown", "message": f'No match for "{code}".'}


_SET_ASIDE_BAY_TYPES = {"damage", "insurance_claim", "blocked", "display"}


def _preferred_lot(lots: list[dict]) -> dict:
	"""Of the lots a scan matched, stock in an ordinary bay before stock set aside, then the biggest.
	A batch is often split (50 received, 2 later moved to the insurance-claim bay); taking the first
	match resolved the whole batch to the claim bay and told the floor "wrong bay" for the bay the
	allocation slip named."""

	def rank(lot: dict):
		bay_type = frappe.get_cached_value("Warehouse", lot["bayId"], "custom_bay_type")
		return (1 if bay_type in _SET_ASIDE_BAY_TYPES else 0, -float(lot.get("boxes") or 0))

	return min(lots, key=rank)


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
	lot = _preferred_lot(lots)
	return {"ok": True, "kind": "item", "lot": lot, "message": f"{lot['itemCode']} · {lot['batchNumber']} — {qty_text(lot['itemCode'], lot['boxes'])} in {lot['bayId']}"}


@frappe.whitelist(methods=["POST"])
def confirm_putaway(allocation: str):
	"""Floor confirmation only — stock was already posted when the allocation was
	created (see create_allocation)."""
	_assert_can_allocate()

	doc = frappe.get_doc("Bay Allocation", allocation)
	doc.status = "Placed"
	doc.save(ignore_permissions=True)  # the controller closes out the truck

	return _serialize(doc)
