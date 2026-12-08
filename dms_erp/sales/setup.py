"""Quotation and Sales Order are ERPNext's own native doctypes — no custom doctype
needed for either. Only the handful of Pacific-specific attributes they have no
equivalent for become Custom Fields:

- Quotation: the markup % applied over the approved dealer price (BRD §7.6 retail
  markup), and freight (kept as a plain field rather than wired into Sales Taxes and
  Charges, since that needs a GL account this app can't assume exists on every site).
- Sales Order: a warehouse-fulfillment stage (Confirmed -> Picking -> Ready to
  Dispatch -> Dispatched -> Delivered/Cancelled) that's a distinct, manually-advanced
  operational flow layered on top of — not derived from — ERPNext's own
  delivery/billing status, plus a structured stage-history log (no equivalent to a
  queryable, typed timeline in core Frappe) and a vehicle/source-document reference.
- Both: `custom_order_channel` (Phase 15, BRD "Retail vs bulk report"). Before this,
  every Quotation/Order in the app was *implicitly* retail — the reorder engine's own
  docstring already claimed "retail/sub-dealer channel only (bulk/project orders
  excluded per BRD §12.1)", but nothing actually tagged an order as bulk, so nothing
  was really being excluded. This field is what makes that claim true, and is what a
  Retail vs Bulk report groups by. Defaults to Retail, matching every order created
  before this field existed.
- Quotation Item: `custom_delivery_date`, a per-line delivery date (BRD C.3.1 --
  "delivery date... maintained item-wise"). Unlike Sales Order Item, ERPNext's own
  Quotation Item has no native `delivery_date` field to reuse -- quotation_api.py
  used to read/write `row.delivery_date` on Quotation Item rows anyway, which raised
  a genuine AttributeError the moment a document was reloaded from the database
  (frappe.get_doc's freshly-loaded child rows only carry attributes for real,
  meta-defined fields) -- e.g. every `update_quotation_line_qty` call, since that
  reloads the doc before touching any line.
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from dms_erp.catalog.utils import ORDER_UOMS
from dms_erp.pricing.dealer_classification import (
	DEALER_CLASSIFICATION_STANDARD,
	DEALER_CLASSIFICATIONS,
)
from dms_erp.sales.order_channel import seed_masters
from dms_erp.setup.client_scripts import sync_client_scripts

ORDER_STAGES = ["Confirmed", "Picking", "Ready to Dispatch", "Dispatched", "Delivered", "Cancelled"]
ORDER_EVENT_STAGES = ["Created"] + ORDER_STAGES
ORDER_SOURCE_TYPES = ["Inquiry", "Quotation", "Direct"]
DELIVERY_MODES = ["Our Transporter", "Dealer Own Vehicle"]

CUSTOM_FIELDS = {
	# Marks the one charge row sales/freight.py keeps in step with the document's Freight field.
	"Sales Taxes and Charges": [
		{
			"fieldname": "custom_dms_freight",
			"fieldtype": "Check",
			"label": "Freight Charge",
			"hidden": 1,
			"insert_after": "description",
		},
	],
	"Delivery Note": [
		{"fieldname": "custom_freight", "fieldtype": "Currency", "label": "Freight", "description": "Before GST.", "insert_after": "taxes_and_charges", "print_hide": 1},
	],
	"Payment Terms Template": [
		{
			"fieldname": "custom_advance_pct",
			"fieldtype": "Percent",
			"label": "Advance Required (%)",
			"description": "Percentage of an order's total that must be received before it can move to Ready to Dispatch. 0 means no advance is needed (credit terms).",
			"insert_after": "template_name",
		},
	],
	"Quotation": [
		{
			"fieldname": "dms_quotation_section",
			"fieldtype": "Section Break",
			"label": "DMS Pricing",
			"insert_after": "valid_till",
		},
		{"fieldname": "custom_markup_pct", "fieldtype": "Percent", "label": "Retail Markup %", "insert_after": "dms_quotation_section"},
		{
			"fieldname": "custom_freight",
			"fieldtype": "Currency",
			"label": "Freight",
			"description": "Before GST. Added to the taxes table as a charge, with GST on it.",
			# The charge row already prints it, among the taxes.
			"print_hide": 1,
			"insert_after": "custom_markup_pct",
		},
		{
			"fieldname": "custom_delivery_pincode",
			"fieldtype": "Data",
			"label": "Delivery Pincode",
			"description": "Delivery pincode. Used to suggest a freight rate from the transport rate zones that cover it; the suggestion is never applied automatically.",
			"insert_after": "custom_freight",
		},
		{"fieldname": "custom_inquiry", "fieldtype": "Link", "label": "Source Inquiry", "options": "Inquiry", "insert_after": "custom_delivery_pincode"},
		{
			"fieldname": "custom_order_channel",
			"fieldtype": "Link",
			"label": "Channel",
			"options": "Order Channel",
			"default": "Retail",
			"in_list_view": 1,
			"in_standard_filter": 1,
			"insert_after": "custom_inquiry",
		},
	],
	"Sales Order": [
		{"fieldname": "custom_freight", "fieldtype": "Currency", "label": "Freight", "description": "Before GST.", "insert_after": "taxes_and_charges", "print_hide": 1},
		{"fieldname": "custom_delivery_pincode", "fieldtype": "Data", "label": "Delivery Pincode", "insert_after": "custom_freight"},
		{
			"fieldname": "dms_fulfillment_section",
			"fieldtype": "Section Break",
			"label": "DMS Fulfillment",
			"insert_after": "delivery_date",
		},
		{
			"fieldname": "custom_fulfillment_stage",
			"fieldtype": "Select",
			"label": "Fulfillment Stage",
			"options": "\n".join(ORDER_STAGES),
			"default": "Confirmed",
			"in_list_view": 1,
			"in_standard_filter": 1,
			"insert_after": "dms_fulfillment_section",
			"allow_on_submit": 1,
			# Moved only through order_api.advance_order_stage, which applies the cancel
			# approval (BRD C.11) and the advance gate (C.3.4); editable in Desk it skipped both.
			"read_only": 1,
		},
		{
			"fieldname": "custom_vehicle",
			"fieldtype": "Data",
			"label": "Vehicle",
			"description": "Lorry number, the main search key for outward shipments.",
			"search_index": 1,
			# A Sales Order is submitted (docstatus=1) by the time its vehicle is actually
			# known -- without this, Frappe's UpdateAfterSubmitError blocks setting it at
			# dispatch time at all (confirmed directly: advance_order_stage's new vehicle=
			# param threw exactly this before the flag was added).
			"allow_on_submit": 1,
			"insert_after": "custom_fulfillment_stage",
		},
		{
			"fieldname": "custom_driver_mobile",
			"fieldtype": "Data",
			"label": "Driver Mobile",
			"description": "The driver's mobile number. Can be used to search outward shipments, like the vehicle number.",
			"search_index": 1,
			"allow_on_submit": 1,
			"insert_after": "custom_vehicle",
		},
		{
			"fieldname": "custom_delivery_mode",
			"fieldtype": "Select",
			"label": "Who Carries It",
			"options": "\n".join(["", *DELIVERY_MODES]),
			"description": "Our transporter (picked from the Transporter master) or the dealer collecting with their own vehicle -- without this the order only ever knew a free-text vehicle number.",
			"allow_on_submit": 1,
			"insert_after": "custom_driver_mobile",
		},
		{
			"fieldname": "custom_outward_transporter",
			"fieldtype": "Link",
			"options": "Transporter",
			"label": "Outward Transporter",
			"allow_on_submit": 1,
			"insert_after": "custom_delivery_mode",
		},
		{
			"fieldname": "custom_lr_no",
			"fieldtype": "Data",
			"label": "LR Number",
			"allow_on_submit": 1,
			"insert_after": "custom_outward_transporter",
		},
		{"fieldname": "dms_fulfillment_column_break", "fieldtype": "Column Break", "insert_after": "custom_lr_no"},
		{"fieldname": "custom_source_type", "fieldtype": "Select", "label": "Source Type", "options": "\n".join(ORDER_SOURCE_TYPES), "insert_after": "dms_fulfillment_column_break"},
		{"fieldname": "custom_source_ref", "fieldtype": "Data", "label": "Source Reference", "insert_after": "custom_source_type"},
		{
			"fieldname": "custom_stage_history",
			"fieldtype": "Table",
			"label": "Stage History",
			"options": "Order Stage Event",
			"insert_after": "custom_source_ref",
			"allow_on_submit": 1,
		},
		{
			"fieldname": "custom_order_channel",
			"fieldtype": "Link",
			"label": "Channel",
			"options": "Order Channel",
			"default": "Retail",
			"in_list_view": 1,
			"in_standard_filter": 1,
			"insert_after": "custom_stage_history",
		},
		{
			"fieldname": "custom_advance_confirmed",
			"fieldtype": "Check",
			"label": "Advance Payment Confirmed",
			"default": "0",
			# Set only by order_api.confirm_advance_payment (Management only); editable in
			# Desk it let anyone open the dispatch gate (BRD C.3.4).
			"read_only": 1,
			"description": "Ticked by Management to confirm the advance for this order. The order cannot move to Ready to Dispatch until it is ticked.",
			"insert_after": "custom_order_channel",
		},
		# ISS-2026-00711 (originally ISS-2026-00635) -- set once each by
		# sales.reservation.review_reservations (daily); see that module for the
		# window. Read-only: they record what the job did, nobody edits them by hand.
		{
			"fieldname": "custom_reservation_reminder_sent_on",
			"fieldtype": "Date",
			"label": "Reservation Reminder Sent On",
			"read_only": 1,
			"allow_on_submit": 1,
			"insert_after": "custom_advance_confirmed",
		},
		{
			# Fieldname kept from ISS-2026-00635 (renaming a live custom field needs a
			# data-migration patch for no behavioural gain) -- the label is what
			# actually changed, since ISS-2026-00711 replaced "flag for review" with
			# an actual auto-cancel.
			"fieldname": "custom_reservation_flagged_on",
			"fieldtype": "Date",
			"label": "Reservation Auto-Cancelled On",
			"read_only": 1,
			"allow_on_submit": 1,
			"in_standard_filter": 1,
			"insert_after": "custom_reservation_reminder_sent_on",
		},
	],
	"Sales Order Item": [
		{
			"fieldname": "custom_drop_ship_added",
			"fieldtype": "Check",
			"label": "Supplier Delivery Added After Submit",
			"description": "Set when a supplier delivery order was raised for this line, so the line returns to the warehouse if that order is removed.",
			"read_only": 1,
			"hidden": 1,
			"no_copy": 1,
			"insert_after": "delivered_by_supplier",
		},
		# BRD C.3.2 -- set once by sales.delivery_risk.review_delivery_risk (daily) when
		# a delayed supplier PO line threatens this specific line's own delivery_date.
		# Per-line, not header like custom_reservation_flagged_on above, because
		# delivery_date and delay risk both vary per line on a multi-item order.
		# Read-only, never cleared, so the same at-risk line isn't re-notified every day
		# it stays open.
		{
			"fieldname": "custom_delivery_risk_flagged_on",
			"fieldtype": "Date",
			"label": "Delivery Risk Flagged On",
			"read_only": 1,
			"allow_on_submit": 1,
			"insert_after": "delivery_date",
		},
		# Sheet 7.8 -- the qty/unit the line was actually entered in, when it wasn't
		# Box (see catalog.utils.normalize_order_line_uoms). `qty` itself always stays
		# in boxes; these are display-only, so a dealer/staff screen can show "50 Sqft
		# (~4 boxes)" instead of just the converted box count.
		{
			"fieldname": "custom_entered_qty",
			"fieldtype": "Float",
			"label": "Entered Qty",
			"insert_after": "custom_delivery_risk_flagged_on",
		},
		{
			"fieldname": "custom_entered_uom",
			"fieldtype": "Select",
			"label": "Entered UOM",
			"options": "\n".join(ORDER_UOMS),
			"insert_after": "custom_entered_qty",
		},
		# ISS-2026-00678 -- carried from Inquiry.damaged_stock (quotation_api._priced_items),
		# same fieldname as Quotation Item's own below so ERPNext's native Quotation->Sales
		# Order mapper copies it across with no extra glue code (see quotation_api.
		# _convert_to_order's comment on custom_delivery_date for the one field that DOES
		# need that, precisely because its name differs across the two doctypes -- this one
		# doesn't). Read by picking_api.ensure_pick_tasks to route the line to a Damages Bay.
		{
			"fieldname": "custom_damaged_stock",
			"fieldtype": "Check",
			"label": "Damaged Stock",
			"default": "0",
			"insert_after": "custom_entered_uom",
		},
		# ISS-2026-00712 -- a dealer's own batch choice at order time (dealer_portal_api.
		# get_catalog's `batch` search / _catalog_entry's topBatches feed the picker this
		# comes from). Left unset ("Auto"), order_api._resolve_delivery_picks draws
		# whatever batch(es) are on hand, largest lot first, same as before this field
		# existed -- this only ever narrows that choice, never widens it.
		{
			"fieldname": "custom_preferred_batch_no",
			"fieldtype": "Link",
			"label": "Preferred Batch",
			"options": "Batch",
			"insert_after": "custom_damaged_stock",
		},
	],
	"Sales Invoice": [
		{"fieldname": "custom_freight", "fieldtype": "Currency", "label": "Freight", "description": "Before GST.", "insert_after": "taxes_and_charges", "print_hide": 1},
		{
			"fieldname": "custom_order_channel",
			"fieldtype": "Link",
			"label": "Channel",
			"options": "Order Channel",
			"default": "Retail",
			"in_list_view": 1,
			"in_standard_filter": 1,
			"insert_after": "due_date",
			"description": "Retail, Bulk or Project. Copied from the Sales Order when the invoice is made. Invoices brought in from Tally don't have it and count as Retail.",
		},
		{
			"fieldname": "custom_clubbed_orders",
			"fieldtype": "Table",
			"label": "Clubbed Orders",
			"options": "Invoice Clubbed Order",
			"insert_after": "custom_order_channel",
			"description": "The billing and shipping address of every Sales Order billed together on this invoice. The invoice itself can show only one address, so the others are kept here. Empty for an invoice raised from a single order.",
		},
	],
	"Quotation Item": [
		{
			"fieldname": "custom_delivery_date",
			"fieldtype": "Date",
			"label": "Delivery Date",
			"insert_after": "discount_percentage",
		},
		{
			"fieldname": "custom_entered_qty",
			"fieldtype": "Float",
			"label": "Entered Qty",
			"insert_after": "custom_delivery_date",
		},
		{
			"fieldname": "custom_entered_uom",
			"fieldtype": "Select",
			"label": "Entered UOM",
			"options": "\n".join(ORDER_UOMS),
			"insert_after": "custom_entered_qty",
		},
		# ISS-2026-00678 -- see Sales Order Item's own custom_damaged_stock above; same
		# fieldname on both so ERPNext's native mapper carries it to the Sales Order line.
		{
			"fieldname": "custom_damaged_stock",
			"fieldtype": "Check",
			"label": "Damaged Stock",
			"default": "0",
			"insert_after": "custom_entered_uom",
		},
		# ISS-2026-00712 -- see Sales Order Item's own custom_preferred_batch_no above;
		# same fieldname on both so ERPNext's native mapper carries it to the Sales
		# Order line on convert_to_order with no extra glue.
		{
			"fieldname": "custom_preferred_batch_no",
			"fieldtype": "Link",
			"label": "Preferred Batch",
			"options": "Batch",
			"insert_after": "custom_damaged_stock",
		},
	],
	"Opportunity": [
		{
			"fieldname": "custom_dms_inquiry",
			"fieldtype": "Link",
			"label": "Source Inquiry (DMS)",
			"options": "Inquiry",
			"read_only": 1,
			"insert_after": "customer_name",
			"description": "The DMS Inquiry this Opportunity was created from. Set once when it is created and not updated afterwards; later changes to the Inquiry's status don't appear here.",
		},
	],
	"Customer": [
		{
			"fieldname": "dms_classification_section",
			"fieldtype": "Section Break",
			"label": "DMS Dealer Classification",
			"insert_after": "customer_details",
		},
		{
			"fieldname": "custom_dealer_classification",
			"fieldtype": "Select",
			"label": "Dealer Classification",
			"options": "\n".join(DEALER_CLASSIFICATIONS),
			"default": DEALER_CLASSIFICATION_STANDARD,
			"in_list_view": 1,
			"in_standard_filter": 1,
			"description": "The dealer's price tier, based on sales volume and recalculated every night. Manual changes are overwritten on the next run.",
			"insert_after": "dms_classification_section",
		},
		{
			"fieldname": "custom_dealer_type",
			"fieldtype": "Link",
			"label": "Dealer Type",
			"options": "Dealer Type",
			"default": "Retail",
			"description": "Sets the default order channel for this dealer's quotations and orders when none is chosen. Set by hand; never recalculated.",
			"insert_after": "custom_dealer_classification",
		},
		{
			"fieldname": "custom_salesperson",
			"fieldtype": "Link",
			"label": "Salesperson",
			"options": "User",
			"description": "The salesperson who owns this dealer relationship.",
			"insert_after": "custom_dealer_type",
		},
		{
			"fieldname": "custom_phone",
			"fieldtype": "Data",
			"label": "Phone",
			"description": "The dealer's phone number. Used to log in to the dealer portal (the OTP is sent here).",
			"insert_after": "custom_salesperson",
		},
		{
			"fieldname": "custom_phone_role",
			"fieldtype": "Select",
			"label": "Phone Role",
			"options": "\nDealer Accounts\nDealer Sales",
			"description": "What the person on the main phone can do in the dealer portal. Empty counts as Dealer Accounts. Each role's permissions are ticked in DMS Sales Settings; extra numbers carry their own role below.",
			"insert_after": "custom_phone",
		},
		# Client requirement 8.9 -- several people at one dealer enquire from their own
		# phones. Every number here works for OTP login and WhatsApp exactly like
		# custom_phone (phone_utils.dealer_for_phone checks both).
		{
			"fieldname": "custom_additional_phones",
			"fieldtype": "Table",
			"label": "Additional Phone Numbers",
			"options": "Dealer Phone",
			"insert_after": "custom_phone",
		},
		{
			"fieldname": "custom_price_visible",
			"fieldtype": "Check",
			"label": "Show Price in Dealer Portal",
			"default": "1",
			"description": "Untick to hide prices from this dealer's catalog and item pages in the dealer portal. Staff screens always show prices.",
			"insert_after": "custom_phone",
		},
		{
			"fieldname": "custom_email",
			"fieldtype": "Data",
			"options": "Email",
			"label": "Email",
			"description": "The dealer's email, used for follow-ups and as a second dealer-portal login once the dealer sets a password. Must be unique across dealers.",
			"insert_after": "custom_price_visible",
		},
		{
			"fieldname": "custom_out_of_station",
			"fieldtype": "Check",
			"label": "Out of Station",
			"default": "0",
			"description": "Tick for a dealer far from the warehouse who should get at least Master Dealer pricing. Set by staff.",
			"insert_after": "custom_email",
		},
		{
			"fieldname": "custom_msme",
			"fieldtype": "Check",
			"label": "MSME",
			"default": "0",
			"in_standard_filter": 1,
			"description": "Tick for a dealer registered as an MSME.",
			"insert_after": "custom_out_of_station",
		},
		{
			"fieldname": "custom_gstin",
			"fieldtype": "Data",
			"label": "GSTIN",
			"description": "Dealer's GST registration number. Free text, not validated against the GSTIN checksum format.",
			"insert_after": "custom_out_of_station",
		},
		{
			"fieldname": "custom_address",
			"fieldtype": "Small Text",
			"label": "Address",
			"description": "Dealer's business address.",
			"insert_after": "custom_gstin",
		},
		{
			"fieldname": "custom_last_activity_on",
			"fieldtype": "Date",
			"label": "Last Activity On",
			"read_only": 1,
			"description": "The dealer's latest Sales Order, Sales Invoice (including Tally history), Inquiry or incoming WhatsApp message. Updated daily; not edited by hand.",
			"insert_after": "custom_address",
		},
		{
			"fieldname": "custom_inactive",
			"fieldtype": "Check",
			"label": "Inactive",
			"default": "0",
			"read_only": 1,
			"in_list_view": 1,
			"in_standard_filter": 1,
			"description": "Ticked when the dealer has had no activity for the number of days set in DMS Sales Settings (90 by default). It is only a flag: nothing is blocked, and it clears itself the next day the dealer is active.",
			"insert_after": "custom_last_activity_on",
		},
	],
}


# ERP -> Tally sync (see sales/tally_sync.py). Everything but the opt-in tick is written
# only by the sync itself, hence read-only + allow_on_submit. NOT created on migrate
# while the sync is disabled (see hooks.py) -- deliberately kept out of CUSTOM_FIELDS so
# a live site gets no Tally fields at all until it's switched on.
TALLY_SYNC_CUSTOM_FIELDS = {
	"Sales Invoice": [
		{
			"fieldname": "sync_to_tally",
			"fieldtype": "Check",
			"label": "Sync to Tally",
			"default": "0",
			"allow_on_submit": 1,
			"description": "Send this invoice to Tally as a Sales voucher once it is submitted (re-tick after a failure to retry).",
			"insert_after": "due_date",
		},
		{
			"fieldname": "tally_sync_status",
			"fieldtype": "Select",
			"label": "Tally Sync Status",
			"options": "\nPending\nSynced\nFailed\nSkipped",
			"read_only": 1,
			"allow_on_submit": 1,
			"in_standard_filter": 1,
			# The agent looks for "Pending" every minute (tally_sync.get_pending_invoices and its siblings);
			# without an index each look is a full scan of the document table.
			"search_index": 1,
			"no_copy": 1,
			"depends_on": "eval:doc.sync_to_tally || doc.tally_sync_status",
			"insert_after": "sync_to_tally",
		},
		{
			"fieldname": "tally_synced_voucher_no",
			"fieldtype": "Data",
			"label": "Tally Voucher (synced)",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"depends_on": "eval:doc.tally_synced_voucher_no",
			"insert_after": "tally_sync_status",
		},
		{
			"fieldname": "tally_synced_on",
			"fieldtype": "Datetime",
			"label": "Synced to Tally On",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"depends_on": "eval:doc.tally_synced_on",
			"insert_after": "tally_synced_voucher_no",
		},
		{
			"fieldname": "tally_sync_error",
			"fieldtype": "Small Text",
			"label": "Tally Sync Message",
			"read_only": 1,
			"allow_on_submit": 1,
			"no_copy": 1,
			"depends_on": "eval:doc.tally_sync_error",
			"insert_after": "tally_synced_on",
		},
	],
}


# Gap-sheet item #10 (native-Desk audit, 6 Nov 2026): custom_stage_history and
# custom_driver_mobile have no visibility condition at all (see their own
# CUSTOM_FIELDS entries above) -- they show up editable on the brand-new "New
# Sales Order" Desk form, which confused staff since both are only ever actually
# set later, by the staff app's own dispatch flow (order_api.advance_order_stage),
# never meant to be hand-filled at creation time. Hidden here until the order
# document actually exists -- `frm.is_new()` is false the instant it's first
# saved, same moment advance_order_stage's own flow could plausibly start writing
# to them. A Client Script, not a Custom Field property, because "hide only while
# new" needs to re-evaluate on the client as the form's own state changes --
# Custom Field's own `hidden` is a static, one-time property.
CLIENT_SCRIPTS = {
	# 6 Nov 2026 -- "same as the staff workflow" ask: the staff app invoices a
	# Dispatched/Delivered order via order_api.create_sales_invoice (Dispatched/
	# Delivered + not already fully billed -- see that function's own gate);
	# ERPNext's native "Get Items From > Sales Order" Create button on Sales
	# Invoice only ever shows on a brand-new, empty Sales Invoice (docstatus 0),
	# which nothing in this app's own flow ever leaves lying around for staff to
	# find -- the invoices this app creates are drafts raised from the
	# order. This is that same action, reachable from the Sales Order's own form
	# instead, through the real gated function rather than a raw item-mapper
	# that would skip the Dispatched/Delivered and already-fully-billed checks.
	"Sales Order": """
