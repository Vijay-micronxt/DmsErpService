"""Bay = ERPNext Warehouse. Everything here reads/writes through Warehouse, Bin,
Stock Ledger Entry and Batch — there is no separate "lot" table; BayLot from the
frontend is a live aggregate over Stock Ledger Entry (grouped by item+warehouse+
batch), not a doctype of its own.
"""

import math
import re

import frappe
from frappe.utils import flt

from dms_erp.catalog.utils import SQFT_TO_SQM
from dms_erp.warehouse.bay_config import (
	bay_placement,
	config_allows,
	config_for_bay,
	load_configs,
	series_required,
	tile_dims,
	tile_home,
)
from dms_erp.warehouse.units import size_label, units_of

DAMAGE_BAY_TYPES = {"damage", "insurance_claim"}

MM_PER_FT = 304.8

# Suggested starting values for the bay form's dropdowns (agreed with the client on the
# physical-bay walkthrough). Only suggestions: every bay stores its own values, and any
# value a user saves on one bay is offered on the next (see bay_api.list_bay_size_options).
DEFAULT_SLOT_GAP_MM = 100
DEFAULT_BACK_MARGIN_BOXES = 4
DEFAULT_FRONT_MARGIN_BOXES = 5
DEFAULT_TOP_CLEARANCE_MM = 15

# A bay's capacity depends on which item goes in it (tile width -> slots, box thickness ->
# boxes per stack), but the occupancy %, free space and bay map need ONE number per bay with
# no item in hand. Until the item carries a box thickness, that number is worked out for the
# example item used in the client discussion: a 600 mm tile in a 1 inch box. So it is an
# estimate, and it is why the figure is labelled approximate wherever it is shown.
REFERENCE_TILE_WIDTH_MM = 600
REFERENCE_BOX_THICKNESS_MM = 25.4
# Stacks going up when the item's box height (or the bay's height) isn't known: the agreed two.
DEFAULT_STACKS = 2


# --- Buffer bays -----------------------------------------------------------------------------------
# A buffer bay is one whose code ends in A after its number (B6A, C10A) or that sits at a door. The type
# is derived from that on every save so it cannot be forgotten, and a main bay's "nearest buffer" is
# worked out from the buffer bays' own lists of the mains they serve, never typed in a second place.
DEFAULT_BUFFER_MAX_TILE_MM = 1219.2  # 4 ft
DEFAULT_SMALL_LOT_BOXES = 50
_BUFFER_CODE = re.compile(r"[A-Z]+\d+A")


# Which building a bay is in, from the letters its code starts with. Fixed by the client's layout, so a
# bay added as C12 lands in 256/7 without anyone choosing it; E and CP have no building yet.
SERIES_WAREHOUSE = {"A": "Godown No 256/6 Kalkere", "B": "Godown No 256/6 Kalkere", "C": "Godown No 256/7 Kalkere", "D": "Godown No 256/7 Kalkere"}


def default_parent_warehouse(code: str | None) -> str | None:
	"""The docname of the warehouse group a bay with this code belongs in, or None when its series has none."""
	match = re.match(r"([A-Z]+)\d", normalize_bay_code(code).upper())
	name = SERIES_WAREHOUSE.get(match.group(1)) if match else None
	return frappe.db.get_value("Warehouse", {"warehouse_name": name, "is_group": 1}, "name") if name else None


def normalize_bay_code(code: str | None) -> str:
	"""Bay codes are written with stray spaces ("B6 A"); scans and stickers need one spelling."""
	return re.sub(r"\s+", "", code or "")


def is_buffer_code(code: str | None) -> bool:
	return bool(_BUFFER_CODE.fullmatch(normalize_bay_code(code).upper()))


def small_lot_limit() -> int:
	return int(frappe.db.get_single_value("DMS Warehouse Settings", "small_lot_boxes") or DEFAULT_SMALL_LOT_BOXES)


def buffer_max_tile_mm() -> float:
	return float(frappe.db.get_single_value("DMS Warehouse Settings", "buffer_max_tile_mm") or DEFAULT_BUFFER_MAX_TILE_MM)


def item_fits_buffer(item_code: str | None) -> bool:
	"""A buffer bay is for short tiles only: the item's longest side must be known and under the limit
	(4 ft by default). A tile with no sizes on its Item is not assumed short, so it stays out of buffers."""
	if not item_code:
		return False
	row = frappe.db.get_value("Item", item_code, ["custom_width_mm", "custom_height_mm"], as_dict=True)
	longest = max((row.custom_width_mm or 0), (row.custom_height_mm or 0)) if row else 0
	return 0 < longest < buffer_max_tile_mm()


def linked_main_bays(bay) -> list[str]:
	"""Warehouse names of the main bays this buffer bay serves, in the order they were listed."""
	return [row.main_bay for row in (bay.get("custom_linked_main_bays") or []) if row.main_bay]


def nearest_buffers(bay_name: str) -> list[str]:
	"""Bay codes of the buffer bays that list this bay as one they serve."""
	return frappe.db.sql_list(
		"""select w.custom_bay_code from `tabLinked Main Bay` l join `tabWarehouse` w on w.name = l.parent
		where l.main_bay = %s and l.parenttype = 'Warehouse' order by w.custom_bay_code""",
		(bay_name,),
	)


def _floor_ratio(numerator: float, denominator: float) -> int:
	"""floor(a / b) that survives float noise: 1828.8 / 25.4 must be 72, not 71.99999..."""
	import math

	return math.floor(round(numerator / denominator, 6))


def compute_bay_capacity(
	length_mm: float,
	width_mm: float,
	slot_gap_mm: float,
	back_margin_boxes: int,
	front_margin_boxes: int,
	tile_width_mm: float = REFERENCE_TILE_WIDTH_MM,
	box_thickness_mm: float = REFERENCE_BOX_THICKNESS_MM,
	bay_height_mm: float | None = None,
	top_clearance_mm: float = DEFAULT_TOP_CLEARANCE_MM,
	box_height_mm: float | None = None,
	highest_tile_mm: float | None = None,
) -> dict:
	"""Slots along the bay length, then stacks going up in each slot: a lower stack across the bay
	width, and above it upper stacks 4 boxes in from the back and 5 short of the front.

	A slot is as wide as the tile with `slot_gap_mm` between neighbours only, so n slots
	need n*tile + (n-1)*gap <= length, i.e. n <= (length + gap) / (tile + gap).

	How many stacks fit going up is the usable height (bay height plus the top clearance) over the
	box height. A box taller than that leaves no stack at all. With no box height or bay height to
	go on, it is the agreed two stacks, and the caller treats the result as approximate. Beyond two,
	every further stack is the same size as the upper one (the step-down that was rejected would
	shrink them again), so 3 stacks = lower + 2 x upper."""
	slots = max(0, _floor_ratio(length_mm + slot_gap_mm, tile_width_mm + slot_gap_mm))
	lower = max(0, _floor_ratio(width_mm, box_thickness_mm))
	upper = max(0, lower - back_margin_boxes - front_margin_boxes)
	if bay_height_mm and box_height_mm:
		stacks = max(0, _floor_ratio(bay_height_mm + top_clearance_mm, box_height_mm))
		# A bay's configuration says the tallest tile it takes. That tile may stand a little over the bay's
		# own height (on its support rod), so within that limit there is always at least the one stack.
		if not stacks and highest_tile_mm and box_height_mm <= highest_tile_mm:
			stacks = 1
	else:
		stacks = DEFAULT_STACKS
	per_slot = lower + upper * (stacks - 1) if stacks else 0
	return {
		"slots": slots,
		"stacks": stacks,
		"lowerStackBoxes": lower,
		"upperStackBoxes": upper,
		"boxesPerSlot": per_slot,
		"capacityBoxes": slots * per_slot,
	}


