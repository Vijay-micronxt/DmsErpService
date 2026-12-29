"""Bay Configuration: which tile sizes a kind of bay takes, so allocation is by what the bay can hold.

Why a master and not constants: the client's bays come in a few fixed heights (7 ft 8 in, 6 ft 4 in,
10 ft 3 in) and each takes its own tile sizes, but new sizes will be added later and a buffer bay has its own
list. Each is a row the client can change, and everything that decides "does this item go in this bay" reads it
from here. A bay with no configuration has no size rule, as before (damage, display and so on).

A "series rule" row is not about one kind of bay: it says which bay series (the letters of the bay code) a
lot may go to at all, by tile size or by lot size. The client's two: tiles under 3 ft, and lots of 50 boxes
or fewer, go to C and D only.

A "wall" row is the strip between two bays in the A and B series, where a small lot is stacked starting at the
wall. Its capacity is not worked out from a size, it is the box limit on the row: the client counts what the
strip takes (8 boxes), so that figure is theirs to edit. It is deliberately a row here, not constants, for the
same reason as the rest of this master.

A main bay finds its configuration from the bay's own pick, else from its height (within 25 mm, a bay is
measured, not exact). A buffer bay takes its own pick, else the first buffer configuration."""

import re

import frappe
from frappe.utils import flt

HEIGHT_TOLERANCE_MM = 25
MM_PER_INCH = 25.4

# (name, applies_to, bay height mm, highest tile mm, apply by height, extra support, sizes (width, height) mm).
# The 10 ft 3 in row also refuses flat tiles (see REFUSE_FLAT_DEFAULT): the client said a small tile must not
# be accepted in a tall bay, so a short tile there is refused unless its size is listed.
# From the client's stand-bay table. Seeded once on a site that has no configuration; after that they are
# the client's rows to edit. The buffer sizes are the interlocking tiles the client listed for short tiles and
# are the part still to be confirmed with them.
DEFAULT_CONFIGS = [
	("7 ft 8 in stand", "stand", 92 * MM_PER_INCH, 2500, 1, 0, [(600, 1200), (1200, 2400), (1200, 1200)]),
	# 600x600 and 300x600 are not listed: a tile under 610 mm is a floor-bay tile (see tile_home).
	("6 ft 4 in stand", "stand", 76 * MM_PER_INCH, 1900, 1, 0, [(1200, 1800)]),
	(
		"10 ft 3 in stand",
		"stand",
		123 * MM_PER_INCH,
		3300,
		1,
		0,
		[(1200, 2400), (1000, 3000), (1200, 3000), (1200, 3200), (800, 3200), (800, 3000)],
	),
	("6 ft stand, extra support", "stand", 72 * MM_PER_INCH, None, 0, 1, [(398, 800), (800, 800), (800, 1600)]),
	("Buffer bay", "buffer", None, None, 0, 0, [(300, 300), (300, 600), (400, 400)]),
]


# The wall strip. Sizes are left empty, which means any size: the client has not yet said which tiles go there,
# and refusing everything until they do would be worse than a limit they can tighten from the screen.
DEFAULT_WALL_CONFIG = ("Wall bay", 8, "A, B")

# A floor bay has no stand: short tiles lie flat or interlocked, and tall ones (6 ft and over) never go there. The
# highest tile is 4 ft; the pile height and boxes a stack are left empty so DMS Warehouse Settings' figures apply
# until the client gives a bay its own. Picked by hand on the bay (a height can never pick it).
# A floor bay has two configurations, one per stacking method; a lot uses the one that fits its tile size
# (interlocked under the Interlocked row's size, flat above). Their figures start empty and the patch fills
# them from DMS Warehouse Settings, which stay as the fallback for anything a row leaves empty.
FLOOR_INTERLOCKED, FLOOR_FLAT = "Floor bay: interlocked", "Floor bay: flat"
DEFAULT_FLOOR_CONFIGS = [(FLOOR_INTERLOCKED, "Interlocked", 1225, "C, D"), (FLOOR_FLAT, "Flat", 1225, "C, D")]

