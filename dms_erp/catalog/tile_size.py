"""Tile Width and Height (mm) follow from the item's Size text.

The Size ("300x1200mm") is what staff enter and see; the two numbers are what bay allocation and stacking
read. Entered separately they drifted apart, and an item showing a size was refused a bay for having none.
"""

import re

from frappe.utils import flt

_SIZE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*[x*\u00d7]\s*(\d+(?:\.\d+)?)\s*(mm)?\s*", re.IGNORECASE)

# Without "mm", anything this small is more likely inches ("18x12") than a tile size in mm.
MIN_UNITLESS_MM = 40


def parse_size_mm(value) -> tuple[float, float] | None:
	"""(width, height), in the order written, or None when the text is not clearly a size in mm."""
	match = _SIZE.fullmatch(str(value or ""))
	if not match:
		return None
	width, height = float(match.group(1)), float(match.group(2))
	if not width or not height or (not match.group(3) and min(width, height) < MIN_UNITLESS_MM):
		return None
	return width, height


def apply_tile_size(item) -> None:
	"""Fill empty sizes from Size. When Size is edited and the numbers are left alone, they follow it;
	numbers typed by hand in the same save win."""
	size = parse_size_mm(item.get("custom_size"))
	if not size:
		return
	if not (flt(item.get("custom_width_mm")) and flt(item.get("custom_height_mm"))):
		item.custom_width_mm, item.custom_height_mm = size
		return
	before = item.get_doc_before_save()
	if not before or parse_size_mm(before.get("custom_size")) == size:
		return
	if all(flt(item.get(f)) == flt(before.get(f)) for f in ("custom_width_mm", "custom_height_mm")):
		item.custom_width_mm, item.custom_height_mm = size
