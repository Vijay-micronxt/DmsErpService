"""Bay Configuration endpoints: the tile sizes each kind of bay takes (see bay_config.py)."""

import re

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.warehouse.bay_api import BAY_WRITE_ROLES
from dms_erp.warehouse.bay_config import (
	_config_for_bay,
	_floor_view,
	bay_placement,
	config_for_bay,
	load_configs,
)
from dms_erp.warehouse.placement import DEFAULTS


def _assert_can_manage():
	"""Warehouse and Management may add, change and delete configurations (client decision, Dec 2026, reversing the
	earlier System-Manager-only rule): the tile sizes a bay height takes are warehouse knowledge that changes
	as bays are measured and new sizes arrive. The Bay Master itself (a bay's own size) stays System Manager only."""
	if not set(frappe.get_roles(frappe.session.user)) & BAY_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can change bay configurations."), frappe.PermissionError)


def _assert_can_view():
	"""Bay configurations are a warehouse matter: Purchase and Sales have no reason to read the tile rules."""
	if not set(frappe.get_roles(frappe.session.user)) & BAY_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can view bay configurations."), frappe.PermissionError)


def _serialize(config: dict, bay_counts: dict[str, int], resolved: dict[str, int] | None = None) -> dict:
	resolved = _resolved_counts() if resolved is None else resolved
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
		# Every bay that actually follows this configuration, chosen or not. A bay with none picked uses the
		# one for its height (or its type), so counting only the explicit picks showed 0 on every row
		# of a warehouse whose bays were all left to match by themselves.
		"baysUsing": resolved.get(config["name"], 0),
	}


def _counts() -> dict[str, int]:
	rows = frappe.db.sql(
		"select custom_bay_config, count(*) from `tabWarehouse` where ifnull(custom_bay_config,'')!='' group by 1"
	)
	return {name: n for name, n in rows}


def _resolved_counts() -> dict[str, int]:
	"""{configuration: how many bays follow it}, through the same resolver placement uses."""
	configs = load_configs()
	bays = frappe.get_all(
		"Warehouse",
		filters={"custom_bay_code": ["is", "set"]},
		fields=["custom_bay_code", "custom_bay_type", "custom_bay_config", "custom_bay_placement", "custom_height_mm"],
	)
	counts: dict[str, int] = {}
	for bay in bays:
		found = _config_for_bay(bay, configs)
		if found:
			counts[found["name"]] = counts.get(found["name"], 0) + 1
	return counts


def _sizes(value) -> list[dict]:
	value = frappe.parse_json(value) if isinstance(value, str) else value
	return [{"width_mm": flt(s.get("widthMm")), "height_mm": flt(s.get("heightMm"))} for s in (value or [])]


@frappe.whitelist(methods=["GET"])
def list_bay_configs():
	_assert_can_view()
	counts, resolved = _counts(), _resolved_counts()
	return [_serialize(c, counts, resolved) for c in load_configs()]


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
	_assert_can_view()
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


@frappe.whitelist(methods=["GET"])
def size_preview(config: str, width_mm: float, height_mm: float):
	"""The real bay calculation for one tile size on one configuration, for the picture beside it: slots along the
	length, the lower row, the upper rows, the levels and the capacity, worked out by the same function the
	allocation uses. The bay is one that already uses this configuration (its own length, width, gap and margins),
	else a 40 x 6 ft bay with the usual margins. The box is as thick as the median box of the items that have this
	size (a box's thickness is the item's, not the size's); with none it is the reference thickness and
	`thicknessKnown` says so. The tile is stood on its long side, as the capacity does."""
	import statistics

	from dms_erp.warehouse.utils import (
		DEFAULT_BACK_MARGIN_BOXES,
		DEFAULT_FRONT_MARGIN_BOXES,
		DEFAULT_SLOT_GAP_MM,
		DEFAULT_TOP_CLEARANCE_MM,
		REFERENCE_BOX_THICKNESS_MM,
		compute_bay_capacity,
	)

	_assert_can_view()
	row = next((c for c in load_configs() if c["name"] == config), None)
	if not row:
		frappe.throw(_("No bay configuration {0}.").format(config), frappe.DoesNotExistError)
	tile_w, tile_h = sorted((flt(width_mm), flt(height_mm)))
	bay = next(
		(
			b
			for b in frappe.get_all(
				"Warehouse",
				filters={"custom_bay_type": ["in", ["main", "buffer"]], "is_group": 0, "custom_length_mm": [">", 0], "custom_width_mm": [">", 0]},
				fields=["*"],
			)
			if (config_for_bay(b) or {}).get("name") == config
		),
		None,
	)
	length = flt(bay.custom_length_mm) if bay else 12192.0
	width = flt(bay.custom_width_mm) if bay else 1828.8
	height = flt(row.get("bay_height_mm")) or (flt(bay.custom_height_mm) if bay else 0) or 2336.8
	gap = DEFAULT_SLOT_GAP_MM if not bay or bay.custom_slot_gap_mm is None else flt(bay.custom_slot_gap_mm)
	back = DEFAULT_BACK_MARGIN_BOXES if not bay or bay.custom_back_margin_boxes is None else int(bay.custom_back_margin_boxes)
	front = DEFAULT_FRONT_MARGIN_BOXES if not bay or bay.custom_front_margin_boxes is None else int(bay.custom_front_margin_boxes)
	clearance = DEFAULT_TOP_CLEARANCE_MM if not bay or bay.custom_top_clearance_mm is None else flt(bay.custom_top_clearance_mm)
	thicknesses = frappe.db.sql_list(
		"""select custom_box_thickness_mm from `tabItem` where custom_box_thickness_mm > 0 and
		((custom_width_mm = %(a)s and custom_height_mm = %(b)s) or (custom_width_mm = %(b)s and custom_height_mm = %(a)s))""",
		{"a": tile_w, "b": tile_h},
	)
	thickness = statistics.median(thicknesses) if thicknesses else REFERENCE_BOX_THICKNESS_MM
	figures = compute_bay_capacity(
		length, width, gap, back, front, tile_w, thickness, height, clearance, tile_h, flt(row.get("highest_tile_mm")) or None
	)
	return {
		**figures,
		"config": config,
		"tileWidthMm": tile_w,
		"tileHeightMm": tile_h,
		"boxThicknessMm": thickness,
		"thicknessKnown": bool(thicknesses),
		"bayLengthMm": length,
		"bayWidthMm": width,
		"bayHeightMm": height,
		"slotGapMm": gap,
		"backMarginBoxes": back,
		"frontMarginBoxes": front,
		"topClearanceMm": clearance,
	}


