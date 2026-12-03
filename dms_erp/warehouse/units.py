"""Length units for a bay's size.

A bay's size is always STORED in millimetres: the capacity maths, the validation, the reports and every
bay saved before units existed all work in mm, and one stored unit means a bay can never be half in one
unit and half in another. What a person typed it in (feet, metres, inches...) is stored beside it per
field as a display choice only, so the bay opens in the units its owner used. Change the stored mm (from
the Desk, say) and the bay simply shows the new size in those same units; nothing can drift.

These factors are the single definition. The staff app has its own copy (src/lib/units.ts), checked
against the same numbers in the tests."""

import frappe
from frappe import _

# unit -> millimetres in one of it. 304.8 is the exact foot (12 x 25.4).
MM_PER_UNIT = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "inch": 25.4, "ft": 304.8}
SYMBOL = {"mm": "mm", "cm": "cm", "m": "m", "inch": "in", "ft": "ft"}

# The size fields that carry a unit, in the order the form shows them, and the Warehouse field that holds
# each one's unit. Feet for the three big dimensions (Pacific writes a bay as "36x8 ft"); millimetres for
# the two small ones (a 100 mm gap and a 15 mm clearance are not natural in feet).
UNIT_FIELDS = {
	"length": "custom_length_unit",
	"width": "custom_width_unit",
	"height": "custom_height_unit",
	"slotGap": "custom_slot_gap_unit",
	"topClearance": "custom_top_clearance_unit",
}
DEFAULT_UNITS = {"length": "ft", "width": "ft", "height": "ft", "slotGap": "mm", "topClearance": "mm"}
UNIT_NAMES = tuple(MM_PER_UNIT)


def to_mm(value: float, unit: str) -> float:
	return float(value) * MM_PER_UNIT[unit]


def from_mm(mm: float, unit: str) -> float:
	return float(mm) / MM_PER_UNIT[unit]


def clean_units(given: dict | None, current: dict | None = None) -> dict:
	"""The five units for a bay: `current` (or the defaults) overlaid with `given`. Anything that is not a
	known size field or a known unit is refused rather than quietly stored."""
	units = {**DEFAULT_UNITS, **{k: v for k, v in (current or {}).items() if v}}
	for key, unit in (given or {}).items():
		if key not in UNIT_FIELDS:
			frappe.throw(_("{0} is not a bay size that has a unit.").format(key), frappe.ValidationError)
		if unit not in MM_PER_UNIT:
			frappe.throw(
				_("{0} is not a unit for {1}; use one of {2}.").format(unit, key, ", ".join(UNIT_NAMES)),
				frappe.ValidationError,
			)
		units[key] = unit
	return units


def units_of(bay) -> dict:
	"""A saved bay's units, the defaults for any it has none stored for (every bay made before units existed)."""
	return {key: bay.get(fieldname) or DEFAULT_UNITS[key] for key, fieldname in UNIT_FIELDS.items()}


def unit_field_values(units: dict) -> dict:
	"""{Warehouse fieldname: unit} for saving."""
	return {UNIT_FIELDS[key]: unit for key, unit in units.items()}


def _number(value: float) -> str:
	# Up to three decimals, no trailing zeros: 36, 10.973, 2438.4. Enough to show what was typed without
	# floating-point noise (10972.8 / 304.8 is 36.00000000000001).
	return f"{round(value, 3):g}"


def size_text(mm: float, unit: str) -> str:
	return f"{_number(from_mm(mm, unit))} {SYMBOL[unit]}"


def size_label(length_mm: float, width_mm: float, units: dict) -> str:
	"""The length and width as the bay's owner entered them: "36x8 ft" when both are in the same unit,
	"10.973 m x 8 ft" when they are not. The staff app's lists and maps show this."""
	length_unit, width_unit = units["length"], units["width"]
	if length_unit == width_unit:
		return f"{_number(from_mm(length_mm, length_unit))}x{_number(from_mm(width_mm, width_unit))} {SYMBOL[length_unit]}"
	return f"{size_text(length_mm, length_unit)} x {size_text(width_mm, width_unit)}"