frappe.ui.form.on('Sales Order', {
	refresh: function(frm) {
		frm.toggle_display('custom_stage_history', !frm.is_new());
		frm.toggle_display('custom_driver_mobile', !frm.is_new());
		if (
			frm.doc.docstatus === 1
			&& ['Dispatched', 'Delivered'].includes(frm.doc.custom_fulfillment_stage)
			&& !['Fully Billed', 'Closed'].includes(frm.doc.billing_status)
		) {
			frm.add_custom_button(__('Sales Invoice'), function() {
				frappe.call({
					method: 'dms_erp.sales.order_api.create_sales_invoice',
					args: { order: frm.doc.name },
					freeze: true,
					freeze_message: __('Creating invoice...'),
					callback: function(r) {
						if (r.message && r.message.id) {
							frappe.set_route('Form', 'Sales Invoice', r.message.id);
						}
					},
				});
			}, __('Create'));
		}
	},
});
""",
	"Quotation": """
frappe.ui.form.on('Quotation', {
	// 6 Nov 2026 -- the native "Create > Quotation" mapped-doc draft
	// (inquiry_api.make_quotation) starts every line's price_list_rate at 0%
	// markup; this is what makes the number on screen track Markup % as staff
	// edit it, same math quotation_api._priced_items uses, without duplicating
	// that formula here (quotation_api.price_preview does the actual
	// calculation). Only on an unsaved draft -- once submitted, custom_markup_pct
	// is locked (no allow_on_submit) and this would be recomputing a rate that
	// can no longer change anyway.
	custom_markup_pct: function(frm) {
		if (!frm.is_new()) return;
		(frm.doc.items || []).forEach(function(row) {
			frappe.call({
				type: 'GET',
				method: 'dms_erp.sales.quotation_api.price_preview',
				args: { dealer: frm.doc.party_name, item: row.item_code, markup_pct: frm.doc.custom_markup_pct || 0 },
				callback: function(r) {
					if (r.message != null) {
						frappe.model.set_value(row.doctype, row.name, 'price_list_rate', r.message);
					}
				},
			});
		});
	},
	refresh: function(frm) {
		// "Same as the staff workflow" ask: ERPNext's own "Get Items From"
		// menu here only ever offers "Opportunity" (erpnext's own hardcoded
		// default) -- this app's real demand-signal doctype is Inquiry, not
		// Opportunity (see inquiry_api's own module docstring on why
		// Opportunity is only ever a one-way, create-time mirror). "Inquiry"
		// alongside it reuses inquiry_api.make_quotation as the mapper, the
		// same multi-select merge create_quotation's own `inquiries` list
		// already supports, just reachable from this side too now.
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__('Inquiry'), function() {
				erpnext.utils.map_current_doc({
					method: 'dms_erp.sales.inquiry_api.make_quotation',
					source_doctype: 'Inquiry',
					target: frm,
					// `setters` is NOT optional -- frappe.ui.form.MultiSelectDialog's own
					// get_primary_filters() does `$.isArray(this.setters) ? ... :
					// Object.keys(this.setters).forEach(...)`; omitting it left
					// this.setters undefined, so Object.keys(undefined) threw inside the
					// dialog's own constructor -- the whole dialog crashed before it
					// could render, with no visible error. Every native caller of this
					// function always passes one; Dealer narrows the picker to one
					// dealer's own open Inquiries, same as Sales Order's native
					// "Get Items From > Quotation" narrows by Customer.
					setters: [
						{
							label: __('Dealer'),
							fieldname: 'dealer',
							fieldtype: 'Link',
							options: 'Customer',
							default: frm.doc.party_name || undefined,
						},
					],
					get_query_filters: {
						status: ['not in', ['Converted to Order', 'Rejected', 'Mapped to PO', 'Closed']],
					},
				});
			}, __('Get Items From'));
		}
		// The staff app's own "Convert to Order" (quotation_api.convert_to_order,
		// credit-limit gated, BRD C.11 trigger #1) had no native-Desk equivalent
		// at all -- staff had to leave Desk and use the staff app for this one
		// step. Same function, same gate, just reachable here too now.
		if (frm.doc.docstatus === 1 && !['Ordered', 'Lost', 'Cancelled', 'Expired'].includes(frm.doc.status)) {
			frm.add_custom_button(__('Order'), function() {
				frappe.call({
					method: 'dms_erp.sales.quotation_api.convert_to_order',
					args: { quotation: frm.doc.name },
					freeze: true,
					freeze_message: __('Creating order...'),
					callback: function(r) {
						if (r.message && r.message.id) {
							frappe.set_route('Form', 'Sales Order', r.message.id);
						} else if (r.message && r.message.approvalRequired) {
							frappe.msgprint(__('This order would exceed the dealer\\'s credit limit -- a Management approval request has been queued.'));
						}
					},
				});
			}, __('Create'));
		}
	},
});
""",
}
# Gap-sheet items #1/#8 -- native Desk already has a "Create Quotation"/"Create
# Order" action (dms_erp/sales/doctype/inquiry/inquiry.js, from an earlier
# session). Neither uses a dialog any more (6 Nov 2026 -- matching ERPNext's
# own Opportunity -> Quotation, at the user's explicit request): both open a
# real, unsaved, editable form via frappe.model.open_mapped_doc /
# inquiry_api.make_quotation/make_order, with addresses defaulted the same way
# inside those mappers. See quotation_api.guard_native_submit / order_api.
# guard_native_submit for where the address/discount/channel checks
# create_quotation/create_order normally do up front instead happen for this
# path -- at Submit, since nothing stops staff editing the draft first.


def setup_sales():
	# The channel / dealer type masters first: the Link fields below point at them, and every
	# existing document's channel ("Retail", "Bulk", "Project") must already be a valid entry.
	seed_masters()
	create_custom_fields(CUSTOM_FIELDS, ignore_validate=True)
	sync_client_scripts(CLIENT_SCRIPTS)
