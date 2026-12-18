"""The shipped Purchase Order and Sales Order print formats showed a line's stored quantity
(5.888889 Box). Update them to boxes and pieces, but only where nobody has edited them: the
client owns these once created (see setup/print_formats.py)."""

import frappe

from dms_erp.setup.print_formats import PRINT_FORMATS

NEW = "{{ qty_text(row.item_code, row.qty, row.uom) }}"
OLD = "{{ row.qty }} {{ row.uom }}"


def execute():
	for name in ("Pacific Purchase Order", "Pacific Sales Order"):
		if not frappe.db.exists("Print Format", name):
			continue
		shipped_before = PRINT_FORMATS[name]["html"].replace(NEW, OLD)
		if frappe.db.get_value("Print Format", name, "html") == shipped_before:
			frappe.db.set_value("Print Format", name, "html", PRINT_FORMATS[name]["html"], update_modified=False)
