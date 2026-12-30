"""Bay master (BRD §10) — bays are ERPNext Warehouses (see warehouse/setup.py and
warehouse/utils.py for the mapping and serialization).

list_bays is paginated (`limit`/`offset`, via dms_erp.pagination.clamp) and
returns `{"items", "total", "limit", "offset"}`, not a bare list -- reports and
the warehouse dashboard need the whole result set, so they call list_all_bays
(unpaginated, internal-only) instead of the whitelisted endpoint.
"""

import re

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from dms_erp.approvals.api import (
	DECIDE_ROLES,
	gate_authorized_action,
	raise_approval_request,
)
from dms_erp.pagination import clamp
from dms_erp.warehouse.bay_config import bay_placement, config_for_bay, load_configs
from dms_erp.warehouse.setup import ALLOWED_PLACEMENTS
from dms_erp.warehouse.units import clean_units, unit_field_values, units_of
from dms_erp.warehouse.utils import (
	DEFAULT_BACK_MARGIN_BOXES,
	DEFAULT_FRONT_MARGIN_BOXES,
	DEFAULT_SLOT_GAP_MM,
	DEFAULT_TOP_CLEARANCE_MM,
	MM_PER_FT,
	bay_series,
	bay_size_label,
	compute_bay_capacity,
	default_company,
	default_parent_warehouse,
	floor_capacity,
	get_bay,
	is_buffer_code,
	normalize_bay_code,
	serialize_bay,
)

# Who works with bays day to day: allocate, move and pick stock, print labels, view the Bay Master and the
# bay configurations. These roles are NOT allowed to change what a bay is -- see BAY_EDIT_ROLES.
BAY_WRITE_ROLES = {"DMS Warehouse", "DMS Management", "System Manager"}
# Who may create, change or delete the Bay Master (client request, Dec 2026). A bay's size decides where every
# box in the godown may go, so changing it is an administrator's call, not something warehouse or management
# staff do while working. Bay Configuration rows are no longer here: see bay_config_api._assert_can_manage. Kept apart from
# BAY_WRITE_ROLES on purpose: that one also gates stock movement, which these staff must keep doing.
BAY_EDIT_ROLES = {"System Manager"}

# camelCase patch key -> (Warehouse fieldname, human label). Order is the order the form shows them.
GEOMETRY_FIELDS = {
	"lengthMm": ("custom_length_mm", "Bay length"),
	"widthMm": ("custom_width_mm", "Bay width"),
	"heightMm": ("custom_height_mm", "Bay height"),
	"slotGapMm": ("custom_slot_gap_mm", "Gap between slots"),
	"backMarginBoxes": ("custom_back_margin_boxes", "Back margin"),
	"frontMarginBoxes": ("custom_front_margin_boxes", "Front margin"),
	"topClearanceMm": ("custom_top_clearance_mm", "Top clearance"),
}


def _floor_config(code: str | None, bay_type: str | None, bay_config: str | None, placement: str | None) -> dict | None:
	"""The floor configuration a bay follows, or None when it is a stand bay (or a wall bay). A main bay is a floor
	bay when picked as Floor placement, given a floor configuration, or in a floor series (C, D) and not told
	otherwise; a buffer bay is always one (see bay_config.bay_placement)."""
	if bay_type not in ("main", "buffer"):
		return None
	bay = {"custom_bay_type": bay_type, "custom_bay_config": bay_config or "", "custom_bay_placement": placement or "", "custom_bay_code": code}
	configs = load_configs()
	if bay_placement(bay, configs) != "floor":
		return None
	# A site with no buffer row still has floor rows to size the buffer bay by.
	return config_for_bay(bay, configs) or {"applies_to": "buffer", "sizes": [], "floor_rows": [c for c in configs if c["applies_to"] == "floor"]}


