"""Tick "Tally to ERP sync" in DMS Sales Settings on a site that has never had the field.

A new checkbox on a Single doctype has no stored value, so the form shows it unticked whatever its default says, and
the next save of DMS Sales Settings for any other reason would store that 0 and hide the pull the site is using.
"""

import frappe


def execute():
	if not frappe.db.sql("select 1 from `tabSingles` where doctype = 'DMS Sales Settings' and field = 'show_tally_to_erp'"):
		frappe.db.set_single_value("DMS Sales Settings", "show_tally_to_erp", 1, update_modified=False)