def bay_size_label(length_mm: float, width_mm: float) -> str:
	"""The "40x6" (ft) label the rest of the app already shows next to a bay -- now derived
	from the real sizes instead of typed in, so the two can never disagree."""
	return f"{round(length_mm / MM_PER_FT, 1):g}x{round(width_mm / MM_PER_FT, 1):g}"


def default_company() -> str:
	company = frappe.defaults.get_global_default("company")
	if not company:
		frappe.throw("No default Company is configured for this site yet.")
	return company


def get_bay(bay_code: str) -> "frappe.model.document.Document":
	bay_code = normalize_bay_code(bay_code)
	name = frappe.db.get_value("Warehouse", {"custom_bay_code": bay_code}, "name")
	if not name:
		frappe.throw(f"No bay found for code {bay_code!r}", frappe.DoesNotExistError)
	return frappe.get_doc("Warehouse", name)


def suitable_categories(bay) -> list[str]:
	raw = bay.custom_suitable_categories or ""
	return [c.strip() for c in raw.split(",") if c.strip()]


def available_for_item(item_code: str) -> float:
	"""Free-to-pick qty for an item across every non-blocked bay — used by the Phase 5
	picking auto-allocate (mirrors the frontend's availableForProduct)."""
	blocked = set(
		frappe.get_all(
			"Warehouse",
			or_filters={"custom_bay_type": "blocked", "custom_bay_status": "blocked"},
			pluck="name",
		)
	)
	return sum(l["boxes"] for l in list_stock_lots(item=item_code) if l["bayId"] not in blocked)


def total_stock_for_item(item_code: str) -> float:
	"""Total on-hand qty for an item across every bay — used by the Phase 4 reorder
	engine as the real `currentStock` signal (Phase 2 could only stub this at 0)."""
	total = frappe.db.sql(
		"select sum(actual_qty) from `tabBin` where item_code=%s", (item_code,)
	)[0][0]
	return float(total or 0)


# Client finding (sheet item) "stock accuracy" -- a dealer-facing "available" count must not
# include damaged stock (a real defect, same bays claims_api/stock_api already treat specially)
# or stock set aside for display. There is no dedicated "sample" bay type in this app, so a
# display bay is the closest existing stand-in for what the client calls "sample stock" --
# revisit if a real sample bay type is ever added. Deliberately NOT applied to
# total_stock_for_item itself: warehouse/reorder/dashboard uses still need the genuine
# physical total; only a dealer's own "what can I order" number needs to stay clean.
EXCLUDED_FROM_DEALER_STOCK_BAY_TYPES = DAMAGE_BAY_TYPES | {"display"}


def sellable_stock_for_item(item_code: str) -> float:
	"""total_stock_for_item minus whatever sits in a bay a dealer shouldn't see as
	regular available stock (see EXCLUDED_FROM_DEALER_STOCK_BAY_TYPES)."""
	return sellable_stock_for_items([item_code]).get(item_code, 0.0)


def sellable_stock_for_items(item_codes) -> dict[str, float]:
	"""sellable_stock_for_item for many items in one query, {item_code: qty} (0.0 for an item with none).
	A product page asks for twenty items' availability together; asking twenty times was twenty queries."""
	codes = list(dict.fromkeys(c for c in item_codes if c))
	out = {c: 0.0 for c in codes}
	if not codes:
		return out
	for item, total in frappe.db.sql(
		"""select b.item_code, sum(b.actual_qty) from `tabBin` b
		join `tabWarehouse` w on w.name = b.warehouse
		where b.item_code in %(items)s and (w.custom_bay_type is null or w.custom_bay_type not in %(excluded)s)
		group by b.item_code""",
		{"items": tuple(codes), "excluded": tuple(EXCLUDED_FROM_DEALER_STOCK_BAY_TYPES)},
	):
		out[item] = float(total or 0)
	return out


def reserved_qty_for_item(item_code: str) -> float:
	"""BRD C.3.1 -- "stock is reserved on confirmation" had never actually been
	true: confirming a Sales Order never reduced what other dealers saw as
	available, so two dealers could both be sold the same boxes. This sums every
	live (submitted, not cancelled) Sales Order's own qty for this item that's
	still open -- not yet Dispatched (stock has already left, already reflected
	in Bin.actual_qty) or Delivered, and not Cancelled (nothing left to hold).
	Computed live from current order stages, not a stored ledger -- the moment an
	order ships or is cancelled (including sales.reservation's own auto-cancel),
	it simply stops counting here; there's no separate "release" step."""
	return reserved_qty_for_items([item_code]).get(item_code, 0.0)


def reserved_qty_for_items(item_codes) -> dict[str, float]:
	"""reserved_qty_for_item for many items in one query, {item_code: qty} (0.0 for an item nothing holds)."""
	codes = list(dict.fromkeys(c for c in item_codes if c))
	out = {c: 0.0 for c in codes}
	if not codes:
		return out
	for item, total in frappe.db.sql(
		"""select soi.item_code, sum(soi.qty) from `tabSales Order Item` soi
		join `tabSales Order` so on so.name = soi.parent
		where soi.item_code in %(items)s and so.docstatus = 1
			and so.custom_fulfillment_stage not in ('Dispatched', 'Delivered', 'Cancelled')
			and ifnull(soi.delivered_by_supplier, 0) = 0
		group by soi.item_code""",
		{"items": tuple(codes)},
	):
		out[item] = float(total or 0)
	return out


def reserving_orders_for_item(item_code: str) -> list[dict]:
	"""Staff-only breakdown behind reserved_qty_for_item's total -- which open
	Sales Order(s) are actually holding this item, and how much, so staff can see
	*why* availableStockQty is lower than the physical count (chase that order
	along, rather than just a smaller number with no explanation). Same open-
	stage definition as reserved_qty_for_item. Never shown to a dealer -- same
	category of internal operational detail as the fields dealer_portal_api's
	_INTERNAL_ORDER_KEYS/_dealer_order already strip (channel, owner, etc.)."""
	rows = frappe.db.sql(
		"""select so.name as sales_order, so.customer as dealer, sum(soi.qty) as qty
		from `tabSales Order Item` soi
		join `tabSales Order` so on so.name = soi.parent
		where soi.item_code = %(item)s and so.docstatus = 1
			and so.custom_fulfillment_stage not in ('Dispatched', 'Delivered', 'Cancelled')
			and ifnull(soi.delivered_by_supplier, 0) = 0
		group by so.name, so.customer
		order by so.transaction_date asc""",
		{"item": item_code},
		as_dict=True,
	)
	return [{"salesOrder": r.sales_order, "dealer": r.dealer, "qty": float(r.qty)} for r in rows]