def _geometry_values(
	length_mm, width_mm, height_mm, slot_gap_mm, back_margin_boxes, front_margin_boxes, top_clearance_mm, floor: bool = False
) -> dict:
	"""Validate the seven size inputs and turn them into the Warehouse fields to save --
	including the derived "40x6" label and the computed capacity, which are never typed in.

	Every one is required, zero included only where zero is meaningful (a gap, a margin or a
	clearance can be 0; a length, width or height cannot). A bay saved without them would have
	no capacity to compute, which is exactly the gap the old hand-entered number papered over."""
	if floor:
		# A floor bay has no stand, so no height, and its capacity comes from its floor area and configuration
		# (utils.floor_capacity), not from slots, margins or clearance. Those are kept at the usual values only so
		# the bay can be switched to a stand bay later. Zero counts as empty: an unset number field reads 0.
		height_mm = height_mm or 0
		slot_gap_mm = slot_gap_mm or DEFAULT_SLOT_GAP_MM
		back_margin_boxes = back_margin_boxes or DEFAULT_BACK_MARGIN_BOXES
		front_margin_boxes = front_margin_boxes or DEFAULT_FRONT_MARGIN_BOXES
		top_clearance_mm = top_clearance_mm or DEFAULT_TOP_CLEARANCE_MM
	given = {
		"lengthMm": length_mm,
		"widthMm": width_mm,
		"heightMm": height_mm,
		"slotGapMm": slot_gap_mm,
		"backMarginBoxes": back_margin_boxes,
		"frontMarginBoxes": front_margin_boxes,
		"topClearanceMm": top_clearance_mm,
	}
	missing = [GEOMETRY_FIELDS[key][1] for key, value in given.items() if value in (None, "")]
	if missing:
		frappe.throw(_("Required: {0}.").format(", ".join(missing)), frappe.ValidationError)

	try:
		length_mm, width_mm, height_mm, slot_gap_mm, top_clearance_mm = (
			float(v) for v in (length_mm, width_mm, height_mm, slot_gap_mm, top_clearance_mm)
		)
		back_margin_boxes, front_margin_boxes = int(back_margin_boxes), int(front_margin_boxes)
	except (TypeError, ValueError):
		frappe.throw(_("Bay sizes must be numbers (millimetres; margins in whole boxes)."), frappe.ValidationError)

	if floor:
		if min(length_mm, width_mm) <= 0 or height_mm < 0:
			frappe.throw(_("Bay length and width must be more than zero."), frappe.ValidationError)
	elif min(length_mm, width_mm, height_mm) <= 0:
		frappe.throw(_("Bay length, width and height must be more than zero."), frappe.ValidationError)
	if min(slot_gap_mm, top_clearance_mm, back_margin_boxes, front_margin_boxes) < 0:
		frappe.throw(_("Gap, margins and top clearance cannot be negative."), frappe.ValidationError)

	if floor:
		capacity = floor_capacity({"custom_length_mm": length_mm, "custom_width_mm": width_mm}, None, floor if isinstance(floor, dict) else None)
	else:
		capacity = compute_bay_capacity(length_mm, width_mm, slot_gap_mm, back_margin_boxes, front_margin_boxes)
	return {
		"custom_length_mm": length_mm,
		"custom_width_mm": width_mm,
		"custom_height_mm": height_mm,
		"custom_slot_gap_mm": slot_gap_mm,
		"custom_back_margin_boxes": back_margin_boxes,
		"custom_front_margin_boxes": front_margin_boxes,
		"custom_top_clearance_mm": top_clearance_mm,
		"custom_dimensions": bay_size_label(length_mm, width_mm),
		"custom_capacity_boxes": capacity["capacityBoxes"],
	}


def can_edit_bays() -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & BAY_EDIT_ROLES)


def _assert_can_manage_bays():
	if not can_edit_bays():
		frappe.throw(_("Only a System Manager can create or change bays."), frappe.PermissionError)


def _assert_valid_main_bay_link(linked_main_bay: str | None):
	"""BRD 1.9 -- a buffer bay's habitual main-bay destination must actually be a
	main bay, not any Warehouse (a group warehouse, or a damage/display bay)."""
	if not linked_main_bay:
		return
	bay_type = frappe.db.get_value("Warehouse", linked_main_bay, "custom_bay_type")
	if bay_type != "main":
		frappe.throw(_("{0} is not a main bay.").format(linked_main_bay), frappe.ValidationError)


def _resolve_main_bays(values) -> list[str]:
	"""Warehouse names for a list of main bays given as names or bay codes, in order, each checked to be a
	main bay. A buffer bay can serve several (BRD 1.9)."""
	names = []
	for value in values or []:
		name = value if frappe.db.exists("Warehouse", value) else frappe.db.get_value(
			"Warehouse", {"custom_bay_code": normalize_bay_code(value)}, "name"
		)
		if not name:
			frappe.throw(_("No bay found for {0}.").format(value), frappe.ValidationError)
		_assert_valid_main_bay_link(name)
		if name not in names:
			names.append(name)
	return names


@frappe.whitelist(methods=["GET"])
def list_bay_dimensions():
	"""Distinct `custom_dimensions` values already in use across real bays, for the
	Bay Master form's size picker -- BRD Part F.9 treats real bay sizes as a
	client-provided dependency, not a fixed list (see warehouse/setup.py's own
	custom_dimensions field, freed from a closed Select for exactly this reason),
	so the picker's options are whatever's actually been used so far, not a
	hardcoded set. Falls back to the original 4 example presets when nothing's
	been entered yet, so the picker isn't empty on a fresh site."""
	from dms_erp.warehouse.setup import BAY_DIMENSIONS

	values = frappe.get_all(
		"Warehouse",
		filters={"custom_bay_code": ["is", "set"], "custom_dimensions": ["is", "set"]},
		pluck="custom_dimensions",
		distinct=True,
	)
	return sorted(set(values)) or BAY_DIMENSIONS


