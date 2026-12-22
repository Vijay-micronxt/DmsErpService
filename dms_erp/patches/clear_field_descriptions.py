"""Clear the help text under custom fields whose label already says it.

The custom fields are re-applied on every migrate, but a key missing from their definition leaves the stored value
alone, so removing a description from the code never removed it from a site that already had it.
"""

import frappe

# (DocType, fieldname) of each custom field whose description was dropped.
REMOVED = [
	("Customer", "custom_address"),
	("Customer", "custom_gstin"),
	("Customer", "custom_msme"),
	("Customer", "custom_salesperson"),
	("Item", "custom_base_colour"),
	("Item", "custom_color"),
	("Item", "custom_reorder_drafted"),
	("Item", "custom_reorder_frequency"),
	("Item", "custom_thickness"),
	("Opportunity", "custom_dms_inquiry"),
	("Purchase Order", "custom_customer_billing_address"),
	("Purchase Order", "custom_customer_shipping_address"),
	("Purchase Order", "custom_delivered_to_dealer_on"),
	("Purchase Order", "custom_raise_requirement"),
	("Purchase Order", "custom_reorder_plan"),
	("Purchase Order", "custom_vendor_enquiry"),
	("Purchase Receipt", "custom_supplier_invoice_no"),
	("Sales Order", "custom_delivery_mode"),
	("Sales Order", "custom_driver_mobile"),
	("Sales Order", "custom_vehicle"),
	("Sales Order Item", "custom_drop_ship_added"),
	("Supplier", "custom_address"),
	("Supplier", "custom_contact_person"),
	("Supplier", "custom_insurance_holder"),
	("Supplier", "custom_production_moq"),
	("User", "custom_dealer"),
	("Warehouse", "custom_allowed_placement"),
	("Warehouse", "custom_dimensions"),
	("Warehouse", "custom_length_unit"),
]


def execute():
	changed = set()
	for doctype, fieldname in REMOVED:
		name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": fieldname, "description": ["is", "set"]})
		if name:
			frappe.db.set_value("Custom Field", name, "description", "", update_modified=False)
			changed.add(doctype)
	for doctype in changed:
		frappe.clear_cache(doctype=doctype)