def available_to_promise(item_code: str) -> float:
	"""The number a dealer should actually see and be allowed to order against --
	sellable_stock_for_item (the physical count, already minus damage/display
	bay) minus whatever's already committed to another dealer's own open order.
	Never negative: an item already oversold (data predating this check, or a
	damaged-stock claim eating into it) reads as 0 available, not a confusing
	negative number."""
	return available_to_promise_for_items([item_code]).get(item_code, 0.0)


def available_to_promise_for_items(item_codes) -> dict[str, float]:
	"""available_to_promise for many items, in two queries however many there are."""
	sellable = sellable_stock_for_items(item_codes)
	reserved = reserved_qty_for_items(sellable)
	return {code: max(0.0, qty - reserved[code]) for code, qty in sellable.items()}


def excluded_stock_for_item(item_code: str) -> list[dict]:
	"""The "View more" breakdown — how much of an item's total sits in a bay
	sellable_stock_for_item excluded, grouped by bay type, so staff/the dealer portal
	can show it exists without folding it into the regular available count."""
	rows = frappe.db.sql(
		"""select w.custom_bay_type as bay_type, sum(b.actual_qty) as boxes
		from `tabBin` b join `tabWarehouse` w on w.name = b.warehouse
		where b.item_code = %(item)s and w.custom_bay_type in %(excluded)s
		group by w.custom_bay_type
		having sum(b.actual_qty) > 0""",
		{"item": item_code, "excluded": tuple(EXCLUDED_FROM_DEALER_STOCK_BAY_TYPES)},
		as_dict=True,
	)
	return [{"bayType": r.bay_type, "boxes": float(r.boxes)} for r in rows]


def bay_used_boxes(bay_name: str) -> float:
	total = frappe.db.sql(
		"select sum(actual_qty) from `tabBin` where warehouse=%s", (bay_name,)
	)[0][0]
	return float(total or 0)


def item_packing(item_code: str | None) -> dict:
	"""What an item contributes to a bay's capacity: its tile width (slots along the bay) and the
	thickness of one packed box (boxes per stack). Either one missing falls back to the reference
	figure and marks the result approximate, so a half-filled item master never reads as exact."""
	row = (
		frappe.db.get_value("Item", item_code, ["custom_width_mm", "custom_box_thickness_mm", "custom_height_mm"], as_dict=True)
		if item_code
		else None
	)
	width = (row.custom_width_mm or 0) if row else 0
	thickness = (row.custom_box_thickness_mm or 0) if row else 0
	# A box stands on its tile's long side, so the tile height is how high one box stands.
	height = (row.custom_height_mm or 0) if row else 0
	return {
		"tileWidthMm": width or REFERENCE_TILE_WIDTH_MM,
		"boxThicknessMm": thickness or REFERENCE_BOX_THICKNESS_MM,
		"boxHeightMm": height or None,
		"exact": bool(width and thickness and height),
	}


def interlock_footprint(tile: tuple[float, float], per_tier: int | None, box_thickness_mm: float | None) -> float:
	"""The side of the square an interlocked stack takes: a tier is one group `per_tier` boxes wide (box thickness
	each) and as long as the tile, and every other tier is turned a right angle, so the stack is as wide as the
	larger of the two."""
	long_side = max(tile)
	if per_tier and box_thickness_mm:
		return max(long_side, per_tier * box_thickness_mm)
	return long_side


def floor_capacity(bay, dims: tuple[float, float] | None, config: dict | None, settings: dict | None = None, box_thickness_mm: float | None = None) -> dict:
	"""What a floor bay holds, from the bay's floor area and its configuration instead of its height and margins.

	A floor bay is kept in stacks (flat, or interlocked on edge), so it holds as many stacks as its length and
	width take of the tile's footprint, each stack as many boxes as the stacking rules allow (the floor row's own
	boxes a stack and pile height, else the site-wide figures). Each stack is one "slot": a different lot never
	shares a stack, the same rule that stops lots sharing a slot on a stand bay.

	The footprint is the tile itself for a flat stack. An interlocked tier is a full layer: one group of boxes on edge
	(like books) side by side, as long as the tile, `boxes in a tier` of the box thickness wide; the next tier is
	turned a right angle. A stack therefore takes a square of the larger of the tile's long side and a tier's
	width (see interlock_footprint). That is our reading of the client's interlock picture, not a figure they have
	given, so the result is always marked approximate. With no item it is worked out for a 600 x 600 tile."""
	from dms_erp.warehouse import placement

	length, width = flt(bay.get("custom_length_mm")), flt(bay.get("custom_width_mm"))
	tile = dims or (REFERENCE_TILE_WIDTH_MM, REFERENCE_TILE_WIDTH_MM)
	limit = placement.stack_limit(tile, config, settings, box_thickness_mm)
	if not length or not width or not limit or limit[0] == placement.STAND or limit[1] <= 0:
		return {"capacityBoxes": 0, "boxesPerSlot": None, "slots": None, "stacks": None, "exact": False}
	method, per_stack, per_tier = limit
	if method == placement.INTERLOCK:
		a = b = interlock_footprint(tile, per_tier, box_thickness_mm)
	else:
		a, b = tile
	stacks = max(math.floor(length / a) * math.floor(width / b), math.floor(length / b) * math.floor(width / a))
	return {"capacityBoxes": stacks * per_stack, "boxesPerSlot": per_stack, "slots": stacks, "stacks": None, "exact": False}


def bay_capacity_for_item(
	bay, item_code: str | None = None, configs: list[dict] | None = None, packing: dict | None = None
) -> dict:
	"""Capacity of this bay for this item, worked out from the bay's own size and the item's packing.
	With no item, or a bay made before it had sizes, it is the stored figure and approximate.
	`packing` is item_packing(item_code), passed in by a caller that loops over many bays."""
	if bay.get("custom_bay_type") == "wall":
		# A wall strip holds what the client counts it to hold (the box limit on its configuration), not a figure
		# worked out from slots: it has no length of tile-wide slots to divide.
		wall = config_for_bay(bay, configs) or {}
		return {"capacityBoxes": int(wall.get("wall_max_boxes") or 0), "boxesPerSlot": None, "slots": None, "stacks": None, "exact": True}
	if bay_placement(bay, configs) == "floor" and bay.get("custom_length_mm") and bay.get("custom_width_mm"):
		thickness = (packing or item_packing(item_code))["boxThicknessMm"] if item_code else None
		return floor_capacity(bay, tile_dims(item_code), config_for_bay(bay, configs), box_thickness_mm=thickness)
	length, width = bay.get("custom_length_mm"), bay.get("custom_width_mm")
	if not item_code or not length or not width:
		return {"capacityBoxes": bay.custom_capacity_boxes or 0, "boxesPerSlot": None, "slots": None, "stacks": None, "exact": False}
	packing = packing or item_packing(item_code)
	slot_gap = bay.get("custom_slot_gap_mm")
	back = bay.get("custom_back_margin_boxes")
	front = bay.get("custom_front_margin_boxes")
	figures = compute_bay_capacity(
		length,
		width,
		DEFAULT_SLOT_GAP_MM if slot_gap is None else slot_gap,
		DEFAULT_BACK_MARGIN_BOXES if back is None else back,
		DEFAULT_FRONT_MARGIN_BOXES if front is None else front,
		packing["tileWidthMm"],
		packing["boxThicknessMm"],
		bay.get("custom_height_mm"),
		DEFAULT_TOP_CLEARANCE_MM if bay.get("custom_top_clearance_mm") is None else bay.get("custom_top_clearance_mm"),
		packing["boxHeightMm"],
		(config_for_bay(bay, configs) or {}).get("highest_tile_mm") or None,
	)
	# Without the bay's height there is nothing to count stacks against, however complete the item.
	return {**figures, "exact": packing["exact"] and bool(bay.get("custom_height_mm"))}


