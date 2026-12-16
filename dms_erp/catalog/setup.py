"""Idempotent install/migrate-time setup for the catalog module.

Item is a core ERPNext doctype we don't own, so Pacific-specific attributes are
added as Custom Fields rather than editing Item's own JSON. Item Group is used
as-is for `category` (native equivalent, no custom doctype needed). altItemId
from the frontend's Product type maps onto ERPNext's own Item Alternative
doctype (two_way=1), so no field or doctype is needed for it either.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from dms_erp.catalog.utils import DISCONTINUATION_STATUSES
from dms_erp.setup.client_scripts import sync_client_scripts

# Seeded from the categories already in use across the pacific-tileflow mock data.
ITEM_GROUPS = ["Vitrified", "Floor Tiles", "Wall Tiles", "Outdoor / Parking"]

CUSTOM_FIELDS = {
	# Dealer codes are ERPNext's own Customer Items on the Item (catalog/dealer_codes.py); these two
	# are what it has no field for.
	"Item Customer Detail": [
		{
			"fieldname": "custom_sample_issued",
			"fieldtype": "Check",
			"label": "Sample Issued",
			"in_list_view": 1,
			"insert_after": "ref_code",
		},
		{
			"fieldname": "custom_sample_issued_date",
			"fieldtype": "Date",
			"label": "Sample Issued Date",
			"insert_after": "custom_sample_issued",
		},
	],
	"Item": [
		{
			"fieldname": "dms_attributes_section",
			"fieldtype": "Section Break",
			"label": "DMS Tile Attributes",
			"insert_after": "item_group",
		},
		{"fieldname": "custom_size", "fieldtype": "Data", "label": "Size", "insert_after": "dms_attributes_section"},
		# BRD C.1.2 lists Thickness among the item's own attributes. Text, like Product Series
		# "thickness", so the two compare and copy as they are ("9mm", "8.5mm").
		{
			"fieldname": "custom_thickness",
			"fieldtype": "Data",
			"label": "Thickness",
			"description": "Tile thickness, for example 9mm. Filled from the Series when the item is created.",
			"insert_after": "custom_size",
		},
		{"fieldname": "custom_finish", "fieldtype": "Data", "label": "Finish", "insert_after": "custom_thickness"},
		{
			"fieldname": "custom_color",
			"fieldtype": "Data",
			"label": "Colour",
			"description": "The item's own colour name (for example Ivory Beige). The item name is built from series, colour and finish.",
			"insert_after": "custom_finish",
		},
		{
			"fieldname": "custom_base_colour",
			"fieldtype": "Data",
			"label": "Base Colour",
			"description": "The broad colour family (for example Beige, White or Grey), used for filtering.",
			"insert_after": "custom_color",
		},
		{
			"fieldname": "custom_colour_attribute_1",
			"fieldtype": "Data",
			"label": "Colour Attribute 1",
			"description": "A second colour descriptor beside Base Colour (for example a shade, tone or accent). Dealers can filter the portal catalogue by it.",
			"insert_after": "custom_base_colour",
		},
		{
			"fieldname": "custom_colour_attribute_2",
			"fieldtype": "Data",
			"label": "Colour Attribute 2",
			"insert_after": "custom_colour_attribute_1",
		},
		{
			"fieldname": "custom_design_attribute_1",
			"fieldtype": "Data",
			"label": "Design Attribute 1",
			"description": "A design or pattern descriptor (for example Marble-look, Wood-look, Geometric). Dealers can filter the portal catalogue by it.",
			"insert_after": "custom_colour_attribute_2",
		},
		{
			"fieldname": "custom_design_attribute_2",
			"fieldtype": "Data",
			"label": "Design Attribute 2",
			"insert_after": "custom_design_attribute_1",
		},
		{"fieldname": "custom_series", "fieldtype": "Data", "label": "Series", "insert_after": "custom_design_attribute_2"},
		{
			"fieldname": "custom_series_ref",
			"fieldtype": "Link",
			"label": "Series (Master)",
			"options": "Product Series",
			"description": "The Series this item belongs to. When the item is created, empty attribute, unit and threshold fields are filled in from it.",
			"insert_after": "custom_series",
		},
		{
			"fieldname": "custom_bulk_qty_threshold",
			"fieldtype": "Int",
			"label": "Bulk Qty Threshold (Boxes)",
			"insert_after": "custom_series_ref",
		},
		{
			"fieldname": "custom_retail_qty_threshold",
			"fieldtype": "Int",
			"label": "Retail Qty Threshold (Boxes)",
			"insert_after": "custom_bulk_qty_threshold",
		},
		{
			"fieldname": "custom_swatch_color",
			"fieldtype": "Data",
			"label": "Swatch Color (CSS)",
			"description": "e.g. oklch(0.93 0.01 250) — used for the color swatch in the staff app UI.",
			"insert_after": "custom_retail_qty_threshold",
		},
		{"fieldname": "dms_attributes_column_break", "fieldtype": "Column Break", "insert_after": "custom_swatch_color"},
		{"fieldname": "custom_pieces_per_box", "fieldtype": "Float", "label": "Pieces per Box", "insert_after": "dms_attributes_column_break"},
		{"fieldname": "custom_sqft_per_box", "fieldtype": "Float", "label": "Sqft per Box", "insert_after": "custom_pieces_per_box"},
		{"fieldname": "custom_weight_per_box_kg", "fieldtype": "Float", "label": "Weight per Box (Kg)", "insert_after": "custom_sqft_per_box"},
		{
			"fieldname": "custom_height_mm",
			"fieldtype": "Float",
			"label": "Tile Height (mm)",
			"description": "Physical tile dimension. When this, Tile Width and Pieces per Box are all set and Sqft per Box is left blank at creation, Sqft per Box is derived from these rather than typed in separately (see catalog.utils.derive_sqft_per_box) -- so the two can't drift apart.",
			"insert_after": "custom_weight_per_box_kg",
		},
		{"fieldname": "custom_width_mm", "fieldtype": "Float", "label": "Tile Width (mm)", "insert_after": "custom_height_mm"},
		{
			"fieldname": "custom_packing_type",
			"fieldtype": "Link",
			"options": "Packing Type",
			"label": "Packing Type",
			"description": "Cotton, thermocol and so on. Its allowance is added to the tiles' thickness to give the box thickness. Left blank, the default packing type is used.",
			"insert_after": "custom_width_mm",
		},
		{
			"fieldname": "custom_box_thickness_adjustment_mm",
			"fieldtype": "Float",
			"label": "Box Thickness Adjustment (mm)",
			"description": "For one item whose carton differs from its packing type. Can be negative, down to -150.",
			"insert_after": "custom_packing_type",
		},
		{
			"fieldname": "custom_box_thickness_mm",
			"fieldtype": "Float",
			"label": "Box Thickness (mm)",
			"description": "How thick one packed box is, the way it stands in a bay. Worked out as Tile Thickness x Pieces per Box + Packing Type allowance + Adjustment (catalog/box_thickness.py). Where that cannot be worked out (no readable tile thickness or pieces per box), the figure saved earlier stays; with none, a bay's capacity is worked out for a 1 inch box (25.4) and shown as approximate.",
			"read_only": 1,
			"insert_after": "custom_box_thickness_adjustment_mm",
		},
		{
			"fieldname": "custom_discontinuation_status",
			"fieldtype": "Select",
			"label": "Discontinuation Status",
			"options": "\n".join(DISCONTINUATION_STATUSES),
			"default": "Active",
			"in_list_view": 1,
			"in_standard_filter": 1,
			"insert_after": "custom_box_thickness_mm",
		},
		{
			"fieldname": "custom_moq",
			"fieldtype": "Int",
			"label": "MOQ (Boxes)",
			"description": "Minimum stock order quantity for this item. If empty, the supplier's value is used, then the site-wide default.",
			"insert_after": "custom_discontinuation_status",
		},
		{
			"fieldname": "custom_production_moq",
			"fieldtype": "Int",
			"label": "Production MOQ (Boxes)",
			"description": "Minimum quantity when the item has to be produced rather than taken from ready stock. If empty, the supplier's value is used, then the company default.",
			"insert_after": "custom_moq",
		},
		{
			"fieldname": "custom_reorder_frequency",
			"fieldtype": "Select",
			"label": "Reorder Frequency",
			"options": "\nMonthly\nEvery 2 months\nEvery 3 months",
			"description": "How often this item is reordered. Copied from its Series and can be changed here. Shown on the reorder review.",
			"insert_after": "custom_production_moq",
		},
		{
			"fieldname": "custom_default_supplier",
			"fieldtype": "Link",
			"label": "Default Supplier",
			"options": "Supplier",
			"description": "Who this item is normally bought from. If empty, the Series' supplier is used.",
			"insert_after": "custom_moq",
		},
		{
			"fieldname": "custom_images_section",
			"fieldtype": "Section Break",
			"label": "Image Gallery",
			"insert_after": "custom_default_supplier",
		},
		{
			"fieldname": "custom_images",
			"fieldtype": "Table",
			"label": "Images",
			"options": "Product Image",
			"insert_after": "custom_images_section",
		},
	]
}


# Gap-sheet items #2/#5 and #3/#3.1/#6 (native-Desk audit, 6 Nov 2026).
CLIENT_SCRIPTS = {
	# #2/#5 -- Product Series' own size/finish/sub_finish are free text on
	# purpose (BRD C.1.1 -- not a closed list), so they stay the Autocomplete
	# fieldtype (product_series.json), not Select; this just feeds that
	# Autocomplete real suggestions from series_api's own list_series_sizes/
	# list_series_finishes/list_series_sub_finishes (already built, already
	# used by the React app's own SizePicker/FinishPicker/SubFinishPicker --
	# the native Desk form just never called them), instead of free-typing the
	# whole thing out by hand every time.
	"Product Series": """
