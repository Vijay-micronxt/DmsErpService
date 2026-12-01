"""Client requirement 8.3 -- "Print formats need to be created, we have the option
of print but the format is blank." Purchase Order and Sales Order are ERPNext's own
native doctypes; printing them from the desk falls back to Frappe's generic default
layout (no company letterhead, no sized item table) until a real Print Format is
created for them. Created the same idempotent way as this app's custom fields/roles
(setup_purchase/create_app_roles) -- re-run on every `bench migrate`, but only when the
format is missing: the staff app prints whatever Print Format Desk has (see print_api),
so once created these belong to whoever edits them in Desk, and a migrate must not
overwrite that.
"""

import frappe

_ITEM_TABLE_CSS = """
	.pacific-print table { width: 100%; border-collapse: collapse; margin-top: 12px; }
	.pacific-print th, .pacific-print td { border: 1px solid #ccc; padding: 6px 8px; font-size: 10pt; }
	.pacific-print th { background: #f4f4f4; text-align: left; }
	.pacific-print .text-right { text-align: right; }
	.pacific-print .header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 10px; }
	.pacific-print .title { font-size: 16pt; font-weight: 700; }
	.pacific-print .meta td { border: none; padding: 1px 8px 1px 0; font-size: 10pt; }
"""

PRINT_FORMATS = {
	"Pacific Purchase Order": {
		"doc_type": "Purchase Order",
		"module": "Purchase",
		"html": (
			"<div class='pacific-print'>"
			"<div class='header'>"
			"<div><div class='title'>Purchase Order</div>"
			"<table class='meta'>"
			"<tr><td>PO No.</td><td>{{ doc.name }}</td></tr>"
			"<tr><td>Date</td><td>{{ frappe.utils.formatdate(doc.transaction_date) }}</td></tr>"
			"<tr><td>Supplier</td><td>{{ doc.supplier_name or doc.supplier }}</td></tr>"
			"<tr><td>Required By</td><td>{{ frappe.utils.formatdate(doc.schedule_date) }}</td></tr>"
			"</table></div>"
			"<div><table class='meta'>"
			"<tr><td>Company</td><td>{{ doc.company }}</td></tr>"
			"</table></div>"
			"</div>"
			"<table>"
			"<thead><tr><th>#</th><th>Item Code</th><th>Item Name</th>"
			"<th class='text-right'>Qty</th><th class='text-right'>Rate</th><th class='text-right'>Amount</th></tr></thead>"
			"<tbody>"
			"{% for row in doc.items %}"
			"<tr><td>{{ loop.index }}</td><td>{{ row.item_code }}</td><td>{{ row.item_name }}</td>"
			"<td class='text-right'>{{ row.qty }} {{ row.uom }}</td>"
			"<td class='text-right'>{{ frappe.utils.fmt_money(row.rate, currency=doc.currency) }}</td>"
			"<td class='text-right'>{{ frappe.utils.fmt_money(row.amount, currency=doc.currency) }}</td></tr>"
			"{% endfor %}"
			"</tbody>"
			"<tfoot><tr><td colspan='5' class='text-right'><b>Grand Total</b></td>"
			"<td class='text-right'><b>{{ frappe.utils.fmt_money(doc.grand_total, currency=doc.currency) }}</b></td></tr></tfoot>"
			"</table>"
			"{% if doc.custom_remarks %}<p><b>Remarks:</b> {{ doc.custom_remarks }}</p>{% endif %}"
			"</div>"
		),
	},
	"Pacific Sales Order": {
		"doc_type": "Sales Order",
		"module": "Sales",
		"html": (
			"<div class='pacific-print'>"
			"<div class='header'>"
			"<div><div class='title'>Sales Order</div>"
			"<table class='meta'>"
			"<tr><td>Order No.</td><td>{{ doc.name }}</td></tr>"
			"<tr><td>Date</td><td>{{ frappe.utils.formatdate(doc.transaction_date) }}</td></tr>"
			"<tr><td>Dealer</td><td>{{ doc.customer_name or doc.customer }}</td></tr>"
			"<tr><td>Delivery Date</td><td>{{ frappe.utils.formatdate(doc.delivery_date) }}</td></tr>"
			"<tr><td>Channel</td><td>{{ doc.custom_order_channel }}</td></tr>"
			"</table></div>"
			"<div><table class='meta'>"
			"<tr><td>Company</td><td>{{ doc.company }}</td></tr>"
			"</table></div>"
			"</div>"
			"<table>"
			"<thead><tr><th>#</th><th>Item Code</th><th>Item Name</th>"
			"<th class='text-right'>Qty</th><th class='text-right'>Rate</th><th class='text-right'>Amount</th></tr></thead>"
			"<tbody>"
			"{% for row in doc.items %}"
			"<tr><td>{{ loop.index }}</td><td>{{ row.item_code }}</td><td>{{ row.item_name }}</td>"
			"<td class='text-right'>{{ row.qty }} {{ row.uom }}</td>"
			"<td class='text-right'>{{ frappe.utils.fmt_money(row.rate, currency=doc.currency) }}</td>"
			"<td class='text-right'>{{ frappe.utils.fmt_money(row.amount, currency=doc.currency) }}</td></tr>"
			"{% endfor %}"
			"</tbody>"
			"<tfoot><tr><td colspan='5' class='text-right'><b>Grand Total</b></td>"
			"<td class='text-right'><b>{{ frappe.utils.fmt_money(doc.grand_total, currency=doc.currency) }}</b></td></tr></tfoot>"
			"</table>"
			"</div>"
		),
	},
	"Pacific Insurance Claim": {
		"doc_type": "Insurance Claim",
		"module": "Finance",
		"html": (
			"<div class='pacific-print'>"
			"<div class='header'>"
			"<div><div class='title'>Claim Voucher</div>"
			"<table class='meta'>"
			"<tr><td>Claim No.</td><td>{{ doc.name }}</td></tr>"
			"<tr><td>Filed On</td><td>{{ frappe.utils.formatdate(doc.filed_at) }}</td></tr>"
			"<tr><td>Filed By</td><td>{{ doc.filed_by }}</td></tr>"
			"<tr><td>Claim Type</td><td>{{ doc.claim_type }}</td></tr>"
			"</table></div>"
			"<div><table class='meta'>"
			"<tr><td>Supplier</td><td>{{ doc.supplier or '-' }}</td></tr>"
			"<tr><td>Insurer</td><td>{{ doc.insurer or '-' }}</td></tr>"
			"<tr><td>Status</td><td>{{ doc.status }}</td></tr>"
			"</table></div>"
			"</div>"
			"<table>"
			"<thead><tr><th>Particular</th><th class='text-right'>Amount</th></tr></thead>"
			"<tbody>"
			"<tr><td>Claim Amount</td><td class='text-right'>{{ frappe.utils.fmt_money(doc.claim_amount) }}</td></tr>"
			"<tr><td>Approved Amount</td><td class='text-right'>{{ frappe.utils.fmt_money(doc.approved_amount) if doc.approved_amount else '-' }}</td></tr>"
			"<tr><td>Settled Amount</td><td class='text-right'>{{ frappe.utils.fmt_money(doc.settled_amount) if doc.settled_amount else '-' }}</td></tr>"
			"</tbody>"
			"</table>"
			"<p><b>Settlement Mode:</b> {{ doc.settlement_mode or 'Not yet settled' }}"
			"{% if doc.settled_at %} &middot; <b>Settled On:</b> {{ frappe.utils.formatdate(doc.settled_at) }}{% endif %}</p>"
			"{% if doc.responsibility %}<p><b>Responsibility:</b> {{ doc.responsibility }}</p>{% endif %}"
			"{% if doc.stock_entry %}<p><b>Linked Stock Entry:</b> {{ doc.stock_entry }}</p>{% endif %}"
			"{% if doc.purchase_receipt %}<p><b>Linked Purchase Receipt:</b> {{ doc.purchase_receipt }}</p>{% endif %}"
			"{% if doc.remarks %}<p><b>Remarks:</b> {{ doc.remarks }}</p>{% endif %}"
			"</div>"
		),
	},
}


def setup_print_formats():
	for name, spec in PRINT_FORMATS.items():
		if frappe.db.exists("Print Format", name):
			# The html is left exactly as it is: the staff app now prints whatever Print Format Desk has, so these
			# are the client's to edit there, and overwriting them on every migrate (as this used to) would undo
			# their edits. Only the "Custom Format" tick is repaired: without it Frappe ignores the html and prints
			# its own Standard layout instead, which is how these formats came to look unused ("blank").
			if not frappe.db.get_value("Print Format", name, "custom_format"):
				frappe.db.set_value("Print Format", name, "custom_format", 1, update_modified=False)
			continue
		frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": name,
				"doc_type": spec["doc_type"],
				"module": spec["module"],
				"print_format_type": "Jinja",
				"custom_format": 1,
				"standard": "No",
				"disabled": 0,
				"html": spec["html"],
				"css": _ITEM_TABLE_CSS,
			}
		).insert(ignore_permissions=True)
