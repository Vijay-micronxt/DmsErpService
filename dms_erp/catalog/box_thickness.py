"""Box thickness is worked out, not typed (PRD section 4).

The client knows the tile's thickness and how many tiles are in a box, but not how thick the packed
box is. What the carton adds depends on the packing (cotton, thermocol, a 5-ply carton...), so that
allowance lives on a Packing Type master that staff can extend, and each item is tagged with one. A
bay's capacity then reads the result from `Item.custom_box_thickness_mm` exactly as before, so nothing
downstream (warehouse/utils.item_packing, the staff app) had to change.

    box thickness = tile thickness x pieces per box + packing allowance + item adjustment

The adjustment is a per-item correction (negative down to MIN_ADJUSTMENT_MM) for the odd item whose
carton is tighter or looser than its packing type says.
"""

import re

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.catalog.tile_size import apply_tile_size

MIN_ADJUSTMENT_MM = -150

# Item.custom_thickness is free text ("9mm", "8.5mm", "9 mm", or just "9" from a sheet). Anything else,
# such as "12x12 inch", is not a thickness we can trust, so it yields None and the box stays approximate.
_THICKNESS = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(mm|cm)?\s*", re.IGNORECASE)


def parse_tile_thickness_mm(value) -> float | None:
	if value in (None, ""):
		return None
	if isinstance(value, (int, float)):
		return float(value) or None
	match = _THICKNESS.fullmatch(str(value))
	if not match:
		return None
	mm = float(match.group(1)) * (10 if (match.group(2) or "").lower() == "cm" else 1)
	return mm or None


def compute_box_thickness_mm(
	tile_thickness_mm: float | None, pieces_per_box: float | None, allowance_mm: float | None, adjustment_mm: float = 0
) -> float | None:
	"""None, never a guess, when the tile thickness, the pieces per box or the packing is unknown."""
	if not tile_thickness_mm or not pieces_per_box or allowance_mm is None:
		return None
	return round(tile_thickness_mm * pieces_per_box + allowance_mm + adjustment_mm, 1)


def default_packing_type() -> str | None:
	return frappe.db.get_value("Packing Type", {"is_default": 1}, "name")


def apply_box_thickness(item) -> None:
	"""Fill the packing type (default when blank) and set the box thickness from it. Where it cannot be
	worked out, the stored box thickness is left as it was, so figures typed before this existed stay."""
	adjustment = flt(item.get("custom_box_thickness_adjustment_mm"))
	if adjustment < MIN_ADJUSTMENT_MM:
		frappe.throw(
			_("Box thickness adjustment cannot be below {0} mm.").format(MIN_ADJUSTMENT_MM), frappe.ValidationError
		)

	if not item.get("custom_packing_type"):
		item.custom_packing_type = default_packing_type()
	allowance = (
		frappe.db.get_value("Packing Type", item.custom_packing_type, "allowance_mm") if item.custom_packing_type else None
	)

	thickness = compute_box_thickness_mm(
		parse_tile_thickness_mm(item.get("custom_thickness")), flt(item.get("custom_pieces_per_box")), allowance, adjustment
	)
	if thickness is None:
		return
	if thickness <= 0:
		frappe.throw(
			_("Box thickness works out to {0} mm. Check the adjustment ({1} mm).").format(thickness, adjustment),
			frappe.ValidationError,
		)
	item.custom_box_thickness_mm = thickness


def on_item_validate(doc, method=None):
	apply_tile_size(doc)
	apply_box_thickness(doc)


def recompute_items_for_packing_type(packing_type: str) -> int:
	"""Run in the background when a packing type's allowance changes."""
	names = frappe.get_all("Item", filters={"custom_packing_type": packing_type}, pluck="name")
	changed = 0
	for name in names:
		item = frappe.get_doc("Item", name)
		before = item.custom_box_thickness_mm
		apply_box_thickness(item)
		if item.custom_box_thickness_mm != before:
			frappe.db.set_value("Item", name, "custom_box_thickness_mm", item.custom_box_thickness_mm, update_modified=False)
			changed += 1
	return changed
