"""How a lot is kept once it reaches a bay: flat, interlocked or standing, and in how many stacks
(Pacific's bay rules, "where a tile goes, by its height").

The rules, with the tile height meaning its long side:

- under 2 ft: interlocked, at most 30 boxes a stack and no higher than 7 ft. The client's sheet says these
  lie flat, but their warehouse photos show the boxes standing on edge in tiers, two groups a tier at right
  angles that swap sides on the next, so that is what the worker is told. How many boxes make a tier is
  counted at the warehouse and entered per size; until it is, no tiers are stated and the height limit
  cannot be turned into a number of boxes;
- 2 ft to 4 ft: flat, at most 50 boxes a stack;
- 6 ft and over: only ever in a stand;
- a few narrow tiles are flat with their own limit.

Which bay series a lot may go to is not decided here but by the series rules in Bay Configuration.

The client's sheet also lists 600x1200 and 1200x1200 as sizes a stand bay holds, although by height they
are flat tiles. Both are kept: a tile stands in a stand bay that lists its size, and is stacked flat
anywhere else. Heights between 4 ft and 6 ft are not covered by the rules, so nothing is said about them
rather than a method being invented.

This only says how to stack a part that already has a bay. It does not change a bay's capacity figure,
which is still worked out for standing boxes: the client has not said how many flat stacks a bay holds."""

import math
import re

import frappe
from frappe.utils import flt

FLAT, INTERLOCK, STAND = "flat", "interlock", "stand"
# A tile sold as "4 ft" is 1200 mm in the item master and 1219 mm on the sheet, so flat goes up to 1225.
FOUR_FT_MM = 1225

DEFAULTS = {
	"interlock_below_mm": 610,
	"stand_from_mm": 1829,
	"flat_stack_boxes": 50,
	"interlock_stack_boxes": 30,
	"interlock_max_height_mm": 2134,
	"flat_exceptions": "200x1400=30\n200x1200=30\n150x900=30\n398x800=50",
	"interlock_per_tier": "",
}


def placement_settings() -> dict:
	"""DMS Warehouse Settings, with the client's own figures for anything left empty."""
	doc = frappe.get_cached_doc("DMS Warehouse Settings")
	out = {key: doc.get(key) or default for key, default in DEFAULTS.items()}
	for key in ("flat_exceptions", "interlock_per_tier"):
		out[key] = parse_exceptions(out[key])
	return out


def _size_key(width, height) -> tuple[int, int]:
	return tuple(sorted((round(flt(width)), round(flt(height)))))


def parse_exceptions(text: str) -> dict[tuple[int, int], int]:
	"""Lines like "200x1400=30". A line that isn't one is skipped, so a typo can't stop a receipt."""
	found = re.findall(r"(\d+)\s*[xX×]\s*(\d+)\s*=\s*(\d+)", text or "")
	return {_size_key(w, h): int(cap) for w, h, cap in found if int(cap) > 0}


def split_stacks(qty: float, per_stack: int) -> list[float]:
	"""As few stacks as the limit allows, as equal as whole boxes allow: 70 at 50 is 35 and 35."""
	if qty <= 0 or per_stack <= 0:
		return []
	count = math.ceil(qty / per_stack)
	base, extra = divmod(int(qty), count)
	stacks = [base + (1 if i < extra else 0) for i in range(count)]
	# A part box goes on the last stack, which is the shortest.
	stacks[-1] = round(stacks[-1] + qty - int(qty), 3)
	return [s for s in stacks if s > 0]


def _tiers(boxes: float, per_tier: int) -> str:
	full, rest = divmod(boxes, per_tier)
	parts = [f"{full:g} tier{'s' if full != 1 else ''} of {per_tier}"] if full else []
	if rest:
		parts.append(f"{rest:g} on top")
	return " + ".join(parts)


def _stands_here(config: dict | None, dims: tuple[float, float]) -> bool:
	if not config or config.get("applies_to") != "stand":
		return False
	return any(_size_key(w, h) == _size_key(*dims) for w, h in config["sizes"])


def floor_settings(settings: dict, config: dict) -> dict:
	"""The site figures with a floor bay's own rows laid over them. A floor bay has an Interlocked row and a
	Flat row (config["floor_rows"]); each overrides only what it sets, and a row with no method (an older one)
	speaks for both. What a row leaves empty keeps the DMS Warehouse Settings figure."""
	out = dict(settings)
	for row in config.get("floor_rows") or [config]:
		method = row.get("floor_method")
		boxes = row.get("floor_stack_boxes")
		limits = parse_exceptions(row.get("floor_size_limits"))
		if method in (None, "", "Interlocked"):
			if row.get("floor_max_pile_mm"):
				out["interlock_max_height_mm"] = row["floor_max_pile_mm"]
			if boxes:
				out["interlock_stack_boxes"] = boxes
			if method == "Interlocked":
				if row.get("interlock_below_mm"):
					out["interlock_below_mm"] = row["interlock_below_mm"]
				if limits:
					out["interlock_per_tier"] = limits
		if method in (None, "", "Flat"):
			if boxes:
				out["flat_stack_boxes"] = boxes
			if method == "Flat" and limits:
				out["flat_exceptions"] = limits
	return out