@frappe.whitelist(methods=["GET"])
def list_bay_size_options():
	"""Dropdown options for each of the bay form's seven size fields: every value already
	saved on a real bay, plus a starting set so a fresh site's dropdowns aren't empty.

	This is how "save a value once, pick it on the next bay" works -- there is no separate
	list to maintain; typing a new value into the form and saving the bay is what adds it.
	Length/width/height start from the four example bay sizes in the BRD (in mm); gap, margins
	and clearance start from the values agreed with the client."""
	from dms_erp.warehouse.setup import BAY_DIMENSIONS

	seeds = {
		"lengthMm": {round(float(d.split("x")[0]) * MM_PER_FT, 1) for d in BAY_DIMENSIONS},
		"widthMm": {round(float(d.split("x")[1]) * MM_PER_FT, 1) for d in BAY_DIMENSIONS},
		"heightMm": set(),
		"slotGapMm": {DEFAULT_SLOT_GAP_MM},
		"backMarginBoxes": {DEFAULT_BACK_MARGIN_BOXES},
		"frontMarginBoxes": {DEFAULT_FRONT_MARGIN_BOXES},
		"topClearanceMm": {DEFAULT_TOP_CLEARANCE_MM},
	}
	options = {}
	for key, (fieldname, _label) in GEOMETRY_FIELDS.items():
		saved = frappe.get_all(
			"Warehouse",
			filters={"custom_bay_code": ["is", "set"], fieldname: ["is", "set"]},
			pluck=fieldname,
			distinct=True,
		)
		options[key] = sorted(seeds[key] | {v for v in saved if v is not None})
	return options


@frappe.whitelist(methods=["GET"])
def list_warehouse_groups(search: str | None = None):
	# The other half of "bays are ERPNext Warehouses" (see module docstring):
	# create_bay's parent_warehouse wants a group Warehouse's raw `name`, which
	# ERPNext autonames with a company-abbreviation suffix (e.g. "Pacific Main —
	# Morbi - PI") -- different from its clean warehouse_name, and nothing else
	# exposed that raw id. This is that lookup, kept minimal since a bay group
	# has nothing worth serializing beyond id/name (unlike a bay itself).
	#
	# search, no pagination: create_warehouse_group means this list can now grow
	# past the original two, but a physical-site directory stays small (dozens,
	# not the thousands a product/order list can reach) -- same shape as
	# dealer_api.list_dealers/supplier_api.list_suppliers, not the paginated
	# {items, total} list endpoints.
	filters = {"is_group": 1}
	if search:
		filters["warehouse_name"] = ["like", f"%{search}%"]
	rows = frappe.get_all("Warehouse", filters=filters, fields=["name", "warehouse_name"], order_by="warehouse_name asc")
	return [{"id": r.name, "name": r.warehouse_name} for r in rows]


def _lock_saved_sizes(doc):
	"""ERP Desk saves a bay directly, so the lock has to stand here too. Management may change a size from
	the form (it is logged below, as a Management change from the staff app is); anyone else is sent to
	the request button. `dms_size_change` marks _change_bay_sizes, which writes its own record."""
	if doc.is_new() or doc.flags.dms_size_change:
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	changed = {}
	for key in LOCKED_SIZES:
		fieldname = GEOMETRY_FIELDS[key][0]
		saved = flt(before.get(fieldname))
		if saved > 0 and abs(flt(doc.get(fieldname)) - saved) > SIZE_TOLERANCE_MM:
			changed[key] = flt(doc.get(fieldname))
	if not changed:
		return
	if not _is_owner():
		frappe.throw(
			_("A bay's length, width and height are locked. Use Request size change on the bay: the owner approves it before it takes effect."),
			frappe.PermissionError,
		)
	doc.flags.dms_size_audit = {"summary": _size_summary(changed, before), "sizes": changed}


def on_warehouse_update(doc, method=None):
	"""Writes the audit entry for a size changed straight from the Desk form by Management."""
	audit = doc.flags.dms_size_audit
	if not audit:
		return
	raise_approval_request(
		trigger_type="Bay Size Change",
		reason=f"Bay {doc.custom_bay_code}: {audit['summary']}. Changed in ERP Desk.",
		payload={"code": doc.custom_bay_code, "sizes": audit["sizes"]},
		reference_doctype="Warehouse",
		reference_name=doc.name,
		status="Approved",
		decided_by=frappe.session.user,
		decided_at=now_datetime(),
		decision_note="Auto-approved: raised by an already-authorized user.",
	)
	doc.flags.dms_size_audit = None


