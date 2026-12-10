"""Purchase Order and Purchase Order Item are ERPNext's own native doctypes — no
custom doctype needed for Phase 4 at all. Only supplier-readiness tracking
(`readyQty`, BRD §13.2) and free-text remarks have no ERPNext equivalent, so those
become Custom Fields, same pattern as every prior phase.

`custom_source_inquiry` (Phase 12) is the same idea applied to
`sales.inquiry_api.convert_to_purchase_requirement`: a PO raised directly from a
dealer's Inquiry needs a real link back to it (closing the Inquiry status
lifecycle's unused "Mapped to PO" state), not just a remarks note.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from dms_erp.setup.client_scripts import sync_client_scripts

CUSTOM_FIELDS = {
	"Material Request": [
		{
			"fieldname": "custom_source_inquiry",
			"fieldtype": "Link",
			"options": "Inquiry",
			"label": "Source Inquiry",
			"insert_after": "schedule_date",
		},
		{
			"fieldname": "custom_remarks",
			"fieldtype": "Small Text",
			"label": "Remarks",
			"insert_after": "custom_source_inquiry",
		},
	],
	"Purchase Receipt": [
		{
			"fieldname": "custom_supplier_invoice_no",
			"fieldtype": "Data",
			"label": "Supplier Invoice No",
			"description": "The supplier's invoice number, entered when the goods are received.",
			"insert_after": "supplier_delivery_note",
		},
		{
			"fieldname": "custom_supplier_invoice_date",
			"fieldtype": "Date",
			"label": "Supplier Invoice Date",
			"insert_after": "custom_supplier_invoice_no",
		},
	],
	"Purchase Order": [
		{"fieldname": "custom_remarks", "fieldtype": "Small Text", "label": "Remarks", "insert_after": "schedule_date"},
		{
			"fieldname": "custom_source_inquiry",
			"fieldtype": "Link",
			"options": "Inquiry",
			"label": "Source Inquiry",
			"insert_after": "custom_remarks",
		},
		{
			"fieldname": "custom_vendor_enquiry",
			"fieldtype": "Link",
			"options": "Vendor Enquiry",
			"label": "Vendor Enquiry",
			"description": "The vendor enquiry that confirmed this material was ready.",
			"insert_after": "custom_source_inquiry",
		},
		{
			"fieldname": "custom_reorder_plan",
			"fieldtype": "Link",
			"options": "Reorder Plan",
			"label": "Reorder Plan",
			"description": "The reorder plan whose reviewed line produced this Purchase Order.",
			"insert_after": "custom_vendor_enquiry",
		},
		{
			"fieldname": "custom_raise_requirement",
			"fieldtype": "Check",
			"label": "Record a Purchase Requirement on Submit",
			"description": "For an order not made from a requirement: creates one (a Material Request) and links it when the order is submitted.",
			"insert_after": "custom_reorder_plan",
		},
		{
			"fieldname": "custom_reorder_draft",
			"fieldtype": "Check",
			"label": "Reorder Draft",
			"description": "Set on a draft made from reorder suggestions: further urgent items of the same supplier are added to it.",
			"read_only": 1,
			"no_copy": 1,
			"print_hide": 1,
			"insert_after": "custom_raise_requirement",
		},
		{
			"fieldname": "custom_drop_ship_sales_order",
			"fieldtype": "Link",
			"options": "Sales Order",
			"label": "Drop-ship Sales Order",
			"description": "Set when the supplier ships straight to the end customer and the goods never enter our warehouse. Such POs are left out of available stock.",
			"insert_after": "custom_reorder_plan",
			# Looked up for every order on the Orders list, and by Frappe whenever a Sales Order is cancelled
			# or deleted (to see what links to it).
			"search_index": 1,
		},
		{
			"fieldname": "custom_delivered_to_dealer_on",
			"fieldtype": "Date",
			"label": "Delivered to Dealer On",
			"description": "When the supplier delivered a drop-ship order to the dealer.",
			"read_only": 1,
			"no_copy": 1,
			"allow_on_submit": 1,
			"insert_after": "custom_drop_ship_sales_order",
		},
		{
			"fieldname": "custom_customer_billing_address",
			"fieldtype": "Link",
			"options": "Address",
			"read_only": 1,
			"label": "Customer Billing Address (Drop-ship)",
			"description": "A copy of the customer's billing address, taken when the Purchase Order was made.",
			"insert_after": "custom_drop_ship_sales_order",
		},
		{
			"fieldname": "custom_customer_shipping_address",
			"fieldtype": "Link",
			"options": "Address",
			"read_only": 1,
			"label": "Customer Shipping Address (Drop-ship)",
			"description": "A copy of the shipping address, taken when the Purchase Order was made. This is where the supplier delivers.",
			"insert_after": "custom_customer_billing_address",
		},
		{
			"fieldname": "custom_payment_status",
			"fieldtype": "Select",
			"label": "Payment Status",
			"options": "Unpaid\nPaid",
			"default": "Unpaid",
			"allow_on_submit": 1,
			"in_list_view": 1,
			"in_standard_filter": 1,
			"description": "Whether this purchase order has been paid. Set by hand by Purchase or Management. A PO still unpaid 180 days after its date is flagged to Management.",
			"insert_after": "custom_customer_shipping_address",
		},
		{
			"fieldname": "custom_paid_on",
			"fieldtype": "Date",
			"label": "Paid On",
			"depends_on": "eval:doc.custom_payment_status==\"Paid\"",
			"allow_on_submit": 1,
			"insert_after": "custom_payment_status",
		},
		{
			"fieldname": "custom_return_flagged",
			"fieldtype": "Check",
			"label": "Overdue Return Flagged",
			"default": "0",
			"hidden": 1,
			"allow_on_submit": 1,
			"description": "Ticked once Management has been told this PO is unpaid after 180 days, so the same PO isn't flagged again every day. Cleared when the payment status goes back to Unpaid.",
			"insert_after": "custom_paid_on",
		},
	],
	"Item": [
		{
			"fieldname": "custom_reorder_drafted",
			"fieldtype": "Check",
			"label": "Reorder Draft Made",
			"description": "Set when a draft purchase order was made for the item's current shortage, and cleared when the shortage ends.",
			"read_only": 1,
			"no_copy": 1,
			"insert_after": "lead_time_days",
		},
	],
	"Purchase Order Item": [
		{
			"fieldname": "custom_ready_qty",
			"fieldtype": "Float",
			"label": "Ready Qty (confirmed at supplier)",
			"description": "Quantity the supplier has confirmed as ready. Updated by hand as the supplier confirms.",
			"insert_after": "qty",
			"allow_on_submit": 1,
		},
	],
	"Supplier": [
		{
			"fieldname": "custom_gps_section",
			"fieldtype": "Section Break",
			"label": "GPS Coordinates",
			"insert_after": "supplier_details",
		},
		{
			"fieldname": "custom_latitude",
			"fieldtype": "Float",
			"label": "Latitude",
			"precision": "6",
			"insert_after": "custom_gps_section",
		},
		{
			"fieldname": "custom_longitude",
			"fieldtype": "Float",
			"label": "Longitude",
			"precision": "6",
			"insert_after": "custom_latitude",
		},
		{
			"fieldname": "custom_insurance_holder",
			"fieldtype": "Data",
			"label": "Insurance Holder / Policy Reference",
			"description": "The insurer a damage claim against this supplier goes to. Free text.",
			"insert_after": "custom_longitude",
		},
		{
			"fieldname": "custom_address",
			"fieldtype": "Small Text",
			"label": "Factory Address",
			"description": "The factory address, used to identify the pickup stop. Free text.",
			"insert_after": "custom_insurance_holder",
		},
		{
			"fieldname": "custom_contact_person",
			"fieldtype": "Data",
			"label": "Material-Ready Contact",
			"description": "Who to contact for vendor enquiries and material-ready follow-up. Name and/or phone.",
			"insert_after": "custom_address",
		},
		# Client finding 7.3 -- supplier contact details editable from the staff app. Plain
		# fields like Customer.custom_phone/custom_email rather than ERPNext's Contact
		# doctype, which the staff app never manages.
		{
			"fieldname": "custom_phone",
			"fieldtype": "Data",
			"label": "Phone",
			"options": "Phone",
			"insert_after": "custom_contact_person",
		},
		{
			"fieldname": "custom_email",
			"fieldtype": "Data",
			"label": "Email",
			"options": "Email",
			"insert_after": "custom_phone",
		},
		{
			"fieldname": "custom_moq_section",
			"fieldtype": "Section Break",
			"label": "MOQ (Vendor Level)",
			"insert_after": "custom_email",
		},
		{
			"fieldname": "custom_moq",
			"fieldtype": "Int",
			"label": "Stock MOQ (Boxes)",
			"description": "This supplier's own minimum stock order quantity. Used when the item has none; the site-wide default applies after it.",
			"insert_after": "custom_moq_section",
		},
		{
			"fieldname": "custom_production_moq",
			"fieldtype": "Int",
			"label": "Production MOQ (Boxes)",
			"description": "The supplier's own minimum quantity when an item has to be produced.",
			"insert_after": "custom_moq",
		},
		{
			"fieldname": "custom_msme",
			"fieldtype": "Check",
			"label": "MSME",
			"default": "0",
			"in_standard_filter": 1,
			"description": "Tick for a supplier registered as an MSME. Their unpaid purchase invoices are flagged for payment (DMS Purchase Settings sets after how many days).",
			"insert_after": "custom_production_moq",
		},
	],
	"Purchase Invoice": [
		{
			"fieldname": "custom_msme_reminded_on",
			"fieldtype": "Date",
			"label": "MSME Payment Reminder Sent On",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"insert_after": "due_date",
		},
	],
}


# BRD C.1.7's confirmed Morbi -> Bengaluru full-load fleet (Phase 1 task 1.7). Box
# capacity is left unset on purpose -- it depends on the tiles' weight, so runs are
# checked by weight against the tonnage instead (pickup_run_api._check_weight_capacity).
BRD_FLEET = [
	("Truck 43.5 T", 43.5, "Road"),
	("Truck 42 T", 42.0, "Road"),
	("Truck 41 T", 41.0, "Road"),
	("Truck 40.5 T", 40.5, "Road"),
	("Truck 35 T", 35.0, "Road"),
	("Truck 31 T", 31.0, "Road"),
	("Truck 25 T", 25.0, "Road"),
	("Container 32.5 T (Rail + Road)", 32.5, "Rail + Road"),
	("Container 31 T (Rail + Road)", 31.0, "Rail + Road"),
	("Container 28 T (Ship + Road)", 28.0, "Ship + Road"),
	("Container 31 T (Ship + Road)", 31.0, "Ship + Road"),
]


def seed_brd_fleet():
	"""Adds any BRD fleet vehicle type that's missing; never changes or removes existing ones."""
	if not frappe.get_meta("Vehicle Type").has_field("capacity_tonnes"):
		return
	for name, tonnes, mode in BRD_FLEET:
		if frappe.db.exists("Vehicle Type", name):
			continue
		frappe.get_doc(
			{"doctype": "Vehicle Type", "vehicle_type_name": name, "capacity_tonnes": tonnes, "mode": mode, "capacity_boxes": 0}
		).insert(ignore_permissions=True)


