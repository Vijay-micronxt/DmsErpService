"""Quantities the way the warehouse counts them: "3 Box 2 pcs", not 3.222222.

Stock is kept in boxes, and a loose part-box is real stock, so ERPNext holds it as a fraction of a
box. Reading that fraction back means knowing the item's pieces per box, which no screen can do
in the reader's head. Only items stocked in "Box" with a pieces-per-box above one are converted;
anything else (slabs, sheets, an item nobody has set up) keeps its plain number rather than being
given a piece count that was guessed.

The same rule exists in the staff app (lib/stock-format) and in public/js/dms_box_qty.js (Desk).
"""

import frappe
from frappe.utils import flt


def pieces_per_box_map(item_codes=None) -> dict:
	"""{item: pieces per box} for the items that can be split. All of them when none are named."""
	filters = {"stock_uom": "Box", "custom_pieces_per_box": [">", 1]}
	if item_codes is not None:
		codes = list({code for code in item_codes if code})
		if not codes:
			return {}
		filters["name"] = ["in", codes]
	rows = frappe.get_all("Item", filters=filters, fields=["name", "custom_pieces_per_box"], order_by=None)
	return {row.name: round(flt(row.custom_pieces_per_box)) for row in rows}


def split_qty(qty: float, pieces_per_box: int) -> tuple[int, int]:
	"""(full boxes, loose pieces) of a positive quantity, rounded to whole pieces first so that
	70.999999 on a nine-piece box is 71 boxes and not "70 boxes 9 pieces"."""
	return divmod(round(abs(flt(qty)) * pieces_per_box), pieces_per_box)


def item_units(item_codes) -> dict:
	"""{item: (stock unit, pieces per box)}, read once for a whole page of documents."""
	codes = list({code for code in item_codes if code})
	if not codes:
		return {}
	rows = frappe.get_all(
		"Item", filters={"name": ["in", codes]}, fields=["name", "stock_uom", "custom_pieces_per_box"], order_by=None
	)
	return {row.name: (row.stock_uom, round(flt(row.custom_pieces_per_box))) for row in rows}


def total_text(lines, units: dict | None = None) -> str:
	"""The total of several (item, quantity in stock unit) lines, e.g. "12 Box 7 pcs + 5 Slabs".

	Each item is split on its own before adding: the raw fractions of boxes that hold different
	numbers of pieces add up to a figure that means nothing, and loose pieces of one tile never
	make up a box with another's. Other units are totalled separately rather than counted as boxes.
	"""
	by_item: dict = {}
	for item, qty in lines:
		by_item[item] = by_item.get(item, 0) + flt(qty)
	if units is None:
		units = item_units(by_item)
	totals: dict = {}
	loose = 0
	for item, qty in by_item.items():
		uom, per_box = units.get(item) or ("Box", 0)
		uom = uom or "Box"
		if uom == "Box" and per_box > 1:
			full, extra = split_qty(qty, per_box)
			sign = -1 if flt(qty) < 0 else 1
			totals[uom] = totals.get(uom, 0) + sign * full
			loose += sign * extra
		else:
			totals[uom] = totals.get(uom, 0) + flt(qty)
	parts = []
	for uom in sorted(totals or {"Box": 0}, key=lambda name: name != "Box"):
		number = flt(totals.get(uom, 0), 2)
		if uom == "Box" and loose:
			parts.append(f"{number:g} Box {loose} pcs" if number else f"{loose} pcs")
		else:
			parts.append(f"{number:g} {uom}")
	return " + ".join(parts)


def qty_text(item: str, qty, uom: str | None = None) -> str:
	"""One item's quantity as text: "5 Box 8 pcs". For messages and notifications, which would
	otherwise print the stored fraction (5.888889) or cut it off with int(), losing the pieces."""
	stock_uom, per_box = (frappe.get_cached_value("Item", item, ["stock_uom", "custom_pieces_per_box"]) or ("Box", 0))[:2]
	return total_text([(item, qty)], {item: (uom or stock_uom, round(flt(per_box)))})


def add_to_bootinfo(bootinfo):
	"""Desk formats quantities while drawing them, so it needs the figures before the first screen."""
	bootinfo.dms_pieces_per_box = pieces_per_box_map()