def _prepare_wall_bay(doc):
	"""A wall strip is between two bays of a series that has them (A and B), and holds the box limit on its
	configuration. It has no size of its own to lock or work a capacity from, so it skips the size handling."""
	from dms_erp.warehouse.bay_config import config_for_bay, load_configs

	config = config_for_bay(doc, load_configs())
	if not config:
		frappe.throw(_("Add a wall configuration in Bay Configuration before making a wall bay."), frappe.ValidationError)
	allowed = {s for s in re.split(r"[\s,]+", (config.get("series") or "").upper()) if s}
	if allowed and bay_series(doc.custom_bay_code) not in allowed:
		frappe.throw(
			_("A wall bay is only in the {0} series. {1} is not.").format(", ".join(sorted(allowed)), doc.custom_bay_code),
			frappe.ValidationError,
		)
	parent = doc.get("custom_wall_of")
	if not parent:
		frappe.throw(_("A wall bay belongs to one A or B bay. Choose it in Wall Bay Of."), frappe.ValidationError)
	main = frappe.db.get_value("Warehouse", parent, ["custom_bay_type", "custom_bay_code"], as_dict=True)
	if not main or main.custom_bay_type != "main":
		frappe.throw(_("{0} is not a main bay.").format(parent), frappe.ValidationError)
	if allowed and bay_series(main.custom_bay_code) not in allowed:
		frappe.throw(_("Only a bay in the {0} series has a wall bay.").format(", ".join(sorted(allowed))), frappe.ValidationError)
	if frappe.db.exists("Warehouse", {"custom_wall_of": parent, "name": ["!=", doc.name or ""]}):
		frappe.throw(_("{0} already has a wall bay.").format(main.custom_bay_code), frappe.ValidationError)
	doc.custom_capacity_boxes = int(config.get("wall_max_boxes") or 0)


def _reconcile_placement(doc):
	"""A main bay's Placement and a configuration picked on it must agree: a floor bay follows a floor row, a stand
	bay a stand row. Whichever was changed last wins: changing Placement drops a pick of the other kind, and changing
	the pick moves Placement to match it. Two that disagree on a new bay are refused rather than one silently
	winning."""
	if doc.get("custom_bay_type") != "main":
		return
	pick = doc.get("custom_bay_config")
	kind = frappe.db.get_value("Bay Configuration", pick, "applies_to") if pick else None
	said = doc.get("custom_bay_placement")
	if kind not in ("stand", "floor") or not said or said == kind:
		return
	if not doc.is_new() and doc.has_value_changed("custom_bay_placement"):
		doc.custom_bay_config = None
	elif not doc.is_new() and doc.has_value_changed("custom_bay_config"):
		doc.custom_bay_placement = kind
	else:
		frappe.throw(
			_("Placement is {0}, but the configuration {1} is for a {2} bay. Change one of them.").format(said, pick, kind),
			frappe.ValidationError,
		)


def _assert_desk_may_edit_bay(doc):
	"""The Desk half of BAY_EDIT_ROLES. DMS Warehouse and DMS Management hold create/write on Warehouse
	(so a Link's quick-create works), which would otherwise let them edit a bay from the form. Saves made by
	this module's own endpoints run with ignore_permissions after their own role check, and migrations and
	imports run as an administrator, so only a person's own Desk save is judged here."""
	if doc.flags.ignore_permissions or can_edit_bays():
		return
	if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_migrate or frappe.flags.in_import:
		return
	before = doc.get_doc_before_save()
	if before is not None and not any(
		doc.get(field.fieldname) != before.get(field.fieldname)
		for field in doc.meta.fields
		if field.fieldname.startswith("custom_") and field.fieldtype not in ("Table", "Section Break", "Column Break")
	):
		return
	frappe.throw(_("Only a System Manager can create or change bays."), frappe.PermissionError)