# Gap-sheet item #6 -- "What's the Unit of Measure for Total net weight in
# Purchase Order" was a real question, not a feature request: po_api.py now
# fills in each line's weight_per_unit/weight_uom (Kg) from the item's own
# Series weight, so the native total_net_weight figure is real instead of 0 --
# but the field's own label never said what unit the number it already shows
# is in. Client-side only (frm.set_df_property), not a Property Setter, since
# nothing here needs to survive a doctype-level comparison/report against the
# label text -- same "don't touch what Frappe/ERPNext owns unless the native
# label is actually wrong" bar as everywhere else in this app.
CLIENT_SCRIPTS = {
	"Purchase Order": """
frappe.ui.form.on('Purchase Order', {
	refresh: function(frm) {
		frm.set_df_property('total_net_weight', 'label', __('Total Net Weight (Kg)'));
	},
});
""",
}


DEFAULT_ENQUIRY_THRESHOLD_BOXES = 150


def seed_enquiry_threshold():
	"""A field added to an existing Single starts with no value, which here would read as "no
	threshold". Written only while it has never been saved, so 0 chosen later stays 0."""
	key = {"doctype": "DMS Purchase Settings", "field": "supplier_enquiry_threshold_qty"}
	if not frappe.db.sql("select 1 from tabSingles where doctype=%(doctype)s and field=%(field)s", key):
		frappe.db.set_single_value(key["doctype"], key["field"], DEFAULT_ENQUIRY_THRESHOLD_BOXES)


def setup_purchase():
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
	sync_client_scripts(CLIENT_SCRIPTS)
	seed_brd_fleet()
	seed_enquiry_threshold()
