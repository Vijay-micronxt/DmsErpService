"""Bay Configuration endpoints: the tile sizes each kind of bay takes (see bay_config.py)."""

import re

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.warehouse.bay_api import BAY_WRITE_ROLES
from dms_erp.warehouse.bay_config import load_configs
from dms_erp.warehouse.placement import DEFAULTS


def _assert_can_manage():
	if not set(frappe.get_roles(frappe.session.user)) & BAY_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can manage bay configurations."), frappe.PermissionError)


def _serialize(config: dict, bay_counts: dict[str, int]) -> dict:
	return {
		"id": config["name"],
		"name": config["name"],
		"appliesTo": config["applies_to"],
		"bayHeightMm": config["bay_height_mm"] or None,
		"highestTileMm": config["highest_tile_mm"] or None,
		"matchByHeight": bool(config["match_by_height"]),
		"extraSupport": bool(config["extra_support"]),
		"refuseFlatTiles": bool(config.get("refuse_flat_tiles")),
		"sizes": [{"widthMm": w, "heightMm": h} for w, h in config["sizes"]],
		"series": config.get("series") or "",
		"tilesUnderMm": config.get("tiles_under_mm") or None,
		"lotUpToBoxes": config.get("lot_up_to_boxes") or None,
		"wallMaxBoxes": config.get("wall_max_boxes") or None,
		"floorMaxPileMm": config.get("floor_max_pile_mm") or None,
		"floorStackBoxes": config.get("floor_stack_boxes") or None,
		"floorMethod": config.get("floor_method") or "",
		"interlockBelowMm": config.get("interlock_below_mm") or None,
		"floorSizeLimits": config.get("floor_size_limits") or "",
		"notes": config.get("notes"),
		"baysChosen": bay_counts.get(config["name"], 0),
	}


def _counts() -> dict[str, int]:
	rows = frappe.db.sql(
		"select custom_bay_config, count(*) from `tabWarehouse` where ifnull(custom_bay_config,'')!='' group by 1"
	)
	return {name: n for name, n in rows}


def _sizes(value) -> list[dict]:
	value = frappe.parse_json(value) if isinstance(value, str) else value
	return [{"width_mm": flt(s.get("widthMm")), "height_mm": flt(s.get("heightMm"))} for s in (value or [])]


@frappe.whitelist(methods=["GET"])
def list_bay_configs():
	counts = _counts()
	return [_serialize(c, counts) for c in load_configs()]


@frappe.whitelist(methods=["POST"])
def create_bay_config(
	name: str,
	applies_to: str = "stand",
	bay_height_mm: float | None = None,
	highest_tile_mm: float | None = None,
	match_by_height: int | bool = 1,
	extra_support: int | bool = 0,
	refuse_flat_tiles: int | bool = 0,
	sizes: list | str | None = None,
	notes: str | None = None,
	series: str | None = None,
	tiles_under_mm: float | None = None,
	lot_up_to_boxes: int | None = None,
	wall_max_boxes: int | None = None,
	floor_max_pile_mm: float | None = None,
	floor_stack_boxes: int | None = None,
	floor_method: str | None = None,
	interlock_below_mm: int | None = None,
	floor_size_limits: str | None = None,
):
	_assert_can_manage()
	frappe.get_doc(
		{
			"doctype": "Bay Configuration",
			"config_name": name,
			"applies_to": applies_to,
			"bay_height_mm": bay_height_mm or None,
			"highest_tile_mm": highest_tile_mm or None,
			"match_by_height": 1 if frappe.parse_json(match_by_height) else 0,
			"extra_support": 1 if frappe.parse_json(extra_support) else 0,
			"refuse_flat_tiles": 1 if frappe.parse_json(refuse_flat_tiles) else 0,
			"sizes": _sizes(sizes),
			"notes": notes,
			"series": series,
			"tiles_under_mm": tiles_under_mm or None,
			"lot_up_to_boxes": lot_up_to_boxes or None,
			"wall_max_boxes": wall_max_boxes or None,
			"floor_max_pile_mm": floor_max_pile_mm or None,
			"floor_stack_boxes": floor_stack_boxes or None,
			"floor_method": floor_method or None,
			"interlock_below_mm": interlock_below_mm or None,
			"floor_size_limits": floor_size_limits or None,
		}
	).insert(ignore_permissions=True)
	return next(_serialize(c, _counts()) for c in load_configs() if c["name"] == name)