def on_warehouse_validate(doc, method=None):
	"""A bay is a Warehouse record, so ERP Desk saves it without passing through this module. These
	are the rules create_bay/update_bay apply, repeated at the one point every save goes through --
	above all, capacity is worked out from the sizes and never typed in."""
	if doc.is_group or not doc.get("custom_bay_code"):
		return
	_assert_desk_may_edit_bay(doc)
	doc.custom_bay_code = normalize_bay_code(doc.custom_bay_code)
	if doc.has_value_changed("custom_bay_code") and frappe.db.exists(
		"Warehouse", {"custom_bay_code": doc.custom_bay_code, "name": ["!=", doc.name or ""]}
	):
		frappe.throw(_("Bay {0} already exists.").format(doc.custom_bay_code), frappe.DuplicateEntryError)

	# A door bay, or a code ending in A (B6A), is a buffer bay. Only a bay still typed "main" (or untyped)
	# is promoted: a damage, insurance, display or blocked bay keeps the type someone chose for it. It is
	# only a default, applied when the bay is created or its code changes, so a type edited later sticks.
	if (
		doc.get("custom_bay_type") in (None, "", "main")
		and (doc.is_new() or doc.has_value_changed("custom_bay_code") or doc.has_value_changed("custom_is_door_bay"))
		and (doc.get("custom_is_door_bay") or is_buffer_code(doc.custom_bay_code))
	):
		doc.custom_bay_type = "buffer"
	if doc.get("custom_allowed_placement") and doc.custom_allowed_placement not in ALLOWED_PLACEMENTS:
		frappe.throw(_("Allowed placement must be one of: {0}.").format(", ".join(ALLOWED_PLACEMENTS)), frappe.ValidationError)

	# The single link of earlier versions moves into the table of main bays this buffer bay serves.
	if doc.get("custom_linked_main_bay"):
		if doc.custom_linked_main_bay not in [r.main_bay for r in doc.get("custom_linked_main_bays") or []]:
			doc.append("custom_linked_main_bays", {"main_bay": doc.custom_linked_main_bay})
		doc.custom_linked_main_bay = None
	linked = [row.main_bay for row in doc.get("custom_linked_main_bays") or []]
	if linked:
		if doc.get("custom_bay_type") != "buffer":
			frappe.throw(_("Only a buffer bay can have linked main bays."), frappe.ValidationError)
		if len(set(linked)) != len(linked):
			frappe.throw(_("A main bay is listed twice."), frappe.ValidationError)
		for main in linked:
			if main == doc.name:
				frappe.throw(_("A bay cannot be linked to itself."), frappe.ValidationError)
			_assert_valid_main_bay_link(main)
	if doc.get("custom_bay_type") == "blocked":
		doc.custom_bay_status = "blocked"
	if doc.get("custom_bay_type") == "wall":
		_prepare_wall_bay(doc)
		return

	_lock_saved_sizes(doc)
	sizes = [fieldname for fieldname, _label in GEOMETRY_FIELDS.values()]
	watched = [*sizes, "custom_capacity_boxes", "custom_dimensions"]
	_reconcile_placement(doc)
	# A bay made before sizes existed has none, and keeps the capacity it was given.
	floor = _floor_config(doc.get("custom_bay_code"), doc.get("custom_bay_type"), doc.get("custom_bay_config"), doc.get("custom_bay_placement"))
	if doc.get("custom_bay_type") == "main" and not doc.get("custom_bay_placement"):
		# Said out loud so the form and the lists show it: C and D come out floor, the rest stand.
		doc.custom_bay_placement = "floor" if floor else "stand"
	complete = all(flt(doc.get(f)) > 0 for f in ("custom_length_mm", "custom_width_mm", *(() if floor else ("custom_height_mm",))))
	if complete and any(doc.has_value_changed(f) for f in watched + ["custom_bay_config", "custom_bay_placement"]):
		doc.update(_geometry_values(*[doc.get(f) or 0 for f in sizes], floor=floor))


@frappe.whitelist(methods=["POST"])
def create_wall_bays():
	"""One wall bay (A1W for A1) for every active main bay in the series the wall configuration names, that
	does not have one yet. An explicit action and not a patch: it makes a warehouse per bay, which a site
	should choose to do, not have done to it by a migrate. Safe to run again."""
	_assert_can_manage_bays()

	config = next((c for c in load_configs() if c["applies_to"] == "wall"), None)
	if not config:
		frappe.throw(_("Add a wall configuration in Bay Configuration first."), frappe.ValidationError)
	series = {s for s in re.split(r"[\s,]+", (config.get("series") or "").upper()) if s}
	have = set(frappe.get_all("Warehouse", filters={"custom_wall_of": ["is", "set"]}, pluck="custom_wall_of"))
	created = []
	for main in frappe.get_all(
		"Warehouse",
		filters={"custom_bay_type": "main", "custom_bay_status": "active", "is_group": 0, "custom_bay_code": ["!=", ""]},
		fields=["name", "custom_bay_code", "parent_warehouse", "custom_zone", "custom_row"],
		order_by="custom_bay_code asc",
	):
		code = f"{main.custom_bay_code}W"
		if main.name in have or bay_series(main.custom_bay_code) not in series or frappe.db.exists("Warehouse", {"custom_bay_code": code}):
			continue
		frappe.get_doc(
			{
				"doctype": "Warehouse",
				"warehouse_name": f"Wall Bay {code}",
				"company": default_company(),
				"parent_warehouse": main.parent_warehouse,
				"is_group": 0,
				"custom_bay_code": code,
				"custom_bay_type": "wall",
				"custom_bay_status": "active",
				"custom_wall_of": main.name,
				"custom_zone": main.custom_zone,
				"custom_row": main.custom_row,
			}
		).insert(ignore_permissions=True)
		created.append(code)
	return {"created": created, "count": len(created)}


