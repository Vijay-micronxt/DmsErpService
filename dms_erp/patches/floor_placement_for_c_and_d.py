"""C and D are floor bays by default (client instruction): no stand, so no height or front and back margins, sized by
the Floor bay configuration. Gives the floor row the series C, D, then works out again the stored capacity of every
main bay that is now a floor bay, since the stand formula it was saved with no longer applies."""

import frappe

from dms_erp.warehouse.bay_config import (
	bay_placement,
	config_for_bay,
	create_default_floor_config,
	load_configs,
)
from dms_erp.warehouse.utils import floor_capacity


def execute():
	frappe.reload_doc("warehouse", "doctype", "bay_configuration")
	create_default_floor_config()
	for name in frappe.get_all("Bay Configuration", filters={"applies_to": "floor", "series": ["in", ["", None]]}, pluck="name"):
		frappe.db.set_value("Bay Configuration", name, "series", "C, D", update_modified=False)

	configs = load_configs()
	for bay in frappe.get_all("Warehouse", filters={"custom_bay_type": "main", "is_group": 0}, fields=["*"]):
		if bay_placement(bay, configs) != "floor" or not (bay.custom_length_mm and bay.custom_width_mm):
			continue
		capacity = floor_capacity(bay, None, config_for_bay(bay, configs))["capacityBoxes"]
		frappe.db.set_value("Warehouse", bay.name, "custom_capacity_boxes", capacity, update_modified=False)
