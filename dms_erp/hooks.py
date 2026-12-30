app_name = "dms_erp"
app_title = "DMS"
app_publisher = "MicroNXT"
app_description = "Distributor internal operations backend: staff auth, catalog/pricing, warehouse, purchase, finance and comms — built on top of ERPNext."
app_email = "vijay@micronxt.com"
app_license = "Proprietary"

# erpnext is required from Phase 2 onward: catalog/pricing build on ERPNext's native
# Item, Item Group, Item Price, Price List and Item Alternative doctypes rather than
# reinventing a product/pricing model, and later phases lean on Warehouse/Bin/Stock
# Ledger the same way.
required_apps = ["frappe", "erpnext"]

# The internal staff app (React/TanStack SPA) talks to this app purely over whitelisted
# JSON API methods using JWT bearer tokens. Nothing here redirects anyone into /app: no
# website_route_rules and no website hook. In Desk, one script changes how a quantity is drawn
# (boxes and pieces) and others give warehouse and pickup screens the staff app's actions,
# calling the same server methods.

app_include_js = [
	"/assets/dms_erp/js/dms_box_qty.js",
	"/assets/dms_erp/js/dms_warehouse.js",
	"/assets/dms_erp/js/dms_batch.js",
	"/assets/dms_erp/js/dms_pickup.js",
	"/assets/dms_erp/js/dms_documents.js",
	"/assets/dms_erp/js/dms_dealer_po.js",
]
doctype_list_js = {
	"Sales Order": "public/js/dms_order_list.js",
	"Sample Display Reconciliation": "public/js/dms_reconcile_samples.js",
}
doctype_js = {
	"Warehouse": "public/js/dms_warehouse_form.js",
	"Quotation": ["public/js/dms_quotation_actions.js", "public/js/dms_discounts.js", "public/js/dms_dealer_price_list.js"],
	"Product Series": ["public/js/dms_series_prices.js", "public/js/dms_series_details.js"],
	"Sales Order": ["public/js/dms_drop_ship_order.js", "public/js/dms_order_actions.js", "public/js/dms_discounts.js", "public/js/dms_dealer_price_list.js"],
	"Purchase Order": ["public/js/dms_drop_ship_purchase.js", "public/js/dms_purchase_actions.js", "public/js/dms_zero_rate.js"],
	"Purchase Receipt": "public/js/dms_zero_rate.js",
	"Item Price Proposal": "public/js/dms_status_actions.js",
	"Sample Request": "public/js/dms_status_actions.js",
	"Customer": "public/js/dms_reconcile_samples.js",
	"Display Placement Slip": "public/js/dms_status_actions.js",
	"Unloading Charge": "public/js/dms_status_actions.js",
	"Insurance Claim": "public/js/dms_status_actions.js",
	"Labour Attendance And Payment": "public/js/dms_status_actions.js",
}
extend_bootinfo = "dms_erp.catalog.box_qty.add_to_bootinfo"

# Print formats show a quantity as boxes and pieces ("5 Box 8 pcs"), not 5.888889.
jinja = {"methods": ["dms_erp.catalog.box_qty.qty_text", "dms_erp.catalog.dealer_codes.dealer_code_shown"]}

before_request = ["dms_erp.auth.middleware.authenticate_request"]
# After Frappe has resolved an API key + secret to its User (the dealer-system flow, see auth/middleware.py).
auth_hooks = ["dms_erp.auth.middleware.confine_dealer_api_key"]