# Stand rows this tall refuse flat tiles unless told otherwise. Not every stand row: with every bay a stand bay,
# refusing short tiles in the 7 ft 8 in and 6 ft 4 in rows would leave 200x1200 and the like with no bay at all.
REFUSE_FLAT_MIN_HEIGHT_MM = 3000


# (name, tiles under mm, lots up to boxes, series).
# None seeded any more: which bays take a tile is decided by floor against stand (see tile_home), not by naming
# series letters. The rows stay for a client who wants an extra series rule of their own.
DEFAULT_SERIES_RULES: list[tuple] = []
# What older sites were seeded with, so the patch that retires them only removes rows nobody has edited.
RETIRED_SERIES_RULES = [
	("Small tiles (under 3 ft)", 914, None, "C, D"),
	("Small lots (50 boxes or fewer)", None, 50, "C, D"),
]


def create_default_series_rules():
	"""Seeded once, by the patch or on an empty site, not on every migrate: a client who deletes a rule
	means it."""
	if frappe.db.count("Bay Configuration", {"applies_to": "series rule"}):
		return
	for name, tiles_under, lot_up_to, series in DEFAULT_SERIES_RULES:
		frappe.get_doc(
			{
				"doctype": "Bay Configuration",
				"config_name": name,
				"applies_to": "series rule",
				"tiles_under_mm": tiles_under,
				"lot_up_to_boxes": lot_up_to,
				"series": series,
			}
		).insert(ignore_permissions=True)


def create_default_wall_config():
	"""Seeded once, by the patch or on an empty site: a client who deletes the row means it."""
	if frappe.db.count("Bay Configuration", {"applies_to": "wall"}):
		return
	name, max_boxes, series = DEFAULT_WALL_CONFIG
	frappe.get_doc(
		{
			"doctype": "Bay Configuration",
			"config_name": name,
			"applies_to": "wall",
			"wall_max_boxes": max_boxes,
			"series": series,
			"match_by_height": 0,
		}
	).insert(ignore_permissions=True)


def series_required(configs: list[dict], dims: tuple[float, float] | None, qty: float) -> tuple[set[str], bool]:
	"""(the only bay series this lot may go to, whether it is there as a small tile). An empty set means no
	rule applies. A small tile is kept flat, so the caller does not hold a stand bay's size list against it."""
	series: set[str] = set()
	small_tile = False
	for c in configs:
		if c["applies_to"] != "series rule":
			continue
		by_tile = bool(dims) and flt(c.get("tiles_under_mm")) > 0 and max(dims) < flt(c["tiles_under_mm"])
		by_lot = flt(c.get("lot_up_to_boxes")) > 0 and qty <= flt(c["lot_up_to_boxes"])
		if by_tile or by_lot:
			series.update(s for s in re.split(r"[\s,]+", (c.get("series") or "").upper()) if s)
			small_tile = small_tile or by_tile
	return series, small_tile


def create_default_floor_config():
	"""Idempotent: also what the migration patch calls on a site that already has its other configurations.
	Each method's row is created only if missing, so a client's edits (or a deleted row) are left alone."""
	for name, method, highest, series in DEFAULT_FLOOR_CONFIGS:
		if frappe.db.exists("Bay Configuration", name):
			continue
		frappe.get_doc(
			{
				"doctype": "Bay Configuration",
				"config_name": name,
				"applies_to": "floor",
				"floor_method": method,
				"highest_tile_mm": highest,
				"series": series,
				"match_by_height": 0,
			}
		).insert(ignore_permissions=True)


def create_default_bay_configs():
	if frappe.db.count("Bay Configuration"):
		return
	create_default_series_rules()
	create_default_wall_config()
	create_default_floor_config()
	for name, applies_to, height, highest, by_height, extra, sizes in DEFAULT_CONFIGS:
		frappe.get_doc(
			{
				"doctype": "Bay Configuration",
				"config_name": name,
				"applies_to": applies_to,
				"bay_height_mm": height,
				"highest_tile_mm": highest,
				"match_by_height": by_height,
				"extra_support": extra,
				"refuse_flat_tiles": 1 if applies_to == "stand" and not extra and (height or 0) >= REFUSE_FLAT_MIN_HEIGHT_MM else 0,
				"sizes": [{"width_mm": w, "height_mm": h} for w, h in sizes],
			}
		).insert(ignore_permissions=True)


