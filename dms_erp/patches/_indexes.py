"""Shared by the patches that add a database index to a field that already exists on a site.

Why not just `frappe.db.add_index`: it creates the index but only records `search_index` on the field
when it is called outside a migrate, and a patch runs *inside* one. Frappe drops any index its metadata
does not ask for on the next `bench migrate`, so an index made that way would last until the following
deploy and then silently disappear. The metadata is therefore set here, always, and the index built from
it."""

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter


def ensure_indexed(doctype: str, fieldname: str) -> None:
	"""Index `doctype.fieldname` and make Frappe keep it. Safe to run again; does nothing if both are in place."""
	# Build first: outside a migrate add_index also records the Property Setter itself, which the check
	# below then finds, so it is never recorded twice.
	frappe.db.add_index(doctype, [fieldname], index_name=fieldname)

	custom_field = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": fieldname}, "name")
	if custom_field:
		frappe.db.set_value("Custom Field", custom_field, "search_index", 1, update_modified=False)
	else:
		# A standard field (one Frappe or ERPNext defines) is changed through a Property Setter.
		setter = frappe.db.get_value(
			"Property Setter", {"doc_type": doctype, "field_name": fieldname, "property": "search_index"}, "name"
		)
		if setter:
			frappe.db.set_value("Property Setter", setter, "value", "1", update_modified=False)
		else:
			make_property_setter(doctype, fieldname, "search_index", "1", "Check", validate_fields_for_doctype=False)
	frappe.clear_cache(doctype=doctype)


def has_index(doctype: str, fieldname: str) -> bool:
	"""Whether some index on the table starts with this column (whatever it is called)."""
	return bool(
		frappe.db.sql(
			"""select 1 from information_schema.statistics
			where table_schema = database() and table_name = %s and column_name = %s and seq_in_index = 1 limit 1""",
			(f"tab{doctype}", fieldname),
		)
	)