# whats91's "Dealer Portal" Flow already has these bare (dot-free) names baked into
# each action.api_call node's endpoint_url (/api/method/get_item_info, not
# /api/method/dms_erp.comms.flow_api.get_item_info) -- aliasing them here means every
# new comms.flow_api endpoint works without re-pointing the Flow's own config. See
# comms/flow_api.py's own docstring for the full picture of what calls these and why.
override_whitelisted_methods = {
	"get_item_info": "dms_erp.comms.flow_api.get_item_info",
	"get_order_status": "dms_erp.comms.flow_api.get_order_status",
	"get_delivery_status": "dms_erp.comms.flow_api.get_delivery_status",
	"get_outstanding_due": "dms_erp.comms.flow_api.get_outstanding_due",
	"get_recent_orders": "dms_erp.comms.flow_api.get_recent_orders",
	"create_dealer_opportunity": "dms_erp.comms.flow_api.create_dealer_opportunity",
	# ISS-2026-00636 / MOM 3.6 -- the new "Custom Style" menu option. The Flow
	# itself doesn't have this node built yet; whoever adds it in whats91's Flow
	# Builder should point its action.api_call at this bare name (matching every
	# other node above), not the fully-dotted path.
	"create_custom_style_inquiry": "dms_erp.comms.flow_api.create_custom_style_inquiry",
	# Place Order's new "show the quotation, then confirm" step (client request, Oct
	# 2026) -- the Flow's "Create Quotation" api_call node points at this bare name.
	"create_whatsapp_quotation": "dms_erp.comms.flow_api.create_whatsapp_quotation",
}

after_install = "dms_erp.setup.install.after_install"
after_migrate = "dms_erp.setup.install.after_migrate"

# ERP -> Tally sync (Sales Invoice here; sales/tally_sync.py): the hooks below are registered on every site but
# do nothing until a manager ticks "Send ERP documents to Tally" and Sales Invoice in Tally Sync Settings (off by
# default) -- each returns before looking at anything else, and a failure in one is logged, never raised.

