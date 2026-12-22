"""Give a site the wall-bay configuration: the strip between two A or B bays, 8 boxes, any tile size until the
client lists the sizes. Reloads the doctype first so the new Applies To option and box-limit field exist."""

import frappe

from dms_erp.warehouse.bay_config import create_default_wall_config


def execute():
	frappe.reload_doc("warehouse", "doctype", "bay_configuration")
	create_default_wall_config()
