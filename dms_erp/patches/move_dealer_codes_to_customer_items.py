"""Dealer codes move from this app's own "Item Dealer Code" table to ERPNext's Customer Items on the
Item, which ERPNext reads when it fills a dealer's code onto quotation, order and invoice lines.

Rows are written directly rather than by saving each Item: nothing else about an item is changing,
and a save would run every item validation on old data. The old rows are left where they are as a
copy; only the field that showed them on the Item form is removed."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from dms_erp.catalog.setup import CUSTOM_FIELDS


def execute():
	# after_migrate creates these too, but it runs after this patch.
	create_custom_fields({"Item Customer Detail": CUSTOM_FIELDS["Item Customer Detail"]}, ignore_validate=True)

	if frappe.db.table_exists("Item Dealer Code"):
		_copy_rows()

	for fieldname in ("custom_dealer_codes", "custom_dealer_codes_section"):
		name = frappe.db.get_value("Custom Field", {"dt": "Item", "fieldname": fieldname})
		if name:
			frappe.delete_doc("Custom Field", name, ignore_permissions=True, force=True)
	frappe.clear_cache(doctype="Item")


def _copy_rows():
	old_rows = frappe.db.sql(
		"""select parent, dealer, customer_item_code, sample_issued, sample_issued_date
		from `tabItem Dealer Code`
		where parenttype = 'Item' and parentfield = 'custom_dealer_codes'
		order by parent, idx""",
		as_dict=True,
	)
	changed = set()
	for old in old_rows:
		if not old.dealer or not frappe.db.exists("Item", old.parent):
			continue
		values = {
			"ref_code": old.customer_item_code or old.parent,
			"custom_sample_issued": old.sample_issued or 0,
			"custom_sample_issued_date": old.sample_issued_date,
		}
		existing = frappe.db.get_value(
			"Item Customer Detail",
			{"parent": old.parent, "parenttype": "Item", "customer_name": old.dealer},
			"name",
		)
		if existing:
			frappe.db.set_value("Item Customer Detail", existing, values, update_modified=False)
		else:
			row = frappe.get_doc(
				{
					"doctype": "Item Customer Detail",
					"parent": old.parent,
					"parenttype": "Item",
					"parentfield": "customer_items",
					"idx": frappe.db.count("Item Customer Detail", {"parent": old.parent, "parenttype": "Item"}) + 1,
					"customer_name": old.dealer,
					**values,
				}
			)
			row.db_insert()
		changed.add(old.parent)

	# Item.customer_code is ERPNext's own joined copy of the codes, used to search items by them.
	for item in changed:
		codes = frappe.get_all("Item Customer Detail", filters={"parent": item, "parenttype": "Item"}, pluck="ref_code")
		frappe.db.set_value("Item", item, "customer_code", ",".join(sorted(set(codes))), update_modified=False)