def bay_occupancy(bay, item_code: str | None = None, configs: list[dict] | None = None) -> dict:
	used = bay_used_boxes(bay.name)
	capacity = bay_capacity_for_item(bay, item_code, configs)["capacityBoxes"]
	pct = round((used / capacity) * 100) if capacity else 0
	return {"current": used, "pct": pct, "free": max(0, capacity - used)}


def free_in_new_slots(bay, item_code: str | None, occupants: dict, configs: list[dict] | None = None, packing_for=None, batch: str | None = None) -> int:
	"""Boxes of `item_code` a new lot can go into this bay, counting only what it may really use.

	Different batches and different categories never share a slot or a stack: whatever a slot already holds, only
	that same lot may be added to it, so a new lot takes the empty slots (plus the unfilled end of its own lot's
	slot). Free space is therefore not the capacity minus the boxes on hand, which would count the loose end of
	another lot's slot. `occupants` maps (item, batch) -> boxes on hand in the bay; a batch of None (the stock
	figures that carry no batch) matches any batch of the same item. A wall strip holds one stack, so another lot
	there leaves it nothing. A bay with no length or width has no slots to count, so it keeps capacity minus boxes.
	The result never exceeds that old figure."""
	import math

	configs = load_configs() if configs is None else configs
	packing_for = packing_for or item_packing

	def same(key):
		return key[0] == item_code and (batch is None or key[1] in (None, batch))

	held = {k: b for k, b in occupants.items() if b and b > 0}
	total = sum(held.values())
	here = bay_capacity_for_item(bay, item_code, configs, packing_for(item_code) if item_code else None)
	legacy = max(0, here["capacityBoxes"] - total)
	if bay.get("custom_bay_type") == "wall":
		return 0 if any(not same(k) for k in held) else legacy
	per, slots = here["boxesPerSlot"], here["slots"]
	if not per or not slots:
		return legacy
	slots_used, top_up = 0.0, 0
	for key, boxes in held.items():
		theirs = bay_capacity_for_item(bay, key[0], configs, packing_for(key[0]))
		per_theirs, slots_theirs = theirs["boxesPerSlot"], theirs["slots"]
		if not per_theirs or not slots_theirs:
			slots_used += boxes / max(here["capacityBoxes"], 1) * slots
			continue
		n = math.ceil(boxes / per_theirs)
		slots_used += n * slots / slots_theirs
		if same(key):
			top_up += n * per_theirs - boxes
	return int(min(legacy, math.floor(max(0.0, slots - slots_used) + 1e-9) * per + max(0, top_up)))


def wall_bay_of(bay) -> dict | None:
	"""The wall bay that belongs to this main bay, with how much is on it, or None (not a main bay, or none made)."""
	if bay.get("custom_bay_type") != "main":
		return None
	wall = frappe.db.get_value("Warehouse", {"custom_wall_of": bay.name}, ["name", "custom_bay_code", "custom_capacity_boxes"], as_dict=True)
	if not wall:
		return None
	used = bay_used_boxes(wall.name)
	capacity = int(wall.custom_capacity_boxes or 0)
	return {"id": wall.name, "code": wall.custom_bay_code, "capacityBoxes": capacity, "occupiedBoxes": used, "freeBoxes": max(0, capacity - used)}


def serialize_bay(bay, item_code: str | None = None, configs: list[dict] | None = None) -> dict:
	"""`item_code` makes capacity, occupancy and free boxes the figures for that item; without it
	they are for the reference item and approximate."""
	configs = load_configs() if configs is None else configs
	occ = bay_occupancy(bay, item_code, configs)
	for_item = bay_capacity_for_item(bay, item_code, configs)
	config = config_for_bay(bay, configs)
	# parent_warehouse is the company-abbreviation-suffixed doc name (ERPNext's own
	# Warehouse autoname behavior) — resolve it back to the clean display name.
	parent_name = frappe.get_cached_value("Warehouse", bay.parent_warehouse, "warehouse_name") if bay.parent_warehouse else None
	return {
		"id": bay.name,
		"code": bay.custom_bay_code,
		"name": bay.warehouse_name,
		"warehouse": parent_name,
		"type": bay.custom_bay_type,
		"dimensions": bay.custom_dimensions,
		# The length and width as the bay's owner entered them ("36x8 ft", "10.973 m x 8 ft"), and the unit each
		# size was entered in. `dimensions` above stays the feet label older screens append " ft" to.
		"sizeLabel": size_label(bay.get("custom_length_mm"), bay.get("custom_width_mm"), units_of(bay))
		if bay.get("custom_length_mm") and bay.get("custom_width_mm")
		else None,
		"units": units_of(bay),
		# For `item_code` when one was given and has its tile width and box thickness; otherwise worked
		# out for the reference item (see REFERENCE_TILE_WIDTH_MM) and approximate.
		"capacityBoxes": for_item["capacityBoxes"],
		"capacityIsApproximate": not for_item["exact"],
		"boxesPerSlot": for_item["boxesPerSlot"],
		"stacks": for_item.get("stacks"),
		# None on a bay created before these fields existed.
		"lengthMm": bay.get("custom_length_mm"),
		"widthMm": bay.get("custom_width_mm"),
		"heightMm": bay.get("custom_height_mm"),
		"slotGapMm": bay.get("custom_slot_gap_mm"),
		"backMarginBoxes": bay.get("custom_back_margin_boxes"),
		"frontMarginBoxes": bay.get("custom_front_margin_boxes"),
		"topClearanceMm": bay.get("custom_top_clearance_mm"),
		"suitableCategories": suitable_categories(bay),
		"status": bay.custom_bay_status,
		"zone": bay.custom_zone,
		"row": bay.custom_row,
		# The first of linkedMainBays, kept for screens written when a buffer bay had only one.
		"linkedMainBay": (linked_main_bays(bay) or [bay.custom_linked_main_bay or None])[0],
		"linkedMainBays": linked_main_bays(bay),
		"nearestBuffers": nearest_buffers(bay.name) if bay.custom_bay_type == "main" else [],
		# A wall bay says whose it is; an A or B bay says what is on its wall space, so the stock there is
		# shown with it and not as a separate bay to hunt for.
		"wallOf": frappe.db.get_value("Warehouse", bay.custom_wall_of, "custom_bay_code") if bay.get("custom_wall_of") else None,
		"wallBay": wall_bay_of(bay),
		"isDoorBay": bool(bay.get("custom_is_door_bay")),
		"takesSmallLots": bool(bay.get("custom_takes_small_lots")),
		"allowedPlacement": bay.get("custom_allowed_placement") or "both",
		# The configuration in force (chosen by hand, else by height); `bayConfigChosen` says which.
		"bayConfig": config["name"] if config else None,
		"placement": bay_placement(bay, configs),
		"placementChosen": bay.get("custom_bay_placement") or None,
		"bayConfigChosen": bay.get("custom_bay_config") or None,
		"occupiedBoxes": occ["current"],
		"occupancyPct": occ["pct"],
		"freeBoxes": occ["free"],
	}


