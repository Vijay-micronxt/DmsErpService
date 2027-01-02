"""Store every shipped default of DMS Sales Settings that has never been saved.

A Single doctype keeps a value only once someone has saved the form. Until then the Desk draws every
checkbox unticked, whatever its default says, while the code (dealer_roles._ticks, the dealer-catalog
default) applies the shipped default. So a site that never saved the form showed "See prices in the portal"
unticked and still showed dealers their prices -- and the first save, for any reason, wrote 0 into every box
the form was showing and quietly switched off the permissions and "enable all items" the dealers were using.
`show_tally_to_erp_by_default` fixed this for the one field that had hit it; this does it for all of them.

Only a field with no stored row is touched, so a value anyone has actually saved is never overwritten.
"""

import frappe

DOCTYPE = "DMS Sales Settings"


def execute():
	stored = {field for (field,) in frappe.db.sql("select field from `tabSingles` where doctype = %s", DOCTYPE)}
	for df in frappe.get_meta(DOCTYPE).fields:
		if df.default in (None, "") or df.fieldname in stored:
			continue
		frappe.db.set_single_value(DOCTYPE, df.fieldname, df.default, update_modified=False)
