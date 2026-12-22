"""A small tile must not be accepted in a tall stand bay (client report: a 300x1200 tile taken into a 10 ft bay
with no warning). Ticks Refuse Flat Tiles on the stand rows 3,000 mm and taller, once; after that the box is the
client's to untick from Bay Configuration."""

import frappe

from dms_erp.warehouse.bay_config import REFUSE_FLAT_MIN_HEIGHT_MM


def execute():
	frappe.reload_doc("warehouse", "doctype", "bay_configuration")
	for name in frappe.get_all(
		"Bay Configuration",
		filters={"applies_to": "stand", "extra_support": 0, "bay_height_mm": [">=", REFUSE_FLAT_MIN_HEIGHT_MM]},
		pluck="name",
	):
		frappe.db.set_value("Bay Configuration", name, "refuse_flat_tiles", 1, update_modified=False)