frappe.ui.form.on('Product Series', {
	onload: function(frm) {
		// list_series_sizes/finishes/sub_finishes are all GET-only whitelisted
		// (series_api.py) -- frappe.call defaults to POST without an explicit
		// type, which silently fails "Not permitted" here (same bug class as
		// inquiry.js's own GET/POST mismatch, see that file's history).
		//
		// frm.set_df_property(fieldname, 'options', ...) alone is NOT enough
		// for Autocomplete: it only updates the docfield's own metadata and
		// does a generic field refresh -- frappe.ui.form.ControlAutocomplete
		// (frappe/public/js/frappe/form/controls/autocomplete.js) only ever
		// reads df.options once, inside set_options(), which runs during
		// make_input() when the control is FIRST built (synchronously, on
		// page load, long before this onload handler's frappe.call even
		// resolves) -- a later generic refresh doesn't re-run make_input, so
		// the already-built Awesomplete widget's own suggestion list never
		// actually changed, no matter what df.options said afterwards. The
		// real way to push new options into an already-built Autocomplete is
		// frappe's own documented pattern (frappe/public/js/frappe/views/
		// communication.js): call set_data() directly on the control.
		// BRD C.1.1 -- these are free text with suggestions, not a closed list
		// (staff must be able to type a genuinely new size/finish/sub-finish).
		// ControlAutocomplete.validate() silently clears anything NOT already
		// in its own suggestion list once that list is non-empty -- df.
		// ignore_validation is what turns that enforcement off; without it,
		// every one of these three fields would quietly become a disguised
		// closed list the moment it had any suggestions at all.
		function apply_options(fieldname, options) {
			frm.set_df_property(fieldname, 'options', options);
			frm.set_df_property(fieldname, 'ignore_validation', 1);
			if (frm.fields_dict[fieldname] && frm.fields_dict[fieldname].set_data) {
				frm.fields_dict[fieldname].set_data(options);
			}
		}
		frappe.call({type: 'GET', method: 'dms_erp.catalog.series_api.list_series_sizes', callback: function(r) {
			apply_options('size', r.message || []);
		}});
		frappe.call({type: 'GET', method: 'dms_erp.catalog.series_api.list_series_finishes', callback: function(r) {
			apply_options('finish', r.message || []);
		}});
		frappe.call({type: 'GET', method: 'dms_erp.catalog.series_api.list_series_sub_finishes', callback: function(r) {
			apply_options('sub_finish', r.message || []);
		}});
	},
});
""",
	# #3/#3.1 -- "with Series selection, details should get auto fetched": size,
	# finish, pieces/sqft/weight per box and reorder frequency all already live
	# on Product Series (series_api._serialize); an Item linked to one had to
	# have every one of those re-typed by hand. #6 ("reorder frequency should be
	# system generated, not manual") folds in here too -- Product Series already
	# has its own reorder_frequency field (confirmed in series_api.py), so this
	# is the same "stop re-typing what's already on the Series" fix, not a new
	# sales-velocity formula that doesn't exist anywhere in this app yet. Only
	# fires on actually changing the Series (not on every refresh), and only
	# fills a field the Series actually has a value for -- never overwrites an
	# Item's own value with a blank.
	"Item": """
