"""Add the Bay Configuration master and give a site the client's starting rows.

The doctypes are reloaded first, then setup_warehouse adds the Warehouse link field and seeds the stand and
buffer configurations when the site has none. Bays are not touched: a main bay finds its configuration from
its height when it is allocated to, so nothing is written to existing bays."""

import frappe

from dms_erp.warehouse.setup import setup_warehouse


def execute():
	for doctype in ("bay_configuration_size", "bay_configuration"):
		frappe.reload_doc("warehouse", "doctype", doctype)
	setup_warehouse()
	frappe.clear_cache(doctype="Warehouse")
