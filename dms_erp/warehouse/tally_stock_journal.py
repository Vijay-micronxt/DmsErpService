"""A Tally Stock Journal as Stock Entries, shaped like the ones the migration made.

A Stock Journal is two lists of stock lines: what is consumed (out) and what is produced (in). Tally uses it
both to move stock between godowns and to turn some stock into other stock (tiles of several designs becoming
"Assorted Tiles", a shortage made good from another batch), and nothing on the voucher says which it was. The
lines do: when exactly the same quantity of each item and batch comes in as goes out, it is a move, and one
Material Transfer records it. Anything else is a Material Issue for what goes out and a Material Receipt for
what comes in. ERPNext's "Repack" would hold both halves in one document, but it spreads the outgoing value over
a single finished item and refuses several of them, which real journals have.

The receipt half carries the voucher id with ":IN" on the end, as the migration tagged it, so each document has
its own id and both are still found as this voucher (see tally_vouchers.known_guids)."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from dms_erp.warehouse import tally_vouchers as V

IN_SUFFIX = ":IN"
TOLERANCE = 0.0001


def _stock_line(row: dict, company: str, cache: dict, new_batches: list) -> dict:
	item = V._clean(row.get("item"))
	if not item or not frappe.db.exists("Item", item):
		raise V.TallyVoucherError(_("Item not in the ERP: {0}").format(item or "(blank)"))
	has_batch, stock_uom = frappe.get_cached_value("Item", item, ["has_batch_no", "stock_uom"])
	godown = V._clean(row.get("godown"))
	warehouse = V.resolve_warehouse(godown, company, cache)
	if not warehouse:
		raise V.TallyVoucherError(_("Godown not in the ERP: {0}").format(godown or "(blank)"))
	qty = abs(V.parse_tally_qty(V._whole_units(row.get("quantity")), item, stock_uom))
	if not qty:
		raise V.TallyVoucherError(_("{0}: quantity {1} is not a movement.").format(item, V._clean(row.get("quantity"))))
	batch = None
	if cint(has_batch):
		label = V._clean(row.get("batch"))
		if not label:
			raise V.TallyVoucherError(_("Batch missing on {0}.").format(item))
		# Stock can arrive in a batch nobody has seen (that is what re-batching is); it cannot leave one.
		batch = V._ensure_batch(label, item, new_batches) if row["inward"] else V.resolve_batch(label, item)
		if not batch:
			raise V.TallyVoucherError(_("Batch not in the ERP: {0} / {1}").format(item, label))
	return {"item": item, "uom": stock_uom, "batch": batch, "warehouse": warehouse, "qty": qty, "rate": abs(flt(row.get("amount"))) / qty, "row": row}


def _is_move(outs: list, ins: list) -> bool:
	"""Whether every item and batch comes in by exactly as much as it goes out."""
	net = defaultdict(float)
	for line in outs:
		net[(line["item"], line["batch"])] -= line["qty"]
	for line in ins:
		net[(line["item"], line["batch"])] += line["qty"]
	return bool(outs and ins) and all(abs(q) < TOLERANCE for q in net.values())


def _paired(outs: list, ins: list) -> list:
	"""(out line, warehouse it goes to, quantity) for a move. Tally lists the two sides separately, so one source
	may feed several bays and the reverse. A part that lands back in the bay it left is no movement at all, and
	ERPNext refuses a transfer from a warehouse to itself."""
	waiting = defaultdict(list)
	for line in ins:
		waiting[(line["item"], line["batch"])].append([line["warehouse"], line["qty"]])
	out = []
	for line in outs:
		left = line["qty"]
		targets = waiting[(line["item"], line["batch"])]
		# its own bay first, so what stays put cancels out instead of being moved away and back
		targets.sort(key=lambda t: t[0] != line["warehouse"])
		for target in targets:
			take = min(left, target[1])
			if take < TOLERANCE:
				continue
			target[1] -= take
			left -= take
			if target[0] != line["warehouse"]:
				out.append((line, target[0], take))
	return out


def _entry_row(line: dict, qty: float, source=None, target=None) -> dict:
	row = {
		"item_code": line["item"],
		"qty": qty,
		"uom": line["uom"],
		"stock_uom": line["uom"],
		"conversion_factor": 1,
		"s_warehouse": source,
		"t_warehouse": target,
		"basic_rate": line["rate"],
		"allow_zero_valuation_rate": 1,
		# Tally's figure is what arriving stock is worth; leaving stock is valued by the ERP's own books.
		"set_basic_rate_manually": 1 if target and not source else 0,
		"tally_qty_text": V._boxes_and_pieces(line["row"].get("quantity")),
		"tally_qty_value": line["qty"],
		**V._row_tally_fields(line["row"]),
	}
	if line["batch"]:
		row.update({"batch_no": line["batch"], "use_serial_batch_fields": 1})
	return row


def build_stock_journal(voucher: dict, company: str, cache: dict, new_batches: list) -> list:
	"""The draft Stock Entries (one or two, inserted, not submitted) for one Stock Journal voucher."""
	rows = voucher.get("rows") or []
	if not rows:
		raise V.TallyVoucherError(_("The voucher has no stock lines."))
	if any("inward" not in r for r in rows):
		# without the direction every line would be a guess, and a wrong guess moves stock the wrong way
		raise V.TallyVoucherError(_("Update the sync agent on the Tally PC: it does not say which Stock Journal lines come in."))
	lines = [{**_stock_line(r, company, cache, new_batches), "inward": bool(r["inward"])} for r in rows]
	outs = [x for x in lines if not x["inward"]]
	ins = [x for x in lines if x["inward"]]

	if _is_move(outs, ins):
		moves = [_entry_row(line, qty, source=line["warehouse"], target=target) for line, target, qty in _paired(outs, ins)]
		if not moves:
			raise V.TallyVoucherError(_("Everything on this Stock Journal ends in the bay it started in, so there is nothing to move."))
		planned = [("Material Transfer", voucher["guid"], moves)]
	else:
		planned = []
		if outs:
			planned.append(("Material Issue", voucher["guid"], [_entry_row(x, x["qty"], source=x["warehouse"]) for x in outs]))
		if ins:
			planned.append(("Material Receipt", voucher["guid"] + IN_SUFFIX, [_entry_row(x, x["qty"], target=x["warehouse"]) for x in ins]))

	remarks = V._clean(voucher.get("narration")) or f"Tally Stock Journal {voucher.get('number')}."
	return [
		V._insert(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": purpose,
				"purpose": purpose,
				"company": company,
				"posting_date": getdate(str(voucher.get("date"))),
				"posting_time": V._posting_time(voucher["type"]),
				"set_posting_time": 1,
				**V._tally_fields(voucher, "Stock Entry"),
				"tally_guid": guid,
				"remarks": remarks,
				"items": items,
			}
		)
		for purpose, guid, items in planned
	]