@frappe.whitelist(methods=["POST", "PUT"])
def update_bay_config(config: str, patch: dict):
	_assert_can_manage()
	doc = frappe.get_doc("Bay Configuration", config)
	field_map = {
		"appliesTo": "applies_to",
		"bayHeightMm": "bay_height_mm",
		"highestTileMm": "highest_tile_mm",
		"matchByHeight": "match_by_height",
		"extraSupport": "extra_support",
		"refuseFlatTiles": "refuse_flat_tiles",
		"notes": "notes",
		"series": "series",
		"tilesUnderMm": "tiles_under_mm",
		"lotUpToBoxes": "lot_up_to_boxes",
		"wallMaxBoxes": "wall_max_boxes",
		"floorMaxPileMm": "floor_max_pile_mm",
		"floorStackBoxes": "floor_stack_boxes",
		"floorMethod": "floor_method",
		"interlockBelowMm": "interlock_below_mm",
		"floorSizeLimits": "floor_size_limits",
	}
	for key, fieldname in field_map.items():
		if key in patch:
			doc.set(fieldname, (patch[key] or None) if key.endswith(("Mm", "Boxes")) else patch[key])
	if "sizes" in patch:
		doc.set("sizes", _sizes(patch["sizes"]))
	doc.save(ignore_permissions=True)
	return next(_serialize(c, _counts()) for c in load_configs() if c["name"] == doc.name)


# The stacking figures stay in DMS Warehouse Settings, where placement.py reads them; Bay Configuration only
# gives the people who manage bays a place to see and change them, so there is never a second copy to drift.
STACKING_FIELDS = {
	"interlockBelowMm": "interlock_below_mm",
	"standFromMm": "stand_from_mm",
	"flatStackBoxes": "flat_stack_boxes",
	"interlockStackBoxes": "interlock_stack_boxes",
	"interlockMaxHeightMm": "interlock_max_height_mm",
	"flatExceptions": "flat_exceptions",
	"interlockPerTier": "interlock_per_tier",
}


@frappe.whitelist(methods=["GET"])
def get_stacking_rules():
	doc = frappe.get_cached_doc("DMS Warehouse Settings")
	return {key: doc.get(field) or DEFAULTS[field] for key, field in STACKING_FIELDS.items()}


def _exception_lines(text: str) -> str:
	"""Refuses a line that isn't "width x height = boxes". placement.py skips such a line so a receipt is
	never stopped by it, which means a typo would otherwise be saved and quietly do nothing."""
	lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
	for line in lines:
		if not re.fullmatch(r"\d+\s*[xX×]\s*\d+\s*=\s*[1-9]\d*", line):
			frappe.throw(_("Write each size as width x height = boxes, for example 600x600=50. Not understood: {0}").format(frappe.utils.escape_html(line)), frappe.ValidationError)
	return "\n".join(lines)


@frappe.whitelist(methods=["POST", "PUT"])
def update_stacking_rules(patch: dict | str):
	_assert_can_manage()
	patch = frappe.parse_json(patch)
	doc = frappe.get_doc("DMS Warehouse Settings")
	for key, field in STACKING_FIELDS.items():
		if key not in patch:
			continue
		if field in ("flat_exceptions", "interlock_per_tier"):
			doc.set(field, _exception_lines(patch[key]))
		elif flt(patch[key]) <= 0:
			frappe.throw(_("Every stacking figure must be more than zero."), frappe.ValidationError)
		else:
			doc.set(field, int(flt(patch[key])))
	doc.save(ignore_permissions=True)
	return get_stacking_rules()


@frappe.whitelist(methods=["DELETE", "POST"])
def delete_bay_config(config: str):
	_assert_can_manage()
	if _counts().get(config):
		frappe.throw(_("Some bays use {0}. Choose another configuration for them first.").format(config), frappe.ValidationError)
	frappe.delete_doc("Bay Configuration", config, ignore_permissions=True)
	return {"deleted": config}