@frappe.whitelist(methods=["POST"])
def create_warehouse_group(name: str):
	# The two physical warehouses (warehouse/setup.py's PHYSICAL_WAREHOUSES) are
	# only the initial seed, not a hard limit -- a new physical site is created
	# through here, the same way a bay is created through create_bay, and its
	# `parent_warehouse` (none, since a group warehouse sits at the root) is why
	# it needs no such param itself.
	_assert_can_manage_bays()

	if frappe.db.exists("Warehouse", {"warehouse_name": name, "company": default_company()}):
		frappe.throw(_("A warehouse named {0} already exists.").format(name), frappe.DuplicateEntryError)

	group = frappe.get_doc(
		{
			"doctype": "Warehouse",
			"warehouse_name": name,
			"company": default_company(),
			"is_group": 1,
		}
	)
	group.insert(ignore_permissions=True)
	return {"id": group.name, "name": group.warehouse_name}


def _bay_filters(
	search: str | None, bay_type: str | None = None, status: str | None = None, parent_warehouse: str | None = None
) -> dict:
	filters = {"is_group": 0}
	# search's LIKE pattern already can't match an empty string, so it doubles as
	# the "has a real bay code" exclusion the no-search case needs explicitly.
	filters["custom_bay_code"] = ["like", f"%{search}%"] if search else ["!=", ""]
	if bay_type:
		filters["custom_bay_type"] = bay_type
	if status:
		filters["custom_bay_status"] = status
	if parent_warehouse:
		filters["parent_warehouse"] = parent_warehouse
	return filters


def list_all_bays(
	search: str | None = None, bay_type: str | None = None, status: str | None = None, parent_warehouse: str | None = None
) -> list[dict]:
	"""Unpaginated -- for internal callers (reports, dashboard) that need the full
	result set, not a page of it. list_bays (the whitelisted endpoint) is the
	paginated one."""
	filters = _bay_filters(search, bay_type, status, parent_warehouse)
	names = frappe.get_all("Warehouse", filters=filters, pluck="name")
	return [serialize_bay(frappe.get_doc("Warehouse", name)) for name in names]


