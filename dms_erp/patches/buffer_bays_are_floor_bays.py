"""A buffer bay has no stand: it is a floor bay whatever its code, sized by its floor area and the floor rows
instead of by its height and margins. Works out the stored capacity of every buffer bay again, since the stand
formula it was saved with no longer applies."""

import frappe

from dms_erp.warehouse.bay_config import config_for_bay, load_configs
from dms_erp.warehouse.utils import floor_capacity


def execute():
	configs = load_configs()
	for bay in frappe.get_all("Warehouse", filters={"custom_bay_type": "buffer", "is_group": 0}, fields=["*"]):
		if not (bay.custom_length_mm and bay.custom_width_mm):
			continue
		capacity = floor_capacity(bay, None, config_for_bay(bay, configs))["capacityBoxes"]
		frappe.db.set_value("Warehouse", bay.name, "custom_capacity_boxes", capacity, update_modified=False)
