"""Give existing sites the Packing Type master and the Item fields that use it.

Box thickness used to be typed on each item; it is now worked out from tile thickness, pieces per box and
the item's packing type (catalog/box_thickness.py). Items that already have a box thickness keep it until
they are next saved; only items with none get one worked out here, so a figure someone measured is not
replaced behind their back. To refresh every item deliberately, run
`dms_erp.catalog.box_thickness.recompute_items_for_packing_type` per packing type."""

import frappe

from dms_erp.catalog.box_thickness import apply_box_thickness
from dms_erp.catalog.setup import create_default_packing_types, setup_catalog


def execute():
	frappe.reload_doc("catalog", "doctype", "packing_type")
	setup_catalog()  # adds the Item fields and the default packing types
	create_default_packing_types()
	frappe.clear_cache(doctype="Item")

	# Raw SQL: a Frappe "in [0, None]" filter does not match NULL.
	for (name,) in frappe.db.sql("select name from `tabItem` where ifnull(custom_box_thickness_mm, 0) = 0"):
		item = frappe.get_doc("Item", name)
		apply_box_thickness(item)
		if item.custom_box_thickness_mm:
			frappe.db.set_value(
				"Item",
				name,
				{"custom_box_thickness_mm": item.custom_box_thickness_mm, "custom_packing_type": item.custom_packing_type},
				update_modified=False,
			)
