"""A floor bay has two configurations, Interlocked and Flat, instead of one "Floor bay" row plus site-wide
stacking figures: stacking only ever happens on floor bays (a stand bay holds a tile standing), so its figures
belong with the floor rows. Creates both rows, copies into them what the old row and DMS Warehouse Settings held
(so the screen shows the real numbers and nothing changes for stock already placed), repoints bays that chose the
old row, and works out the capacity of floor bays again. Settings stay as the fallback for a field a row leaves
empty."""

import frappe

from dms_erp.warehouse import placement
from dms_erp.warehouse.bay_config import (
	FLOOR_FLAT,
	FLOOR_INTERLOCKED,
	bay_placement,
	config_for_bay,
	create_default_floor_config,
	load_configs,
)
from dms_erp.warehouse.utils import floor_capacity

LEGACY = "Floor bay"


def _fill(name: str, values: dict):
	"""Only fields the row has not set, so a rerun never undoes a client's edit."""
	row = frappe.db.get_value("Bay Configuration", name, list(values), as_dict=True)
	for field, value in values.items():
		if value and not row[field]:
			frappe.db.set_value("Bay Configuration", name, field, value, update_modified=False)


def execute():
	frappe.reload_doc("warehouse", "doctype", "bay_configuration")
	create_default_floor_config()

	site = {key: frappe.db.get_single_value("DMS Warehouse Settings", key) or default for key, default in placement.DEFAULTS.items()}
	legacy = frappe.db.get_value("Bay Configuration", LEGACY, ["floor_max_pile_mm", "floor_stack_boxes", "series"], as_dict=True)
	if legacy:
		for name in (FLOOR_INTERLOCKED, FLOOR_FLAT):
			_fill(name, {"floor_stack_boxes": legacy.floor_stack_boxes, "series": legacy.series})
		_fill(FLOOR_INTERLOCKED, {"floor_max_pile_mm": legacy.floor_max_pile_mm})
		frappe.db.sql("update `tabWarehouse` set custom_bay_config=%s where custom_bay_config=%s", (FLOOR_FLAT, LEGACY))
		frappe.delete_doc("Bay Configuration", LEGACY, force=True, ignore_permissions=True)

	_fill(
		FLOOR_INTERLOCKED,
		{
			"series": "C, D",
			"interlock_below_mm": site["interlock_below_mm"],
			"floor_stack_boxes": site["interlock_stack_boxes"],
			"floor_max_pile_mm": site["interlock_max_height_mm"],
			"floor_size_limits": site["interlock_per_tier"],
		},
	)
	_fill(FLOOR_FLAT, {"series": "C, D", "floor_stack_boxes": site["flat_stack_boxes"], "floor_size_limits": site["flat_exceptions"]})

	configs = load_configs()
	for bay in frappe.get_all("Warehouse", filters={"custom_bay_type": "main", "is_group": 0}, fields=["*"]):
		if bay_placement(bay, configs) != "floor" or not (bay.custom_length_mm and bay.custom_width_mm):
			continue
		capacity = floor_capacity(bay, None, config_for_bay(bay, configs))["capacityBoxes"]
		frappe.db.set_value("Warehouse", bay.name, "custom_capacity_boxes", capacity, update_modified=False)