def load_configs() -> list[dict]:
	"""Every configuration with its sizes, read once per request by the callers that loop over bays."""
	rows = frappe.get_all(
		"Bay Configuration",
		fields=["name", "applies_to", "bay_height_mm", "highest_tile_mm", "match_by_height", "extra_support", "refuse_flat_tiles", "series", "tiles_under_mm", "lot_up_to_boxes", "wall_max_boxes", "floor_method", "floor_max_pile_mm", "floor_stack_boxes", "interlock_below_mm", "floor_size_limits", "notes"],
		order_by="creation asc",
	)
	sizes: dict[str, list] = {}
	for s in frappe.get_all("Bay Configuration Size", fields=["parent", "width_mm", "height_mm"], order_by="idx asc"):
		sizes.setdefault(s.parent, []).append((flt(s.width_mm), flt(s.height_mm)))
	return [{**r, "sizes": sizes.get(r.name, [])} for r in rows]


def _series_of(code: str | None) -> str:
	match = re.match(r"([A-Z]+)-?\d", (code or "").replace(" ", "").upper())
	return match.group(1) if match else ""


def _letters(text: str | None) -> set[str]:
	return {p.strip().upper() for p in re.split(r"[,\s]+", text or "") if p.strip()}


def floor_series(configs: list[dict]) -> set[str]:
	"""The bay series that are floor bays unless a bay says otherwise (the floor rows' Only These Bay Series)."""
	out: set[str] = set()
	for c in configs:
		if c["applies_to"] == "floor":
			out |= _letters(c.get("series"))
	return out


def bay_placement(bay, configs: list[dict] | None = None) -> str | None:
	"""How a bay is kept: "floor" (no stand: no height, no margins, sized by its configuration) or
	"stand" (boxes standing in slots, sized from its height and margins). A buffer bay is always floor; a main bay
	picks (below); a wall bay has none.

	In order: a configuration picked on the bay (a floor row makes it a floor bay), the Placement the bay
	itself says, then its series (C and D are floor bays by default, set on the floor row)."""
	if bay.get("custom_bay_type") == "buffer":
		# A buffer bay has no stand (client): its boxes are piled on the floor like a C or D bay, whatever its code.
		return "floor"
	if bay.get("custom_bay_type") != "main":
		return None
	configs = load_configs() if configs is None else configs
	picked = bay.get("custom_bay_config")
	if picked:
		row = next((c for c in configs if c["name"] == picked), None)
		if row and row["applies_to"] == "floor":
			return "floor"
		if row and row["applies_to"] == "stand":
			return "stand"
	chosen = bay.get("custom_bay_placement")
	if chosen in ("stand", "floor"):
		return chosen
	return "floor" if _series_of(bay.get("custom_bay_code")) in floor_series(configs) else "stand"


def _floor_view(row: dict, configs: list[dict]) -> dict:
	"""A floor bay answers to both its floor rows (interlocked and flat), whichever one was picked or matched:
	the lot's tile size decides which applies (placement.stack_limit). The Flat row is the one returned,
	because its highest tile is the bay's limit; the rows ride along under floor_rows."""
	mine = _letters(row.get("series"))
	rows = [c for c in configs if c["applies_to"] == "floor" and (not mine or not _letters(c.get("series")) or mine & _letters(c["series"]))]
	if not any(c["name"] == row["name"] for c in rows):
		rows.append(row)
	primary = next((c for c in rows if c.get("floor_method") != "Interlocked"), row)
	return {**primary, "floor_rows": rows}