function dms_box_thickness_preview(frm) {
	var m = /^\\s*(\\d+(?:\\.\\d+)?)\\s*(mm|cm)?\\s*$/i.exec(frm.doc.custom_thickness || '');
	var pcs = Number(frm.doc.custom_pieces_per_box) || 0;
	var adj = Number(frm.doc.custom_box_thickness_adjustment_mm) || 0;
	if (adj < -150) {
		frappe.show_alert({message: __('Box thickness adjustment cannot be below -150 mm'), indicator: 'red'});
		return;
	}
	if (!m || !pcs) return;
	var tile = Number(m[1]) * ((m[2] || '').toLowerCase() === 'cm' ? 10 : 1);
	var show = function(r) {
		var allowance = r.message && r.message.allowance_mm;
		if (allowance === null || allowance === undefined) return;
		frm.set_value('custom_box_thickness_mm', Math.round((tile * pcs + allowance + adj) * 10) / 10);
	};
	var filters = frm.doc.custom_packing_type ? frm.doc.custom_packing_type : {is_default: 1};
	frappe.db.get_value('Packing Type', filters, 'allowance_mm').then(show);
}

frappe.ui.form.on('Item', {
	// Box thickness is worked out on the server at save (catalog/box_thickness.py); this shows the same
	// figure while the form is open. Keep the two in step.
	custom_thickness: function(frm) { dms_box_thickness_preview(frm); },
	custom_pieces_per_box: function(frm) { dms_box_thickness_preview(frm); },
	custom_packing_type: function(frm) { dms_box_thickness_preview(frm); },
	custom_box_thickness_adjustment_mm: function(frm) { dms_box_thickness_preview(frm); },
	custom_series_ref: function(frm) {
		if (!frm.doc.custom_series_ref) return;
		frappe.call({
			method: 'frappe.client.get',
			args: {doctype: 'Product Series', name: frm.doc.custom_series_ref},
			callback: function(r) {
				var s = r.message;
				if (!s) return;
				var map = {
					custom_size: s.size,
					custom_thickness: s.thickness,
					custom_finish: s.finish,
					custom_color: s.color,
					custom_base_colour: s.base_colour,
					custom_colour_attribute_1: s.colour_attribute_1,
					custom_colour_attribute_2: s.colour_attribute_2,
					custom_design_attribute_1: s.design_attribute_1,
					custom_design_attribute_2: s.design_attribute_2,
					custom_pieces_per_box: s.pieces_per_box,
					custom_sqft_per_box: s.sqft_per_box,
					custom_weight_per_box_kg: s.weight_per_box_kg,
					custom_reorder_frequency: s.reorder_frequency,
				};
				Object.keys(map).forEach(function(field) {
					if (map[field] !== null && map[field] !== undefined && map[field] !== '') {
						frm.set_value(field, map[field]);
					}
				});
			}
		});
	},
	// Gap #9 -- a whole leftover "Tile Details (Tally)" section (tally_item_section
	// and everything under it) from the original Tally migration, duplicating
	// dms_erp's own real fields above under different names/units (confirmed: 13
	// real Custom Field records, not just stray DB columns). Hidden, not deleted --
	// tally_guid in particular is very likely the matching key sales.tally_sync.py
	// (currently disabled, not yet signed off) will need once that feature turns
	// on, so removing the fields outright would risk breaking it later. Guarded
	// per-field so this no-ops harmlessly on a site that never had a Tally import.
	refresh: function(frm) {
		[
			'tally_item_section', 'tally_guid', 'tally_hsn_code', 'tally_gst_rate',
			'tally_height_mm', 'tally_width_mm', 'tally_item_col', 'tally_pieces_per_box',
			'tally_weight_per_piece', 'tally_hexagon', 'tally_hexagon_size',
			'tally_hexagon_sqft', 'tally_stock_category',
		].forEach(function(field) {
			if (frm.fields_dict[field]) frm.toggle_display(field, false);
		});
	},
});
""",
}


def setup_catalog():
	create_item_groups()
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
	create_default_packing_types()
	sync_client_scripts(CLIENT_SCRIPTS)


def create_default_packing_types():
	"""Starting packing types agreed with the client (cotton 8 mm, thermocol 10 mm). Only when the site has
	none, so a type staff renamed or removed is not brought back on every migrate."""
	if frappe.db.count("Packing Type"):
		return
	for name, allowance, is_default in (("Cotton", 8, 1), ("Thermocol", 10, 0)):
		frappe.get_doc(
			{"doctype": "Packing Type", "packing_type_name": name, "allowance_mm": allowance, "is_default": is_default}
		).insert(ignore_permissions=True)


def create_item_groups():
	root = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["in", ["", None]]}, "name")
	if not root:
		# ERPNext normally ships "All Item Groups" as the tree root, but a site
		# installed purely via CLI (install-app without an intervening
		# `bench migrate` to sync ERPNext's own fixtures, or before the Setup
		# Wizard ever ran) can reach this point with no Item Group at all --
		# a real deploy hit exactly this (LinkValidationError: Could not find
		# Parent Item Group: All Item Groups). Create the root ourselves
		# rather than hardcoding its name and letting the first child group's
		# insert fail: it's a structural node with no business-decision
		# content (unlike e.g. Company, which this app never invents on the
		# site's behalf -- see warehouse.setup), so there's nothing to get
		# wrong by creating it here.
		root = "All Item Groups"
		if not frappe.db.exists("Item Group", root):
			frappe.get_doc({"doctype": "Item Group", "item_group_name": root, "is_group": 1}).insert(ignore_permissions=True)

	for group in ITEM_GROUPS:
		if frappe.db.exists("Item Group", group):
			continue
		frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": group,
				"parent_item_group": root,
				"is_group": 0,
			}
		).insert(ignore_permissions=True)
