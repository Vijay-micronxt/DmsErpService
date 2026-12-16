"""Give existing sites the buffer-bay rules (warehouse/bay_api.on_warehouse_validate).

Bay codes lose stray spaces ("B6 A" -> "B6A"), a bay whose code ends in A (or that is marked a door bay)
becomes a buffer bay, and the single "linked main bay" moves into the new list of main bays a buffer bay
serves. Saving each bay through the document runs those same rules, so this is only a loop that finds the
bays the rules would change. Bays that already follow them are left alone."""

import frappe

from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.utils import is_buffer_code, normalize_bay_code


def execute():
	for doctype in ("linked_main_bay", "dms_warehouse_settings"):
		frappe.reload_doc("warehouse", "doctype", doctype)
	setup_warehouse()  # adds the new Warehouse fields
	frappe.clear_cache(doctype="Warehouse")

	for name in frappe.get_all("Warehouse", filters={"is_group": 0, "custom_bay_code": ["is", "set"]}, pluck="name"):
		bay = frappe.get_doc("Warehouse", name)
		code = normalize_bay_code(bay.custom_bay_code)
		becomes_buffer = bay.custom_bay_type in (None, "", "main") and (bay.get("custom_is_door_bay") or is_buffer_code(code))
		if code != bay.custom_bay_code or becomes_buffer or bay.get("custom_linked_main_bay"):
			bay.save(ignore_permissions=True)

	# Buffer bays start with Door Bay and Takes Small Lots both on (the two ticks only exist for them).
	frappe.db.sql(
		"""update `tabWarehouse` set custom_is_door_bay = 1, custom_takes_small_lots = 1
		where custom_bay_type = 'buffer' and ifnull(custom_is_door_bay, 0) = 0 and ifnull(custom_takes_small_lots, 0) = 0"""
	)
