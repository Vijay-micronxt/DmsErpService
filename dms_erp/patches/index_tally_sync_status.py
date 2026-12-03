"""Index the Tally sync state field on every document type that already carries it.

The agent asks the ERP what is waiting for Tally every minute: one query per switched-on type, filtering
on `tally_sync_status = 'Pending'`. The column had no index, so each look was a full scan of that type's
table (about two seconds on Sales Invoice at 17,000 rows), a minute in and a minute out, for something
that finds nothing nearly every time. New sites get the index with the field (search_index in
TALLY_SYNC_CUSTOM_FIELDS); this is for the sites that already made the field without it."""

import frappe

from dms_erp.patches._indexes import ensure_indexed


def execute():
	for doctype in frappe.get_all("Custom Field", filters={"fieldname": "tally_sync_status"}, pluck="dt"):
		if frappe.db.table_exists(doctype):
			ensure_indexed(doctype, "tally_sync_status")