@frappe.whitelist(methods=["GET"])
def list_bays(
	search: str | None = None,
	bay_type: str | None = None,
	status: str | None = None,
	parent_warehouse: str | None = None,
	limit: int = 20,
	offset: int = 0,
	item: str | None = None,
):
	"""`item` makes each bay's capacity and free boxes those for that item's tile width and box
	thickness, so a screen choosing where to put stock sees real room, not the reference item's."""
	limit, offset = clamp(limit, offset)
	filters = _bay_filters(search, bay_type, status, parent_warehouse)
	total = frappe.db.count("Warehouse", filters=filters)
	names = frappe.get_all(
		"Warehouse", filters=filters, pluck="name", order_by="custom_bay_code asc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [serialize_bay(frappe.get_doc("Warehouse", name), item) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_bay_detail(code: str):
	return serialize_bay(get_bay(code))


@frappe.whitelist(methods=["POST"])
def create_bay(
	code: str,
	bay_type: str,
	parent_warehouse: str,
	zone: str,
	row: str,
	length_mm: float,
	width_mm: float,
	height_mm: float | None,
	slot_gap_mm: float | None,
	back_margin_boxes: int | None,
	front_margin_boxes: int | None,
	top_clearance_mm: float | None,
	suitable_categories: list[str] | str | None = None,
	status: str = "active",
	linked_main_bay: str | None = None,
	units: dict | str | None = None,
	is_door_bay: int | bool = 0,
	takes_small_lots: int | bool = 0,
	allowed_placement: str = "both",
	linked_main_bays: list[str] | str | None = None,
	bay_config: str | None = None,
	wall_of: str | None = None,
	placement: str | None = None,
):
	"""`units` is which unit each size was entered in ({"length": "ft", "width": "ft", "height": "ft",
	"slotGap": "mm", "topClearance": "mm"}, any subset). Display only: the sizes above are always
	millimetres, and a missing unit takes its default (see warehouse/units.py)."""
	_assert_can_manage_bays()

	code = normalize_bay_code(code)
	if frappe.db.exists("Warehouse", {"custom_bay_code": code}):
		frappe.throw(_("Bay {0} already exists.").format(code), frappe.DuplicateEntryError)
	# A blank warehouse means "the one this series belongs in" (A, B in 256/6; C, D in 256/7).
	parent_warehouse = parent_warehouse or default_parent_warehouse(code)
	if not parent_warehouse:
		frappe.throw(_("Choose a warehouse for {0}: its series has no default.").format(code), frappe.ValidationError)
	if isinstance(linked_main_bays, str):
		linked_main_bays = frappe.parse_json(linked_main_bays)
	# `linked_main_bay` is the older single-link argument; both end up in the one list.
	linked = _resolve_main_bays([*(linked_main_bays or []), *([linked_main_bay] if linked_main_bay else [])])
	if isinstance(suitable_categories, str):
		suitable_categories = frappe.parse_json(suitable_categories)
	# A wall strip has no size of its own: it holds the box limit on its configuration.
	geometry = (
		{}
		if bay_type == "wall"
		else _geometry_values(
			length_mm, width_mm, height_mm, slot_gap_mm, back_margin_boxes, front_margin_boxes, top_clearance_mm, floor=_floor_config(code, bay_type, bay_config, placement)
		)
	)
	unit_values = unit_field_values(clean_units(frappe.parse_json(units) if isinstance(units, str) else units))

	bay = frappe.get_doc(
		{
			"doctype": "Warehouse",
			"warehouse_name": f"{bay_type.title()} Bay {code}",
			"company": default_company(),
			"parent_warehouse": parent_warehouse,
			"is_group": 0,
			"custom_bay_code": code,
			"custom_bay_type": bay_type,
			**geometry,
			**unit_values,
			"custom_zone": zone,
			"custom_row": row,
			"custom_bay_status": "blocked" if bay_type == "blocked" else status,
			"custom_suitable_categories": ", ".join(suitable_categories or []),
			"custom_is_door_bay": 1 if frappe.parse_json(is_door_bay) else 0,
			"custom_takes_small_lots": 1 if frappe.parse_json(takes_small_lots) else 0,
			"custom_allowed_placement": allowed_placement or "both",
			"custom_bay_config": bay_config or None,
			"custom_bay_placement": placement or None,
			"custom_wall_of": wall_of or None,
			"custom_linked_main_bays": [{"main_bay": name} for name in linked],
		}
	)
	bay.insert(ignore_permissions=True)
	return serialize_bay(bay)


@frappe.whitelist(methods=["POST"])
def create_bay_grid(
	prefix: str,
	count: int,
	start_at: int,
	bay_type: str,
	parent_warehouse: str,
	zone: str,
	length_mm: float,
	width_mm: float,
	height_mm: float | None = None,
	slot_gap_mm: float | None = None,
	back_margin_boxes: int | None = None,
	front_margin_boxes: int | None = None,
	top_clearance_mm: float | None = None,
	categories: list[str] | str | None = None,
	units: dict | str | None = None,
	placement: str | None = None,
):
	"""A floor or buffer bay needs only length and width; the rest may be left out."""
	_assert_can_manage_bays()
	categories = frappe.parse_json(categories) if isinstance(categories, str) else categories

	created = 0
	for i in range(int(count)):
		n = str(int(start_at) + i).zfill(2)
		code = f"{prefix}-{n}"
		if frappe.db.exists("Warehouse", {"custom_bay_code": code}):
			continue
		create_bay(
			code=code,
			bay_type=bay_type,
			parent_warehouse=parent_warehouse,
			zone=zone,
			row=f"Row-{i + 1}",
			length_mm=length_mm,
			width_mm=width_mm,
			height_mm=height_mm,
			slot_gap_mm=slot_gap_mm,
			back_margin_boxes=back_margin_boxes,
			front_margin_boxes=front_margin_boxes,
			top_clearance_mm=top_clearance_mm,
			suitable_categories=categories,
			units=units,
			placement=placement,
		)
		created += 1
	return {"created": created}


# The pillars are fixed in the ground, so a bay's length, width and height almost never change. Once saved
# they only change through an approval (see _change_bay_sizes), so a typo or a "let me just try" cannot move
# the capacity of a whole bay. The gap, margins and clearance are ordinary settings and are not locked.
LOCKED_SIZES = ("lengthMm", "widthMm", "heightMm")
SIZE_TOLERANCE_MM = 0.5  # a size re-sent after a feet <-> mm conversion is not a change


def _is_owner() -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & DECIDE_ROLES)


def _size_summary(changes: dict, bay) -> str:
	return ", ".join(
		f"{GEOMETRY_FIELDS[key][1].lower()} {flt(bay.get(GEOMETRY_FIELDS[key][0])):g} to {flt(value):g} mm" for key, value in changes.items()
	)


def _locked_size_changes(bay, patch: dict) -> dict:
	"""The length/width/height in `patch` that really differ from what the bay has saved. A bay that has no
	size yet (made before sizes existed) is not changed by being given one, so it is not locked."""
	changes = {}
	for key in LOCKED_SIZES:
		fieldname = GEOMETRY_FIELDS[key][0]
		saved = flt(bay.get(fieldname))
		if saved > 0 and patch.get(key) not in (None, "") and abs(flt(patch[key]) - saved) > SIZE_TOLERANCE_MM:
			changes[key] = flt(patch[key])
	return changes


def _change_bay_sizes(code: str, sizes: dict) -> dict:
	"""The change itself, with no permission check: what an approved Bay Size Change replays, and what a
	Management change runs straight away. Capacity is worked out again from the full set of sizes."""
	bay = get_bay(code)
	merged = {key: sizes[key] if key in sizes else bay.get(fieldname) for key, (fieldname, _label) in GEOMETRY_FIELDS.items()}
	floor = _floor_config(bay.get("custom_bay_code"), bay.get("custom_bay_type"), bay.get("custom_bay_config"), bay.get("custom_bay_placement"))
	for fieldname, value in _geometry_values(*merged.values(), floor=floor).items():
		bay.set(fieldname, value)
	bay.flags.dms_size_change = True
	bay.save(ignore_permissions=True)
	return serialize_bay(bay)