def config_for_bay(bay, configs: list[dict] | None = None) -> dict | None:
	configs = load_configs() if configs is None else configs
	found = _config_for_bay(bay, configs)
	if found and found["applies_to"] == "floor":
		return _floor_view(found, configs)
	if found and found["applies_to"] == "buffer":
		# The buffer row says which sizes it takes; how they are piled comes from the floor rows, as for any floor bay.
		return {**found, "floor_rows": [c for c in configs if c["applies_to"] == "floor"]}
	return found


def _config_for_bay(bay, configs: list[dict]) -> dict | None:
	picked = bay.get("custom_bay_config")
	if picked:
		return next((c for c in configs if c["name"] == picked and c["applies_to"] != "series rule"), None)
	bay_type = bay.get("custom_bay_type")
	if bay_type == "wall":
		return next((c for c in configs if c["applies_to"] == "wall"), None)
	if bay_type == "buffer":
		return next((c for c in configs if c["applies_to"] == "buffer"), None)
	if bay_placement(bay, configs) == "floor":
		floors = [c for c in configs if c["applies_to"] == "floor"]
		mine = _series_of(bay.get("custom_bay_code"))
		return next((c for c in floors if mine in _letters(c.get("series"))), floors[0] if floors else None)
	height = bay.get("custom_height_mm")
	if bay_type != "main" or not height:
		return None
	for c in configs:
		if (
			c["applies_to"] == "stand"
			and c["match_by_height"]
			and c["bay_height_mm"]
			and abs(flt(c["bay_height_mm"]) - flt(height)) <= HEIGHT_TOLERANCE_MM
		):
			return c
	return None


def tile_dims(item_code: str | None) -> tuple[float, float] | None:
	"""(width, height) of the item's tile in mm, or None when the Item has no sizes."""
	if not item_code:
		return None
	row = frappe.db.get_value("Item", item_code, ["custom_width_mm", "custom_height_mm"], as_dict=True)
	if not row or not (row.custom_width_mm and row.custom_height_mm):
		return None
	return flt(row.custom_width_mm), flt(row.custom_height_mm)


def tile_home(configs: list[dict], dims: tuple[float, float] | None, interlock_below_mm: float | None = None) -> str | None:
	"""Which kind of main bay takes a tile: "floor" or "stand", or None when it can't be said. Decided by the
	configuration, not by bay series letters:

	- a tile whose long side is under the Interlocked floor row's size (610 mm: 600 and under) is a floor-bay tile;
	- a size that some stand row lists is a stand-bay tile: the bay height decides, through the sizes it lists;
	- any other size (not listed by a stand row, not that small) has only floor bays that take it (the Flat row's
	  highest tile still limits it), so it is left to the bay's own configuration."""
	if not dims:
		return None
	below = flt(interlock_below_mm)
	if not below:
		for c in configs:
			if c["applies_to"] == "floor" and c.get("floor_method") == "Interlocked" and c.get("interlock_below_mm"):
				below = flt(c["interlock_below_mm"])
				break
	if below and max(dims) < below:
		return "floor"
	mine = tuple(sorted((round(dims[0]), round(dims[1]))))
	for c in configs:
		if c["applies_to"] == "stand" and any(tuple(sorted((round(w), round(h)))) == mine for w, h in c["sizes"]):
			return "stand"
	return None


def config_allows(config: dict | None, dims: tuple[float, float] | None) -> tuple[bool, str | None]:
	"""Whether a tile of these sizes may go in a bay with this configuration, and if not, why."""
	if not config:
		return True, None
	if dims is None:
		if config["sizes"] or config["highest_tile_mm"]:
			return False, "The item has no tile size, so it cannot be checked against this bay's allowed sizes."
		return True, None
	longest = max(dims)
	highest = flt(config["highest_tile_mm"])
	if highest and longest > highest:
		return False, f"A {round(dims[0])} x {round(dims[1])} tile is taller than the highest tile this bay takes ({round(highest)} mm)."
	if config["sizes"]:
		mine = tuple(sorted((round(dims[0]), round(dims[1]))))
		if not any(tuple(sorted((round(w), round(h)))) == mine for w, h in config["sizes"]):
			return False, f"{round(dims[0])} x {round(dims[1])} is not one of the tile sizes this bay ({config['name']}) takes."
	return True, None