def stack_limit(
	dims: tuple[float, float] | None,
	config: dict | None = None,
	settings: dict | None = None,
	box_thickness_mm: float | None = None,
) -> tuple[str, int, int | None] | None:
	"""(method, most boxes in a stack, boxes in one tier) for a tile of these sizes in a bay with this
	configuration, or None when the tile has no size or the rules don't cover its height. Shared by plan()
	(how a lot is split) and a floor bay's capacity (how many stacks of that many it holds).

	An interlocked tier is a full layer: one group of boxes on edge side by side across the tile's long side, so
	it holds long side / box thickness boxes (the next tier is turned a right angle). With no box thickness known
	there is no derived figure; a count the warehouse entered for the size always wins."""
	if not dims:
		return None
	settings = settings or placement_settings()
	if config and (config.get("applies_to") == "floor" or config.get("floor_rows")):
		settings = floor_settings(settings, config)
	height = max(dims)
	per_tier = None
	cap = settings["flat_exceptions"].get(_size_key(*dims))
	if cap:
		return FLAT, int(cap), None
	if _stands_here(config, dims) or height >= settings["stand_from_mm"]:
		return STAND, 0, None
	if height < settings["interlock_below_mm"]:
		cap = int(settings["interlock_stack_boxes"])
		per_tier = settings["interlock_per_tier"].get(_size_key(*dims))
		if not per_tier and box_thickness_mm:
			per_tier = int(max(dims) // box_thickness_mm) or None
		if per_tier:
			# On edge, a tier stands as high as the tile's short side.
			tiers = int(flt(settings["interlock_max_height_mm"]) // min(dims))
			if tiers:
				cap = min(cap, tiers * per_tier)
		return INTERLOCK, cap, per_tier
	if height <= FOUR_FT_MM:
		return FLAT, int(settings["flat_stack_boxes"]), None
	return None


def plan(
	dims: tuple[float, float] | None,
	qty: float,
	config: dict | None = None,
	settings: dict | None = None,
	box_thickness_mm: float | None = None,
) -> dict | None:
	"""{method, stacks, text} for `qty` boxes of a `dims` tile in a bay with this configuration, or None
	when the tile has no size or the rules don't cover its height."""
	limit = stack_limit(dims, config, settings, box_thickness_mm)
	if not limit:
		return None
	method, cap, per_tier = limit

	if method == STAND:
		return {"method": STAND, "stacks": [], "text": "Stand"}
	stacks = split_stacks(qty, cap)
	label = "Interlocked, on edge" if method == INTERLOCK else "Flat"
	sizes = f"{len(stacks)} stacks of {', '.join(f'{s:g}' for s in stacks)}" if len(stacks) > 1 else f"1 stack of {stacks[0]:g}" if stacks else "no boxes"
	text = f"{label}: {sizes}"
	if per_tier and stacks:
		tallest = "" if len(set(stacks)) == 1 else "the tallest "
		text += f" ({tallest}{_tiers(max(stacks), per_tier)})"
	return {"method": method, "stacks": stacks, "text": text}


def lies_down(dims: tuple[float, float] | None, settings: dict | None = None) -> bool:
	"""A tile kept lying down (flat or interlocked, PRD 10.1, 10.3 and 10.4) rather than standing. A stand
	bay's list is of the sizes it holds standing, so it is no reason to refuse these: with every bay set up
	as a stand bay, a tile such as 200x1200 or 800x1000 would otherwise have no bay at all. A size the bay
	does list still stands there (plan). Heights between 4 ft and 6 ft have no rule, so they keep the list."""
	if not dims:
		return False
	settings = settings or placement_settings()
	return _size_key(*dims) in settings["flat_exceptions"] or max(dims) <= FOUR_FT_MM


def needs_stand(dims: tuple[float, float] | None, config: dict | None, settings: dict | None = None) -> bool:
	"""A tile 6 ft or taller is never laid flat, so a bay that is not a stand bay is no place for it."""
	if not dims:
		return False
	settings = settings or placement_settings()
	if max(dims) < settings["stand_from_mm"] or _size_key(*dims) in settings["flat_exceptions"]:
		return False
	return not config or config.get("applies_to") != "stand"