def claim_ref_for_lot(bay_name: str, item_code: str, batch_no: str) -> str | None:
	"""Trace a lot back through Stock Ledger Entry to the Stock Entry that moved it
	into this bay, and return its `custom_claim_ref` (Phase 6) if one was filed.
	Shared by `list_stock_lots` (per-lot `claimRef`) and the Phase 8 dashboard's
	"damage awaiting claim" count, so both use the same trace.

	Same v15 Serial and Batch Bundle wrinkle as `list_stock_lots` (see its
	docstring) — `batch_no` lives on the bundle's Serial and Batch Entry rows,
	not on Stock Ledger Entry directly, once a site is on that batch-tracking
	model, so this needs the same left join rather than filtering `batch_no`
	on Stock Ledger Entry directly."""
	rows = frappe.db.sql(
		"""
		select distinct sle.voucher_no as voucher_no
		from `tabStock Ledger Entry` sle
		left join `tabSerial and Batch Entry` sbe on sbe.parent = sle.serial_and_batch_bundle
		where sle.warehouse = %(warehouse)s
			and sle.item_code = %(item_code)s
			and coalesce(sbe.batch_no, sle.batch_no) = %(batch_no)s
			and sle.voucher_type = 'Stock Entry'
			and coalesce(sbe.qty, sle.actual_qty) > 0
		""",
		{"warehouse": bay_name, "item_code": item_code, "batch_no": batch_no},
		as_dict=True,
	)
	for row in rows:
		claim_ref = frappe.db.get_value("Stock Entry", row.voucher_no, "custom_claim_ref")
		if claim_ref:
			return claim_ref
	return None


def list_stock_lots(bay: str | None = None, item: str | None = None) -> list[dict]:
	"""Live aggregate of on-hand qty by item+warehouse+batch, sourced from Stock
	Ledger Entry (Bin has no batch dimension). Zero/negative-cleared batches are
	dropped, matching how the frontend's `lots` only ever lists what's physically
	present.

	ERPNext v15 moved batch tracking off the legacy `Stock Ledger Entry.batch_no`
	column and onto `Serial and Batch Bundle` (child table `Serial and Batch
	Entry`, one row per batch in the bundle, linked via `sle.serial_and_batch_bundle`).
	`batch_no` is left blank on every such entry now, so filtering on it directly
	silently returned nothing. This left-joins the bundle's per-batch rows and
	falls back to the legacy column for any entry that still uses it directly —
	`Serial and Batch Entry.qty` is already signed the same way `sle.actual_qty`
	is (negative for an outward leg, positive for inward); `is_outward` is not a
	"flip this positive magnitude" flag, so it must not be applied on top of qty's
	own sign — doing so double-flips outward legs back to positive."""
	conditions = ["sle.is_cancelled = 0"]
	values: dict = {}
	if bay:
		conditions.append("sle.warehouse = %(warehouse)s")
		values["warehouse"] = bay
	if item:
		conditions.append("sle.item_code = %(item)s")
		values["item"] = item

	rows = frappe.db.sql(
		f"""
		select
			sle.warehouse as bay,
			sle.item_code as item_code,
			coalesce(sbe.batch_no, sle.batch_no) as batch_no,
			sum(coalesce(sbe.qty, sle.actual_qty)) as boxes,
			min(sle.posting_date) as stored_at
		from `tabStock Ledger Entry` sle
		left join `tabSerial and Batch Entry` sbe on sbe.parent = sle.serial_and_batch_bundle
		where {' and '.join(conditions)}
			and (sbe.batch_no is not null or (sle.batch_no is not null and sle.batch_no != ''))
		group by sle.warehouse, sle.item_code, coalesce(sbe.batch_no, sle.batch_no)
		having sum(coalesce(sbe.qty, sle.actual_qty)) > 0
		""",
		values,
		as_dict=True,
	)

	# Bulk-fetch everything the loop below needs instead of one query (or one
	# get_cached_doc/get_cached_value round trip) per row -- with a few thousand
	# rows spanning a few hundred distinct items/bays/batches, that N+1 pattern is
	# the actual cost of this endpoint (list_stock_lots backs the Stock View page).
	item_codes = {r.item_code for r in rows}
	bays = {r.bay for r in rows}
	batch_nos = {r.batch_no for r in rows if r.batch_no}

	items_by_code = {
		d.name: d
		for d in frappe.get_all(
			"Item",
			filters={"name": ["in", list(item_codes)]},
			fields=["name", "item_name", "item_group", "custom_weight_per_box_kg", "custom_pieces_per_box", "custom_sqft_per_box"],
		)
	}
	bay_type_by_name = (
		{w.name: w.custom_bay_type for w in frappe.get_all("Warehouse", filters={"name": ["in", list(bays)]}, fields=["name", "custom_bay_type"])}
		if bays
		else {}
	)
	# A real batch's own weight (BRD C.1.3/C.6.1) can differ from the Item's standard
	# weight -- prefer it, falling back to the Item's own weight for any batch created
	# before this field existed (custom_batch_weight_kg unset).
	batch_weight_by_no = (
		{b.name: b.custom_batch_weight_kg for b in frappe.get_all("Batch", filters={"name": ["in", list(batch_nos)]}, fields=["name", "custom_batch_weight_kg"]) if b.custom_batch_weight_kg is not None}
		if batch_nos
		else {}
	)

	recorded_damage = _recorded_damage_types(
		{(r.item_code, r.batch_no) for r in rows if bay_type_by_name.get(r.bay) in DAMAGE_BAY_TYPES}
	)

	out = []
	for row in rows:
		item_doc = items_by_code[row.item_code]
		bay_type = bay_type_by_name.get(row.bay)
		is_damage_bay = bay_type in DAMAGE_BAY_TYPES
		weight_per_box_kg = batch_weight_by_no.get(row.batch_no, item_doc.custom_weight_per_box_kg)
		pieces_per_box = item_doc.custom_pieces_per_box
		sqft_per_box = item_doc.custom_sqft_per_box
		sqm_per_box = round(sqft_per_box * SQFT_TO_SQM, 4) if sqft_per_box is not None else None
		out.append(
			{
				# No dedicated "lot" doctype exists (see module docstring) — this is a
				# stable synthetic id over the group-by key, for frontend list-item keys only.
				"id": f"{row.bay}::{row.item_code}::{row.batch_no}",
				"bayId": row.bay,
				"itemCode": row.item_code,
				"productId": row.item_code,
				"itemName": item_doc.item_name,
				"category": item_doc.item_group,
				"batchNumber": row.batch_no,
				"boxes": row.boxes,
				"weightPerBoxKg": weight_per_box_kg,
				"totalWeightKg": (weight_per_box_kg or 0) * row.boxes if weight_per_box_kg is not None else None,
				"piecesPerBox": pieces_per_box,
				"totalPieces": (pieces_per_box or 0) * row.boxes if pieces_per_box is not None else None,
				"sqftPerBox": sqft_per_box,
				"totalSqft": (sqft_per_box or 0) * row.boxes if sqft_per_box is not None else None,
				"sqmPerBox": sqm_per_box,
				"totalSqm": round((sqm_per_box or 0) * row.boxes, 4) if sqm_per_box is not None else None,
				"storedAt": str(row.stored_at),
				"damageType": bay_type if is_damage_bay else None,
				# What staff chose on the Damage screen (Broken, Chipped, ...); `damageType` above stays the bay's
				# type because several screens and claims_api read it as "this lot is set aside as damaged".
				"recordedDamageType": recorded_damage.get((row.item_code, row.batch_no)) if is_damage_bay else None,
				"claimRef": claim_ref_for_lot(row.bay, row.item_code, row.batch_no) if is_damage_bay else None,
			}
		)
	return out


