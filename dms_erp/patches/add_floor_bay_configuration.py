"""Give a site the floor-bay configuration: a bay with no stand, picked by hand, for the short tiles that lie
flat or interlocked (C and D). Reloads the doctype first so the new Applies To option and pile fields exist."""

import frappe

from dms_erp.warehouse.bay_config import create_default_floor_config


def execute():
	frappe.reload_doc("warehouse", "doctype", "bay_configuration")
	create_default_floor_config()