# Quotation before_submit -- the one gate every Quotation passes through
# regardless of how it was created, needed because the native "Create >
# Quotation" mapped-doc draft (inquiry_api.make_quotation) is a real, freely
# editable unsaved Desk form with no create_quotation call behind it at all.
# See quotation_api.guard_native_submit's own docstring for the full picture,
# including why it deliberately skips already-validated documents.
doc_events = {
	"Supplier": {"validate": "dms_erp.purchase.coordinates.check_supplier"},
	# A bay edited in ERP Desk gets the same checks and computed capacity as one saved from the staff app.
	"Warehouse": {
		"validate": "dms_erp.warehouse.bay_api.on_warehouse_validate",
		"on_update": "dms_erp.warehouse.bay_api.on_warehouse_update",
	},
	# The box thickness is worked out from the tile thickness, pieces per box and packing type (catalog/box_thickness.py).
	"Item": {
			"validate": "dms_erp.catalog.box_thickness.on_item_validate",
			# Every dealer's catalog gets the new item (catalog/dealer_catalog_api.py).
			"after_insert": "dms_erp.catalog.dealer_catalog_api.on_item_insert",
		},
		# A new dealer starts with every item enabled.
		"Customer": {"after_insert": "dms_erp.catalog.dealer_catalog_api.on_customer_insert"},
	"Sales Invoice": {
		"on_submit": "dms_erp.sales.tally_sync.on_submit",
		"on_update_after_submit": "dms_erp.sales.tally_sync.on_update_after_submit",
		"on_cancel": "dms_erp.sales.tally_sync.on_cancel",
	},
	"Delivery Note": {
		# Not ERPNext's own Create button on an order: see sales.order_api.guard_native_delivery_note.
		"before_submit": "dms_erp.sales.order_api.guard_native_delivery_note",
		"on_submit": "dms_erp.warehouse.tally_push.on_submit",
		"on_update_after_submit": "dms_erp.warehouse.tally_push.on_update_after_submit",
		"on_cancel": "dms_erp.warehouse.tally_push.on_cancel",
	},
	# The other document types that can be sent to Tally (one adapter each, see warehouse/tally_push_docs.py).
	"Payment Entry": {
		"on_submit": "dms_erp.warehouse.tally_push_docs.on_submit",
		"on_update_after_submit": "dms_erp.warehouse.tally_push_docs.on_update_after_submit",
		"on_cancel": "dms_erp.warehouse.tally_push_docs.on_cancel",
	},
	"Purchase Invoice": {
		"on_submit": "dms_erp.warehouse.tally_push_docs.on_submit",
		"on_update_after_submit": "dms_erp.warehouse.tally_push_docs.on_update_after_submit",
		"on_cancel": "dms_erp.warehouse.tally_push_docs.on_cancel",
	},
	"Purchase Receipt": {
		"on_submit": "dms_erp.warehouse.tally_push_docs.on_submit",
		"on_update_after_submit": "dms_erp.warehouse.tally_push_docs.on_update_after_submit",
		"on_cancel": "dms_erp.warehouse.tally_push_docs.on_cancel",
	},
	"Journal Entry": {
		"on_submit": "dms_erp.warehouse.tally_push_docs.on_submit",
		"on_update_after_submit": "dms_erp.warehouse.tally_push_docs.on_update_after_submit",
		"on_cancel": "dms_erp.warehouse.tally_push_docs.on_cancel",
	},
	"Stock Entry": {
		"on_submit": "dms_erp.warehouse.tally_push_docs.on_submit",
		"on_update_after_submit": "dms_erp.warehouse.tally_push_docs.on_update_after_submit",
		"on_cancel": "dms_erp.warehouse.tally_push_docs.on_cancel",
	},
	"Quotation": {
		"validate": "dms_erp.sales.payment_terms.check_desk_choice",
		"before_submit": "dms_erp.sales.quotation_api.guard_native_submit",
		# A quotation made from an inquiry that has a Dealer Purchase Order belongs to it.
		"after_insert": "dms_erp.sales.customer_po.link_po_to_quotation",
	},
	"Sales Order": {
		"validate": "dms_erp.sales.payment_terms.check_desk_choice",
		"before_submit": "dms_erp.sales.order_api.guard_native_submit",
		# The Dealer Purchase Order of the inquiry/quotation this order came from records the order and
		# gets its file linked onto it (see sales.customer_po).
		"after_insert": "dms_erp.sales.customer_po.link_po_to_order",
	},
	# Drop shipping: an order line belongs to the supplier for as long as a live purchase order carries
	# it, however that order was changed (sales/drop_ship.py).
	"Purchase Order": {
		"validate": "dms_erp.sales.drop_ship.on_po_validate",
		# A hook rather than a step in po_api, so submitting from Desk records the requirement too.
		"before_submit": "dms_erp.purchase.requirement_api.record_on_order_submit",
		"before_update_after_submit": "dms_erp.purchase.po_api.before_update_after_submit",
		"on_update_after_submit": "dms_erp.purchase.po_api.on_update_after_submit",
		"before_cancel": "dms_erp.sales.drop_ship.before_po_cancel",
		"on_update": "dms_erp.sales.drop_ship.on_po_change",
		"on_submit": "dms_erp.sales.drop_ship.on_po_change",
		"on_cancel": "dms_erp.sales.drop_ship.on_po_change",
		"after_delete": "dms_erp.sales.drop_ship.on_po_change",
	},
	# Any stock movement makes warehouse.utils.list_stock_lots_cached stale.
	"Stock Ledger Entry": {
		"after_insert": "dms_erp.warehouse.utils.clear_stock_lots_cache",
		"on_update": "dms_erp.warehouse.utils.clear_stock_lots_cache",
	},
	"Serial and Batch Bundle": {
		"on_submit": "dms_erp.warehouse.utils.clear_stock_lots_cache",
		"on_cancel": "dms_erp.warehouse.utils.clear_stock_lots_cache",
	},
}

# Cancel and amend rules (desk_rules.py) for every document the staff app gates, added alongside the
# handlers above. Names start with "_" so Frappe does not read them as hooks.
for _doctype in (
	"Quotation", "Sales Order", "Delivery Note", "Sales Invoice", "Purchase Order", "Material Request",
	"Purchase Invoice", "Purchase Receipt", "Payment Entry",
):
	_events = doc_events.setdefault(_doctype, {})
	for _event in ("before_insert", "validate", "before_submit", "on_submit", "before_cancel", "on_cancel"):
		_existing = _events.get(_event) or []
		_existing = [_existing] if isinstance(_existing, str) else _existing
		_events[_event] = [f"dms_erp.desk_rules.{_event}", *_existing]