@frappe.whitelist(methods=["POST", "PUT"])
def update_bay(code: str, patch: dict, reason: str | None = None):
	"""`reason` is needed when the patch changes a saved length, width or height by someone who is not
	Management: the change then waits as a Bay Size Change approval and the bay keeps its sizes. The rest of
	the patch saves at once either way."""
	_assert_can_manage_bays()

	# `dimensions` and `capacityBoxes` are deliberately not patchable any more: both are
	# derived from the size fields (see _geometry_values), so accepting them would let a
	# client store a label or capacity that disagrees with the real bay size.
	field_map = {
		"name": "warehouse_name",
		"type": "custom_bay_type",
		"status": "custom_bay_status",
		"zone": "custom_zone",
		"row": "custom_row",
		"warehouse": "parent_warehouse",
		"isDoorBay": "custom_is_door_bay",
		"takesSmallLots": "custom_takes_small_lots",
		"allowedPlacement": "custom_allowed_placement",
		"bayConfig": "custom_bay_config",
		"placement": "custom_bay_placement",
	}

	# `linkedMainBay` (one) is the older key; `linkedMainBays` (a list of bay ids or codes) replaces the
	# whole list. Either way the validate hook re-checks that the bay is a buffer and each link a main.
	links = None
	if "linkedMainBays" in patch:
		links = _resolve_main_bays(frappe.parse_json(patch["linkedMainBays"]) if isinstance(patch["linkedMainBays"], str) else patch["linkedMainBays"])
	elif "linkedMainBay" in patch:
		links = _resolve_main_bays([patch["linkedMainBay"]] if patch["linkedMainBay"] else [])

	bay = get_bay(code)
	locked = _locked_size_changes(bay, patch)
	if locked and not _is_owner() and not (reason or "").strip():
		frappe.throw(_("Say why the bay's {0} is changing. The owner approves it before it takes effect.").format(
			", ".join(GEOMETRY_FIELDS[k][1].lower() for k in locked)), frappe.ValidationError)
	# What is saved now is the patch without the locked sizes; they follow through the approval.
	patch = {key: value for key, value in patch.items() if key not in locked}
	if links is not None:
		bay.set("custom_linked_main_bays", [{"main_bay": name} for name in links])
	if "units" in patch:
		# What each size is shown in; changes nothing about the bay itself. Kept as stored for any unit not named.
		given = frappe.parse_json(patch["units"]) if isinstance(patch["units"], str) else patch["units"]
		for fieldname, unit in unit_field_values(clean_units(given, units_of(bay))).items():
			bay.set(fieldname, unit)
	if any(key in patch for key in GEOMETRY_FIELDS):
		# Re-validate and recompute from the full set (what's stored, overlaid by what's
		# patched) so changing one size can't leave capacity worked out from the old ones.
		merged = {
			key: patch[key] if key in patch else bay.get(fieldname) for key, (fieldname, _label) in GEOMETRY_FIELDS.items()
		}
		floor = _floor_config(
			bay.get("custom_bay_code"),
			patch.get("type", bay.get("custom_bay_type")),
			patch["bayConfig"] if "bayConfig" in patch else bay.get("custom_bay_config"),
			patch["placement"] if "placement" in patch else bay.get("custom_bay_placement"),
		)
		for fieldname, value in _geometry_values(*merged.values(), floor=floor).items():
			bay.set(fieldname, value)
	for key, value in patch.items():
		if key == "suitableCategories":
			bay.custom_suitable_categories = ", ".join(value or [])
			continue
		fieldname = field_map.get(key)
		if fieldname:
			bay.set(fieldname, value)
	bay.save(ignore_permissions=True)
	if not locked:
		return serialize_bay(bay)

	result = gate_authorized_action(
		trigger_type="Bay Size Change",
		reference_doctype="Warehouse",
		reference_name=bay.name,
		reason=f"Bay {bay.custom_bay_code}: {_size_summary(locked, bay)}. {(reason or '').strip()}".strip(),
		action_fn=_change_bay_sizes,
		action_kwargs={"code": bay.custom_bay_code, "sizes": locked},
	)
	if result.get("approvalRequired"):
		return {**result, "bay": serialize_bay(get_bay(code))}
	return result


@frappe.whitelist(methods=["POST", "DELETE"])
def delete_bay(code: str):
	_assert_can_manage_bays()
	bay = get_bay(code)
	# frappe.delete_doc already refuses a Warehouse with existing stock/ledger
	# entries (LinkExistsError) — no need to duplicate that check here.
	frappe.delete_doc("Warehouse", bay.name, ignore_permissions=True)
	return {"success": True}