@frappe.whitelist(methods=["GET"])
def floor_preview(config: str, width_mm: float, height_mm: float):
	"""The real floor calculation for one tile size on a floor row (Interlocked or Flat) or on the buffer row, for the
	picture beside it: which method the floor rows give this tile, boxes in a stack, boxes in a tier, how much floor
	one stack takes, how many stacks fit and the capacity: the same functions allocation uses (placement.stack_limit,
	utils.floor_capacity). The floor is a floor bay that exists (its length and width), else 40 x 6 ft."""
	import statistics

	from dms_erp.warehouse import placement
	from dms_erp.warehouse.utils import (
		REFERENCE_BOX_THICKNESS_MM,
		floor_capacity,
		interlock_footprint,
	)

	_assert_can_view()
	configs = load_configs()
	row = next((c for c in configs if c["name"] == config), None)
	if not row or row["applies_to"] not in ("floor", "buffer"):
		frappe.throw(_("{0} is not a floor or buffer configuration.").format(config), frappe.DoesNotExistError)
	cfg = _floor_view(row, configs) if row["applies_to"] == "floor" else {**row, "floor_rows": [c for c in configs if c["applies_to"] == "floor"]}
	dims = (flt(width_mm), flt(height_mm))
	bay = next(
		(
			b
			for b in frappe.get_all(
				"Warehouse",
				filters={"custom_bay_type": ["in", ["main", "buffer"]], "is_group": 0, "custom_length_mm": [">", 0], "custom_width_mm": [">", 0]},
				fields=["*"],
			)
			if bay_placement(b, configs) == "floor"
		),
		None,
	)
	length = flt(bay.custom_length_mm) if bay else 12192.0
	width = flt(bay.custom_width_mm) if bay else 1828.8
	thicknesses = frappe.db.sql_list(
		"""select custom_box_thickness_mm from `tabItem` where custom_box_thickness_mm > 0 and
		((custom_width_mm = %(a)s and custom_height_mm = %(b)s) or (custom_width_mm = %(b)s and custom_height_mm = %(a)s))""",
		{"a": dims[0], "b": dims[1]},
	)
	thickness = statistics.median(thicknesses) if thicknesses else REFERENCE_BOX_THICKNESS_MM
	settings = placement.placement_settings()
	limit = placement.stack_limit(dims, cfg, settings, thickness)
	out = {
		"config": config,
		"tileWidthMm": dims[0],
		"tileHeightMm": dims[1],
		"boxThicknessMm": thickness,
		"thicknessKnown": bool(thicknesses),
		"bayLengthMm": length,
		"bayWidthMm": width,
		"highestTileMm": flt(cfg.get("highest_tile_mm")) or None,
	}
	if not limit or limit[0] == placement.STAND or limit[1] <= 0:
		return {**out, "fits": False, "method": None}
	method, per_stack, per_tier = limit
	cap = floor_capacity({"custom_length_mm": length, "custom_width_mm": width}, dims, cfg, settings, thickness)
	import math
	if method == placement.INTERLOCK:
		a = b = interlock_footprint(dims, per_tier, thickness)
	else:
		a, b = dims
	# The orientation floor_capacity chose: a along the length or across the width, whichever fits more stacks.

	along_a = math.floor(length / a) * math.floor(width / b)
	along_b = math.floor(length / b) * math.floor(width / a)
	alongs, across = (a, b) if along_a >= along_b else (b, a)
	return {
		**out,
		"fits": True,
		"method": method,
		"boxesPerStack": per_stack,
		"boxesPerTier": per_tier,
		"footprintAlongMm": alongs,
		"footprintAcrossMm": across,
		"stacksAlong": math.floor(length / alongs),
		"stacksAcross": math.floor(width / across),
		"stacksFit": cap["slots"],
		"capacityBoxes": cap["capacityBoxes"],
		"maxPileMm": flt(settings["interlock_max_height_mm"]) if method == placement.INTERLOCK else None,
	}