def _recorded_damage_types(pairs: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
	"""{(item, batch): the damage type staff picked when moving it to a damage bay}, latest entry winning.
	Read off the Stock Entry that moved it (custom_damage_type), once for all lots, so the register can
	show "Broken" rather than the name of the bay type."""
	if not pairs:
		return {}
	entries = frappe.db.sql(
		"""select d.item_code, coalesce(sbe.batch_no, d.batch_no) as batch_no, se.custom_damage_type as damage_type
		from `tabStock Entry` se
		join `tabStock Entry Detail` d on d.parent = se.name
		left join `tabSerial and Batch Entry` sbe on sbe.parent = d.serial_and_batch_bundle
		where se.docstatus = 1 and ifnull(se.custom_damage_type, '') != '' and d.item_code in %(items)s
		order by se.creation""",
		{"items": tuple({item for item, _batch in pairs})},
		as_dict=True,
	)
	return {(e.item_code, e.batch_no): e.damage_type for e in entries if (e.item_code, e.batch_no) in pairs}


_LOTS_CACHE_PREFIX = "dms_stock_lots"
_LOTS_CACHE_TTL_SEC = 60


def list_stock_lots_cached(bay: str | None = None, item: str | None = None) -> list[dict]:
	"""list_stock_lots for screens that only *display* stock (the Stock list, the dashboards, the
	stock reports). That query adds up the whole stock ledger and takes seconds on a migrated site,
	and the Warehouse dashboard alone ran it several times per load. The result is kept for up to a
	minute and cleared the moment any stock movement is written (see clear_stock_lots_cache,
	wired in hooks.py), so a screen never shows stock older than the last movement.

	Deliberately not used where stock is checked before a write (transfers, allocation, picking):
	those keep calling list_stock_lots directly and always read the ledger."""
	if _after_commit_clear_queued():
		# This transaction has already written stock the shared cache has not been told about (the clear is
		# queued for the commit). Reading through the cache now would show lots without the later writes, and
		# would store this transaction's uncommitted state for everyone else until the commit clears it.
		return list_stock_lots(bay=bay, item=item)
	key = f"{_LOTS_CACHE_PREFIX}:{bay or ''}:{item or ''}"
	# expires=True: without it Frappe remembers a *miss* for the rest of the request, so the second
	# call in one request (the Warehouse dashboard makes four) would never see the stored value.
	hit = frappe.cache.get_value(key, expires=True)
	if hit is not None:
		return hit
	lots = list_stock_lots(bay=bay, item=item)
	frappe.cache.set_value(key, lots, expires_in_sec=_LOTS_CACHE_TTL_SEC)
	return lots


def _clear_stock_lots_after_commit():
	frappe.cache.delete_keys(_LOTS_CACHE_PREFIX)


def clear_stock_lots_cache(doc=None, method=None):
	"""Doc-event hook: any Stock Ledger Entry written, or Serial and Batch Bundle submitted or
	cancelled, makes the cached lots stale. Cleared now and again after commit, so a read that
	lands between the write and the commit can't re-cache the old figures.

	Once per transaction, not once per call. Clearing is a Redis KEYS scan over the whole keyspace, and
	this runs on both after_insert and on_update of every Stock Ledger Entry (an insert fires both), each
	call also queueing its own after-commit scan: four scans per row, so a 30-line invoice cost 120.
	The after-commit clear is what makes the cache correct, so while one is already queued every
	further call in the same transaction has nothing left to do. A commit runs the queue and a
	rollback empties it; either way the next write clears again."""
	if _after_commit_clear_queued():
		return
	frappe.cache.delete_keys(_LOTS_CACHE_PREFIX)
	frappe.db.after_commit.add(_clear_stock_lots_after_commit)


def _after_commit_clear_queued() -> bool:
	"""Whether this transaction has already queued its clear. Reads Frappe's callback queue, which has
	no public lookup; if that internal ever changes shape this says False and every call clears, which
	is the old (slow but correct) behaviour."""
	queued = getattr(frappe.db.after_commit, "_functions", None)
	return queued is not None and _clear_stock_lots_after_commit in queued


def _ranked_batches(item: str) -> list[dict]:
	"""Every batch of an item, on-hand qty summed across every bay it's split over
	(list_stock_lots' rows are per-bay-per-batch, not per-batch), ranked largest
	first. Shared by top_batches (a capped view) and suggest_batch_combination
	(which needs the full ranking, not just the top N)."""
	lots = list_stock_lots(item=item)
	by_batch: dict[str, dict] = {}
	for lot in lots:
		row = by_batch.setdefault(
			lot["batchNumber"],
			{"batchNumber": lot["batchNumber"], "itemCode": lot["itemCode"], "itemName": lot["itemName"], "boxes": 0},
		)
		row["boxes"] += lot["boxes"]
	return sorted(by_batch.values(), key=lambda r: r["boxes"], reverse=True)


def top_batches(item: str, n: int = 3) -> list[dict]:
	"""BRD C.6.2: the top-N batches by on-hand qty for a dealer-facing view."""
	return _ranked_batches(item)[:n]


def item_codes_with_batch(search: str) -> set[str]:
	"""ISS-2026-00712 -- batch-number search for the dealer catalog listing (get_catalog).
	A partial match (LIKE) since a dealer is typing a batch number from a label, not
	necessarily the exact full code.

	Read straight off the Batch table (its `item` link), not the stock ledger. The earlier version
	joined the whole Stock Ledger Entry / Serial and Batch Entry history for every typed word to
	find which items a batch's stock belonged to (4 to 6 seconds each time), and a batch only ever
	holds stock of the one item it was created for, so the ledger scan found the same items.
	Verified on the live-sized data: identical item sets for every term tried, 0.1 s instead of 2-5 s."""
	return set(
		frappe.db.sql(
			"select distinct item from `tabBatch` where name like %(s)s and ifnull(item, '') != ''",
			{"s": f"%{search}%"},
			pluck=True,
		)
	)


def all_batches(item: str) -> list[dict]:
	"""Every batch of an item, ranked largest first -- the uncapped sibling of
	top_batches, for a caller that genuinely needs the full breakdown rather than
	a capped preview (comms.flow_api's WhatsApp gap #2: "if multiple batches are
	available, all the batches should list down with the individual quantities,"
	not just a flat total or a top-3 preview)."""
	return _ranked_batches(item)


def suggest_batch_combination(item: str, required_qty: float) -> dict:
	"""BRD C.2.2: reply suggests a batch meeting the required qty; if no single
	batch suffices, suggest a 2-3 batch combination. Greedy, largest-first — not
	an optimal subset-sum, since the BRD's own framing ("if no single batch
	suffices...") describes reaching for the next-largest lot, not hunting for a
	tighter-fitting smaller combination.

	Returns {"sufficient", "batches", "totalBoxes"}. `sufficient` is False when even
	the 3 largest batches combined fall short — `batches`/`totalBoxes` are still
	returned as the closest available fallback, not withheld."""
	ranked = _ranked_batches(item)

	if ranked and ranked[0]["boxes"] >= required_qty:
		return {"sufficient": True, "batches": [ranked[0]], "totalBoxes": ranked[0]["boxes"]}

	combo: list[dict] = []
	total = 0.0
	for row in ranked[:3]:
		combo.append(row)
		total += row["boxes"]
		if total >= required_qty:
			break

	return {"sufficient": total >= required_qty, "batches": combo, "totalBoxes": total}


def ensure_batch(item_code: str, batch_no: str, weight_per_box_kg: float | None = None) -> str:
	if frappe.db.exists("Batch", batch_no):
		return batch_no
	# BRD C.1.3/C.6.1: a batch's actual weight can differ from the Item's standard
	# weight (the manufacturer's material can change batch to batch) -- defaults to
	# the Item's own standard weight when the caller doesn't override it.
	if weight_per_box_kg is None:
		weight_per_box_kg = frappe.get_cached_value("Item", item_code, "custom_weight_per_box_kg")
	frappe.get_doc(
		{"doctype": "Batch", "batch_id": batch_no, "item": item_code, "custom_batch_weight_kg": weight_per_box_kg}
	).insert(ignore_permissions=True)
	return batch_no


def bay_series(code: str | None) -> str:
	"""The letters a bay code starts with when a number follows them: B6A is B; CP has none."""
	match = re.match(r"([A-Z]+)-?\d", normalize_bay_code(code).upper())
	return match.group(1) if match else ""


def suggest_bays(category: str, qty: float, kind: str = "normal", item: str | None = None) -> dict:
	"""Candidate bays for a lot, plus `split`: the lot divided across them in the order it should be put away.

	`main` and `buffer` are the scored lists older screens read. `split` is what the allocation wizard
	uses, and follows the buffer rules:
	  * A bay is offered only if the item's tile size is one its Bay Configuration lists (and not taller than
	    its highest tile); a bay with no configuration has no size rule.
	  * A buffer bay takes a lot only when the lot is small (at or under DMS Warehouse Settings' small-lot
	    limit), the item's tiles are short (under the buffer tile limit, 4 ft) and the bay is ticked "Takes
	    small lots". A big lot, or a long tile, never goes to a buffer bay.
	  * A small lot goes to the bays ticked "Takes small lots" first (those that are buffer bays only if the
	    item is short), then to a main bay if none of them has room.
	  * A bigger lot goes to the best main bay (one that holds it all, else the roomiest), then other main bays.
	  * Bay Configuration's series rules limit which bay series a lot may go to (small tiles and small lots:
	    C and D only). Nothing else is offered, so boxes that don't fit there come back as unplaced.
	  * A wall bay (the strip between two bays in the A and B series) is tried first, for a lot no bigger than
	    the boxes its Bay Configuration says a strip holds and a tile size that configuration lists. It is
	    exempt from the small-lot series rule, which would otherwise send the very lots it is for to C and D.
	  * A tile 6 ft or taller is offered stand bays only. Each part of the split says how to keep it
	    (placement.py).
	Damage and insurance-claim lots split across their own bays only."""
	# Imported here: placement reads the small-lot limit from this module.
	from dms_erp.warehouse import placement

	wanted_types = ["damage"] if kind == "damage" else ["insurance_claim"] if kind == "claim" else ["main"]
	limit = small_lot_limit()
	small_lot = kind == "normal" and qty <= limit
	buffer_ok = small_lot and item_fits_buffer(item)

	# Read once for all bays. Asked bay by bay (and each bay loaded and serialized in full just to rank it),
	# one item line cost over a thousand queries and several seconds on a site with a few hundred bays.
	# Categories come from Bin too: the batch-wise lots add up the whole stock ledger, seconds on a migrated site.
	used, categories, occupants = {}, {}, {}
	for bay_name, group, boxes, item_code in frappe.db.sql(
		"select b.warehouse, i.item_group, b.actual_qty, b.item_code from `tabBin` b join `tabItem` i on i.name = b.item_code"
	):
		used[bay_name] = used.get(bay_name, 0) + float(boxes or 0)
		if boxes and boxes > 0:
			categories.setdefault(bay_name, set()).add(group)
			occupants.setdefault(bay_name, {})[(item_code, None)] = float(boxes)
	packings = {}

	def packing_for(code):
		if code not in packings:
			packings[code] = packing if code == item and packing else item_packing(code)
		return packings[code]
	packing = item_packing(item) if item else None

	def score(bay, free):
		s = 40
		if category in suitable_categories(bay):
			s += 45  # strict bays only reach here for their own categories; this ranks them above open bays
		if free >= qty:
			s += 15
		# A bay holding another category is still a candidate: size and free space decide, and a different lot
		# only ever takes empty slots (see free_in_new_slots). Same category is merely preferred.
		if categories.get(bay.name, set()) == {category}:
			s += 10
		return max(5, min(99, s))

	configs = load_configs()
	dims = tile_dims(item) if item else None
	settings = placement.placement_settings()
	# Only where the site has stand bays at all; one that has set none up has no stand rule to apply.
	has_stands = any(c["applies_to"] == "stand" for c in configs)

	# Damaged and claim stock goes to its own bays whatever its size or quantity.
	only_series = series_required(configs, dims, qty)[0] if kind == "normal" else set()
	home = tile_home(configs, dims, settings["interlock_below_mm"]) if kind == "normal" else None

	def build(types=None, extra_filters=None):
		filters = {"custom_bay_status": "active", "is_group": 0, **(extra_filters or {})}
		if types:
			filters["custom_bay_type"] = ["in", types]
		suggestions = []
		for bay in frappe.get_all("Warehouse", filters=filters, fields=["*"]):
			# A bay only takes the tile sizes its configuration lists, and nothing above its highest tile.
			config = config_for_bay(bay, configs)
			is_wall = bay.custom_bay_type == "wall"
			# A wall strip answers to its own configuration (its series, its box limit), not to the small-lot
			# series rule: that rule sends small lots to C and D, and a small lot is exactly what the wall is for.
			if is_wall and (not config or qty > flt(config.get("wall_max_boxes"))):
				continue
			if only_series and not is_wall and bay_series(bay.custom_bay_code) not in only_series:
				continue
			# Ticked categories make the bay strict: it is not offered to any other category. A bay with none ticked
			# takes any category (and the slot rule alone keeps lots apart).
			if kind == "normal" and not category_allowed(bay, category):
				continue
			# Floor tiles go to floor bays and stand tiles to stand bays, whatever the series letters are.
			if kind == "normal" and home and bay.custom_bay_type == "main" and bay_placement(bay, configs) != home:
				continue
			if item and not config_allows(config, dims)[0]:
				continue
			# Damaged and claim stock goes to its own bays whatever its size.
			if kind == "normal" and has_stands and not is_wall and placement.needs_stand(dims, config, settings):
				continue
			free = free_in_new_slots(bay, item, occupants.get(bay.name, {}), configs, packing_for)
			if free <= 0:
				continue
			suggestions.append(
				{
					"name": bay.name,
					"config": config,
					"type": bay.custom_bay_type,
					"free": free,
					"score": score(bay, free),
					"reason": "Full quantity fits" if free >= qty else f"Partial fit — {free} boxes free",
				}
			)
		suggestions.sort(key=lambda s: (-s["score"], -s["free"]))
		return suggestions

	main = build(wanted_types)
	# The wall strip comes first, then the alternatives, then buffer (the order in the client's walkthrough).
	wall = build(["wall"]) if kind == "normal" else []
	buffer = build(["buffer"], {"custom_takes_small_lots": 1}) if buffer_ok else []
	small = [s for s in build(None, {"custom_takes_small_lots": 1}) if buffer_ok or s["type"] != "buffer"] if small_lot else []

	wall_order = [
		(s, f"Wall bay of {frappe.db.get_value('Warehouse', frappe.db.get_value('Warehouse', s['name'], 'custom_wall_of'), 'custom_bay_code')} — stack from the wall")
		for s in wall
	]
	if kind != "normal":
		order = [(s, s["reason"]) for s in main]
	elif small_lot:
		order = wall_order + [(s, "Small lot — takes small lots") for s in small] + _large_lot_order(main, qty)
	else:
		order = wall_order + _large_lot_order(main, qty)

	# Only the bays actually answered with are loaded and serialized in full.
	rows = {}

	def answer(entry):
		name = entry["name"]
		if name not in rows:
			rows[name] = serialize_bay(frappe.get_doc("Warehouse", name), item, configs)
		return {
			"bay": rows[name],
			"free": entry["free"],
			"pct": rows[name]["occupancyPct"],
			"score": entry["score"],
			"reason": entry["reason"],
		}

	remaining, split, seen = qty, [], set()
	for entry, reason in order:
		bay_id = entry["name"]
		if remaining <= 0:
			break
		if bay_id in seen:
			continue
		seen.add(bay_id)
		take = min(remaining, entry["free"])
		# Interlocked and flat are floor-bay methods; a stand bay just holds the tile standing.
		on_floor = bool(entry["config"]) and (entry["config"]["applies_to"] == "floor" or bool(entry["config"].get("floor_rows")))
		thickness = packing["boxThicknessMm"] if packing else None
		how = placement.plan(dims, take, entry["config"], settings, thickness) if kind == "normal" and on_floor else None
		split.append({"bay": answer(entry)["bay"], "qty": take, "reason": reason, "placement": how})
		remaining -= take

	return {
		"wall": [answer(s) for s in wall[:4]],
		"main": [answer(s) for s in main[:4]],
		"buffer": [answer(s) for s in buffer[:3]],
		"smallLot": [answer(s) for s in small[:4]],
		"split": split,
		"unplaced": max(0, remaining),
		"smallLotLimit": limit,
	}


def _large_lot_order(main: list[dict], qty: float) -> list[tuple[dict, str]]:
	"""Best main bay first (one that holds it all, else the roomiest), then the other main bays. Entries
	are the scored suggestions built in suggest_bays."""
	if not main:
		return []
	first = next((s for s in main if s["free"] >= qty), max(main, key=lambda s: s["free"]))
	return [(first, first["reason"])] + [(s, "Other main bay") for s in main if s is not first]


def category_allowed(bay, category: str) -> bool:
	"""A bay with categories ticked takes only those; one with none ticked takes any. Strict only where the
	client ticked something, so a site that never fills the list sees no change, and mixing is still stopped
	inside a slot by free_in_new_slots."""
	cats = suitable_categories(bay)
	return not cats or category in cats


def validate_allocation(bay_code: str, qty: float, category: str, item: str | None = None, batch: str | None = None) -> list[dict]:
	bay = get_bay(bay_code)
	row = serialize_bay(bay, item)
	issues = []

	if item:
		from dms_erp.warehouse import placement

		configs = load_configs()
		config, dims = config_for_bay(bay, configs), tile_dims(item)
		only_series = series_required(configs, dims, qty)[0]
		allowed, why = config_allows(config, dims)
		home = tile_home(configs, dims, placement.placement_settings()["interlock_below_mm"])
		if home and bay.custom_bay_type == "main" and bay_placement(bay, configs) != home:
			# A warning, not an error, like the series rule: an error would stop a receipt while the right kind of bay is full.
			issues.append({"level": "warning", "message": f"A tile this size belongs in a {home} bay; {row['code']} is a {'floor' if home == 'stand' else 'stand'} bay."})
		if only_series and bay.custom_bay_type in ("main", "buffer") and bay_series(bay.custom_bay_code) not in only_series:
			# A warning, not an error: an error would stop a receipt while the allowed series has no room.
			issues.append({"level": "warning", "message": f"This lot belongs in {' or '.join(sorted(only_series))} bays only (Bay Configuration)."})
		if not allowed:
			issues.append({"level": "error", "message": why})
		elif bay.custom_bay_type == "main" and placement.needs_stand(dims, config):
			# A warning, not an error: a bay may simply not have been measured yet.
			issues.append({"level": "warning", "message": f"{row['code']} is not set up as a stand bay, and a tile this tall is never kept flat."})

	if bay.custom_bay_type == "blocked" or bay.custom_bay_status == "blocked":
		issues.append({"level": "error", "message": f"{row['code']} is blocked — cannot store material."})
	lots = list_stock_lots(bay=bay.name)
	free = free_in_new_slots(bay, item, {(l["itemCode"], l["batchNumber"]): l["boxes"] for l in lots}, batch=batch) if item else row["freeBoxes"]
	if qty > free:
		note = " Another batch or item group cannot share a slot, so only empty slots count." if free < row["freeBoxes"] else ""
		issues.append({"level": "error", "message": f"Exceeds capacity of {row['code']} — only {free} boxes free.{note}"})
	if not category_allowed(bay, category):
		issues.append({"level": "error", "message": f"{row['code']} is reserved for {', '.join(suitable_categories(bay))}. Incoming item is from the {category} item group."})

	return issues