# Freight becomes a charge with GST wherever the document is saved from (sales/freight.py).
for _doctype in ("Quotation", "Sales Order", "Delivery Note", "Sales Invoice"):
	doc_events[_doctype]["before_validate"] = [
		"dms_erp.sales.freight.before_validate",
		# The dealer's own item code, for ERP Desk (catalog/dealer_codes.py).
		"dms_erp.catalog.dealer_codes.fill_lines",
	]

# A discount typed in Desk is priced to the whole rupee, as the staff app prices it (sales/quotation_api.py).
doc_events["Quotation"]["before_validate"].append("dms_erp.sales.quotation_api.round_discounted_rates")

doc_events.setdefault("Inquiry", {})["before_validate"] = "dms_erp.catalog.dealer_codes.fill_lines"
# An item a dealer wants and we have none of is asked about with its supplier (purchase/supplier_enquiry.py).
doc_events["Inquiry"]["on_update"] = "dms_erp.purchase.supplier_enquiry.on_inquiry_update"

# BRD C.4.1: nobody is told a draft reorder plan needs review -- a daily digest to
# the purchase team is the smallest fix that closes that gap (see reorder_api.py).
# BRD C.1.4: dealer price-tier classification is recomputed nightly from confirmed
# Sales Order value, not maintained by hand (see pricing/dealer_classification.py).
# BRD C.10.5: opted-in Series get their items' discontinuation status advanced
# automatically once idle/store/sales signals all breach that Series' thresholds
# (see catalog/withdrawal_api.py) -- a no-op for every Series that hasn't opted in.
# BRD C.10.2: every Active Display Placement Slip gets a WhatsApp nudge once it
# crosses the next 3/6/12-month monitoring interval (see catalog/sample_api.py).
# BRD C.3.2: a delayed supplier PO that threatens an open order's own delivery
# date flags that order line and notifies its salesperson + Management (see
# sales/delivery_risk.py) -- a no-op for every item with no delayed supply.
# BRD C.8.2: a no-op every day except 31 Mar/1 Apr, when it notifies Finance/
# Management of claims still pending year-end reconciliation (see
# finance/claims_api.py's module docstring for why this stops short of posting
# an actual journal).
# Frappe's Log Settings clears these on a schedule: successes and skipped rows after 90 days; a failure or
# an unplaced voucher stays until it is fixed (see TallySyncLog.clear_old_logs).
default_log_clearing_doctypes = {"Tally Sync Log": 90}

scheduler_events = {
	"cron": {
		# Drafts a purchase order soon after an item turns Critical or High (purchase/reorder_drafts.py).
		"*/5 * * * *": ["dms_erp.purchase.reorder_drafts.create_urgent_reorder_drafts"],
	},
	"daily": [
		"dms_erp.purchase.reorder_api.notify_reorder_review",
		"dms_erp.pricing.dealer_classification.recompute_dealer_classifications",
		"dms_erp.catalog.withdrawal_api.evaluate_product_withdrawals",
		"dms_erp.catalog.sample_api.send_display_monitoring_reminders",
		"dms_erp.purchase.po_api.flag_overdue_unpaid_pos",
		"dms_erp.purchase.msme.send_msme_payment_reminders",
		# MOM §3.7 -- 3-month dealer inactivity flag + notification (sales/dealer_activity.py).
		"dms_erp.sales.dealer_activity.flag_inactive_dealers",
		# ISS-2026-00635 -- day-20 reminder / past-21-days review flag on open Sales Orders.
		"dms_erp.sales.reservation.review_reservations",
		"dms_erp.sales.delivery_risk.review_delivery_risk",
		"dms_erp.finance.claims_api.notify_year_end_claim_reconciliation",
	],
	# MOM §3.7 -- "every month, the system will generate a list of active dealer numbers."
	"monthly": [
		"dms_erp.sales.dealer_activity.notify_active_dealer_numbers",
	],
}
