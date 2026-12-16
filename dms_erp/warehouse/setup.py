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

BAY_TYPES = ["main", "buffer", "damage", "insurance_claim", "display", "blocked"]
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
		{"fieldname": "custom_bay_config", "fieldtype": "Link", "options": "Bay Configuration", "label": "Bay Configuration", "description": "Which tile sizes this bay takes. Left empty, a main bay uses the configuration for its height and a buffer bay the buffer one.", "insert_after": "custom_bay_type"},
		{"fieldname": "custom_bay_status", "fieldtype": "Select", "label": "Bay Status", "options": "\n".join(BAY_STATUSES), "default": "active", "insert_after": "custom_bay_type"},
		{"fieldname": "dms_bay_column_break", "fieldtype": "Column Break", "insert_after": "custom_bay_status"},
		{
			"fieldname": "custom_dimensions",
			"fieldtype": "Data",
			"label": "Dimensions",
			"description": "The bay size as free text, for example 36x8 ft.",
			"insert_after": "dms_bay_column_break",
		},
		{
			"fieldname": "custom_capacity_boxes",
			"fieldtype": "Int",
			"label": "Capacity (Boxes)",
			"read_only": 1,
			"description": "Computed from the bay's size fields below by warehouse.utils.compute_bay_capacity -- never typed in (the old hand-entered figure is gone). Bays created before the size fields existed keep the figure they were saved with until their size is entered.",
			"insert_after": "custom_dimensions",
		},
		{"fieldname": "custom_length_mm", "fieldtype": "Float", "label": "Bay Length (mm)", "insert_after": "custom_capacity_boxes"},
		{"fieldname": "custom_width_mm", "fieldtype": "Float", "label": "Bay Width (mm)", "description": "Depth from the outer edge to the wall -- the 6 in a 40 x 6 ft bay.", "insert_after": "custom_length_mm"},
		{"fieldname": "custom_height_mm", "fieldtype": "Float", "label": "Bay Height (mm)", "insert_after": "custom_width_mm"},
		{"fieldname": "custom_slot_gap_mm", "fieldtype": "Float", "label": "Gap Between Slots (mm)", "description": "Between slots only, never at the two ends of the bay.", "insert_after": "custom_height_mm"},
		{"fieldname": "custom_back_margin_boxes", "fieldtype": "Int", "label": "Upper Stack Back Margin (boxes)", "insert_after": "custom_slot_gap_mm"},
		{"fieldname": "custom_front_margin_boxes", "fieldtype": "Int", "label": "Upper Stack Front Margin (boxes)", "insert_after": "custom_back_margin_boxes"},
		{"fieldname": "custom_top_clearance_mm", "fieldtype": "Float", "label": "Top Clearance (mm)", "insert_after": "custom_front_margin_boxes"},
		# Which unit each size above was entered in, so the bay opens in the units its owner used. The sizes
		# themselves are always millimetres (see warehouse/units.py): changing one of these changes only how
		# the number is shown, never the bay.
		{
			"fieldname": "custom_length_unit",
			"fieldtype": "Select",
			"label": "Length Shown In",
			"options": "mm\ncm\nm\ninch\nft",
			"default": "ft",
			"description": "Display only: the unit the bay length was entered in. The size is stored in millimetres.",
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
			"description": "Comma-separated Item Group names this bay is designated for. Empty = any category.",
			"insert_after": "custom_row",
		},
		{
			"fieldname": "custom_linked_main_bay",
			"fieldtype": "Link",
			"options": "Warehouse",
			"label": "Linked Main Bay (old)",
			"description": "Replaced by the Linked Main Bays table below; any value left here is moved into the table the next time the bay is saved.",
			"hidden": 1,
			"insert_after": "custom_suitable_categories",
		},
		{
			"fieldname": "custom_is_door_bay",
			"fieldtype": "Check",
			"depends_on": "eval:doc.custom_bay_type=='buffer'",
			"label": "Door Bay",
			"description": "A bay at a door. Door bays are buffer bays, as are bays whose code ends in A (B6A, C10A).",
			"insert_after": "custom_linked_main_bay",
		},
		{
			"fieldname": "custom_takes_small_lots",
			"fieldtype": "Check",
			"depends_on": "eval:doc.custom_bay_type=='buffer'",
			"label": "Takes Small Lots",
			"description": "Small lots (see DMS Warehouse Settings) are offered to these bays first, then to buffer bays.",
			"insert_after": "custom_is_door_bay",
		},
		{
			"fieldname": "custom_allowed_placement",
			"fieldtype": "Select",
			"label": "Allowed Placement",
			"options": "\n".join(ALLOWED_PLACEMENTS),
			"default": "both",
			"description": "How boxes may be laid in this bay: standing, flat, or either. Recorded now; the flat-storage rules act on it later.",
			"insert_after": "custom_takes_small_lots",
		},
		{
			"fieldname": "custom_linked_main_bays",
			"fieldtype": "Table",
			"options": "Linked Main Bay",
			"label": "Linked Main Bays",
			"description": "For a buffer bay: the main bays it serves. A lot too big for one of them overflows here. A main bay's nearest buffer is worked out from these lists.",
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
			"description": "This batch's actual weight per box, which can differ from the item's standard weight. Entered at allocation; defaults to the item's weight.",
			"insert_after": "item",
		},
	],
}


def setup_warehouse():
	create_physical_warehouses()
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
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
