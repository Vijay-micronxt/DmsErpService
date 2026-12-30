"""Idempotent install/migrate-time setup for the warehouse module.

Per the architecture decision, bays are ERPNext Warehouses (nested under a physical
warehouse), not a custom stock model — so Bin/Stock Ledger Entry stay the single
source of truth for on-hand quantities everywhere in this module. Only the
attributes ERPNext's Warehouse doctype has no equivalent for (bay type, dimensions,
capacity, suitable categories, zone/row, a 3-state bay status) become Custom
Fields, mirroring how catalog/setup.py extended Item in Phase 2.

Stock Entry (native, used for Phase 3 transfers) similarly only gets custom fields
for the handful of Pacific-specific attributes (transfer type/reason, damage type,
claim ref) it has no native equivalent for.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from dms_erp.catalog.setup import ITEM_GROUPS
from dms_erp.warehouse.bay_config import create_default_bay_configs

# Matches pacific-tileflow's warehouses[] in bay-master.ts -- the starting set, not
# a hard limit. A site isn't restricted to these two: bay_api.create_warehouse_group
# creates further physical warehouses at runtime, the same way create_bay creates a
# bay under one.
# The first two are the client's real buildings (every A and B bay is in 256/6, every C and D bay in 256/7:
# see utils.SERIES_WAREHOUSE). The other two are the earlier placeholders, kept so existing sites keep working.
PHYSICAL_WAREHOUSES = ["Godown No 256/6 Kalkere", "Godown No 256/7 Kalkere", "Pacific Main — Morbi", "Pacific Buffer — Wankaner"]

BAY_TYPES = ["main", "buffer", "wall", "damage", "insurance_claim", "display", "blocked"]
ALLOWED_PLACEMENTS = ["vertical", "horizontal", "both"]
BAY_DIMENSIONS = ["36x6", "36x8", "32x6", "32x8"]
BAY_STATUSES = ["active", "blocked", "reserved"]

TRANSFER_TYPES = [
	"Main→Buffer",
	"Buffer→Main",
	"Main→Damage",
	"Damage→Insurance Claim",
	"Display→Main",
	"Warehouse→Dealer Display",
]
TRANSFER_REASONS = ["Reallocation", "Damage Identified", "Insurance Claim", "Display Setup", "Consolidation", "Other"]

CUSTOM_FIELDS = {
	"Warehouse": [
		{
			"fieldname": "dms_bay_section",
			"fieldtype": "Section Break",
			"label": "DMS Bay Attributes",
			"insert_after": "warehouse_type",
		},
		{"fieldname": "custom_bay_code", "fieldtype": "Data", "label": "Bay Code", "unique": 1, "insert_after": "dms_bay_section"},
		{"fieldname": "custom_bay_type", "fieldtype": "Select", "label": "Bay Type", "options": "\n".join(BAY_TYPES), "insert_after": "custom_bay_code"},
		{"fieldname": "custom_wall_of", "fieldtype": "Link", "options": "Warehouse", "label": "Wall Bay Of", "depends_on": "eval:doc.custom_bay_type=='wall'", "description": "The A or B bay this wall space belongs to.", "insert_after": "custom_bay_type"},
		{"fieldname": "custom_bay_config", "fieldtype": "Link", "options": "Bay Configuration", "label": "Bay Configuration", "description": "Left empty, a main bay uses the configuration for its height.", "insert_after": "custom_bay_type"},
		{"fieldname": "custom_bay_placement", "fieldtype": "Select", "label": "Placement", "options": "\nstand\nfloor", "depends_on": "eval:doc.custom_bay_type=='main'", "description": "Floor: no stand, so no height or margins; its size comes from its Bay Configuration. Left empty, C and D bays are floor bays and the rest stand bays.", "insert_after": "custom_bay_type"},
		{"fieldname": "custom_bay_status", "fieldtype": "Select", "label": "Bay Status", "options": "\n".join(BAY_STATUSES), "default": "active", "insert_after": "custom_bay_type"},
		{"fieldname": "dms_bay_column_break", "fieldtype": "Column Break", "insert_after": "custom_bay_status"},
		{
			"fieldname": "custom_dimensions",
			"fieldtype": "Data",
			"label": "Dimensions",
			"insert_after": "dms_bay_column_break",
		},
		{
			"fieldname": "custom_capacity_boxes",
			"fieldtype": "Int",
			"label": "Capacity (Boxes)",
			"read_only": 1,
			"description": "Worked out from the bay's size fields; not typed in.",
			"insert_after": "custom_dimensions",
		},
		{"fieldname": "custom_length_mm", "fieldtype": "Float", "label": "Bay Length (mm)", "insert_after": "custom_capacity_boxes"},
		{"fieldname": "custom_width_mm", "fieldtype": "Float", "label": "Bay Width (mm)", "description": "Depth from the outer edge to the wall.", "insert_after": "custom_length_mm"},
		{"fieldname": "custom_height_mm", "depends_on": "eval:doc.custom_bay_placement!='floor' && doc.custom_bay_type!='buffer'", "fieldtype": "Float", "label": "Bay Height (mm)", "insert_after": "custom_width_mm"},
		{"fieldname": "custom_slot_gap_mm", "depends_on": "eval:doc.custom_bay_placement!='floor' && doc.custom_bay_type!='buffer'", "fieldtype": "Float", "label": "Gap Between Slots (mm)", "description": "Between slots only, not at the ends of the bay.", "insert_after": "custom_height_mm"},
		{"fieldname": "custom_back_margin_boxes", "depends_on": "eval:doc.custom_bay_placement!='floor' && doc.custom_bay_type!='buffer'", "fieldtype": "Int", "label": "Upper Stack Back Margin (boxes)", "insert_after": "custom_slot_gap_mm"},
		{"fieldname": "custom_front_margin_boxes", "depends_on": "eval:doc.custom_bay_placement!='floor' && doc.custom_bay_type!='buffer'", "fieldtype": "Int", "label": "Upper Stack Front Margin (boxes)", "insert_after": "custom_back_margin_boxes"},
		{"fieldname": "custom_top_clearance_mm", "depends_on": "eval:doc.custom_bay_placement!='floor' && doc.custom_bay_type!='buffer'", "fieldtype": "Float", "label": "Top Clearance (mm)", "insert_after": "custom_front_margin_boxes"},
		# Which unit each size above was entered in, so the bay opens in the units its owner used. The sizes
		# themselves are always millimetres (see warehouse/units.py): changing one of these changes only how
		# the number is shown, never the bay.
		{
			"fieldname": "custom_length_unit",
			"fieldtype": "Select",
			"label": "Length Shown In",
			"options": "mm\ncm\nm\ninch\nft",
			"default": "ft",
			"insert_after": "custom_top_clearance_mm",
		},
		{"fieldname": "custom_width_unit", "fieldtype": "Select", "label": "Width Shown In", "options": "mm\ncm\nm\ninch\nft", "default": "ft", "insert_after": "custom_length_unit"},
		{"fieldname": "custom_height_unit", "fieldtype": "Select", "label": "Height Shown In", "options": "mm\ncm\nm\ninch\nft", "default": "ft", "insert_after": "custom_width_unit"},
		{"fieldname": "custom_slot_gap_unit", "fieldtype": "Select", "label": "Slot Gap Shown In", "options": "mm\ncm\nm\ninch\nft", "default": "mm", "insert_after": "custom_height_unit"},
		{"fieldname": "custom_top_clearance_unit", "fieldtype": "Select", "label": "Top Clearance Shown In", "options": "mm\ncm\nm\ninch\nft", "default": "mm", "insert_after": "custom_slot_gap_unit"},
		{"fieldname": "custom_zone", "fieldtype": "Data", "label": "Zone", "insert_after": "custom_top_clearance_unit"},
		{"fieldname": "custom_row", "fieldtype": "Data", "label": "Row", "insert_after": "custom_zone"},
		{
			"fieldname": "custom_suitable_categories",
			"fieldtype": "Small Text",
			"label": "Suitable Categories",
			"description": "Comma-separated Item Group names. Empty means any category.",
			"insert_after": "custom_row",
		},
		{
			"fieldname": "custom_linked_main_bay",
			"fieldtype": "Link",
			"options": "Warehouse",
			"label": "Linked Main Bay (old)",
			"description": "Old field; use the Linked Main Bays table below.",
			"hidden": 1,
			"insert_after": "custom_suitable_categories",
		},
		{
			"fieldname": "custom_is_door_bay",
			"fieldtype": "Check",
			"depends_on": "eval:doc.custom_bay_type=='buffer'",
			"label": "Door Bay",
			"description": "Door bays are buffer bays.",
			"insert_after": "custom_linked_main_bay",
		},
		{
			"fieldname": "custom_takes_small_lots",
			"fieldtype": "Check",
			"depends_on": "eval:doc.custom_bay_type=='buffer'",
			"label": "Takes Small Lots",
			"description": "Small lots are offered to these bays first.",
			"insert_after": "custom_is_door_bay",
		},
		{
			"fieldname": "custom_allowed_placement",
			"fieldtype": "Select",
			"label": "Allowed Placement",
			"options": "\n".join(ALLOWED_PLACEMENTS),
			"default": "both",
			"insert_after": "custom_takes_small_lots",
		},
		{
			"fieldname": "custom_linked_main_bays",
			"fieldtype": "Table",
			"options": "Linked Main Bay",
			"label": "Linked Main Bays",
			"description": "For a buffer bay: the main bays it serves.",
			"depends_on": "eval:doc.custom_bay_type=='buffer'",
			"insert_after": "custom_allowed_placement",
		},
	],
	"Stock Entry": [
		{
			"fieldname": "dms_transfer_section",
			"fieldtype": "Section Break",
			"label": "DMS Bay Transfer",
			"insert_after": "purpose",
			"depends_on": "eval:doc.purpose=='Material Transfer'",
		},
		{"fieldname": "custom_transfer_type", "fieldtype": "Select", "label": "Transfer Type", "options": "\n".join(TRANSFER_TYPES), "insert_after": "dms_transfer_section"},
		{"fieldname": "custom_transfer_reason", "fieldtype": "Select", "label": "Transfer Reason", "options": "\n".join(TRANSFER_REASONS), "insert_after": "custom_transfer_type"},
		{"fieldname": "dms_transfer_column_break", "fieldtype": "Column Break", "insert_after": "custom_transfer_reason"},
		{"fieldname": "custom_damage_type", "fieldtype": "Data", "label": "Damage Type", "insert_after": "dms_transfer_column_break"},
		{"fieldname": "custom_claim_ref", "fieldtype": "Data", "label": "Claim Reference", "insert_after": "custom_damage_type"},
		{"fieldname": "custom_remarks", "fieldtype": "Small Text", "label": "Remarks", "insert_after": "custom_claim_ref"},
	],
	"Batch": [
		{
			"fieldname": "custom_batch_weight_kg",
			"fieldtype": "Float",
			"label": "Weight per Box (Kg)",
			"description": "Can differ from the item's standard weight; defaults to it.",
			"insert_after": "item",
		},
	],
}


# Where a Proforma pulled from Tally keeps who it is. The migration added these to the other documents it loaded but not to
# Sales Order, and without the voucher id every pull would make the order again. no_copy: a Delivery Note or invoice made
# from the order is a different voucher in Tally, and carrying the Proforma's id would hide that one from the pull.
_TALLY_FIELD = {"read_only": 1, "no_copy": 1, "print_hide": 1}
TALLY_ORDER_FIELDS = {
	"Sales Order": [
		{"fieldname": "tally_section", "label": "Tally", "fieldtype": "Section Break", "insert_after": "amended_from", "collapsible": 1},
		{"fieldname": "tally_voucher_type", "label": "Tally Voucher Type", "fieldtype": "Data", "insert_after": "tally_section", **_TALLY_FIELD},
		{"fieldname": "tally_voucher_no", "label": "Tally Voucher No", "fieldtype": "Data", "insert_after": "tally_voucher_type", "in_standard_filter": 1, **_TALLY_FIELD},
		{"fieldname": "tally_reference", "label": "Tally Reference", "fieldtype": "Data", "insert_after": "tally_voucher_no", **_TALLY_FIELD},
		{"fieldname": "tally_guid", "label": "Tally Voucher Id", "fieldtype": "Data", "insert_after": "tally_reference", "search_index": 1, **_TALLY_FIELD},
	]
}


def setup_warehouse():
	create_physical_warehouses()
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
	create_custom_fields(TALLY_ORDER_FIELDS, ignore_validate=True)
	create_default_bay_configs()
	ensure_items_are_batch_tracked()


def create_physical_warehouses():
	company = frappe.defaults.get_global_default("company")
	if not company:
		frappe.log_error(
			title="dms_erp: warehouse setup skipped",
			message="No default Company is configured yet — skipping physical warehouse creation. "
			"Run dms_erp.warehouse.setup.setup_warehouse() again once a Company exists.",
		)
		return

	for name in PHYSICAL_WAREHOUSES:
		if frappe.db.exists("Warehouse", {"warehouse_name": name, "company": company}):
			continue
		frappe.get_doc(
			{
				"doctype": "Warehouse",
				"warehouse_name": name,
				"company": company,
				"is_group": 1,
			}
		).insert(ignore_permissions=True)


def ensure_items_are_batch_tracked():
	"""Every product Pacific sells is batch-tracked (BayLot always carries a batch
	number) — a correction discovered while building Phase 3 on top of Phase 2's
	Item Master. Only touches items in the Pacific-seeded Item Groups so it can't
	silently flip batch-tracking on for unrelated items on an existing site."""
	items = frappe.get_all("Item", filters={"item_group": ["in", ITEM_GROUPS], "has_batch_no": 0}, pluck="name")
	for item in items:
		frappe.db.set_value("Item", item, "has_batch_no", 1)
