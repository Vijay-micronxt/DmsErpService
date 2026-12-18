"""Give a site the client's two series rules in Bay Configuration: tiles under 3 ft, and lots of 50 boxes or
fewer, go to C and D bays only."""

import frappe

from dms_erp.warehouse.bay_config import create_default_series_rules


def execute():
	frappe.reload_doc("warehouse", "doctype", "bay_configuration")
	create_default_series_rules()
