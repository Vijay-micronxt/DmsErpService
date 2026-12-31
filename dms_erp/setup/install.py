import frappe

from dms_erp.auth.setup import setup_auth
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase.setup import setup_purchase
from dms_erp.sales.setup import setup_sales
from dms_erp.setup.permissions import setup_permissions
from dms_erp.setup.print_formats import setup_print_formats
from dms_erp.warehouse.setup import setup_warehouse

# Frappe Roles that back the staff app's four roles (Sales / Warehouse / Purchase /
# Management), plus DMS Dealer (BRD C.13 — the separate dealer-facing portal, never
# a staff role: kept out of auth.api.STAFF_ROLES on purpose so a dealer account can
# never log into the staff app, and auth.middleware confines it to the dealer-portal
# API surface only). Prefixed with "DMS" to avoid colliding with ERPNext's own stock
# roles ("Sales User", "Purchase User", etc). desk_access=0 because these users only
# ever talk to us through the JWT API — they have no business logging into /app.
APP_ROLES = [
	"DMS Sales",
	"DMS Warehouse",
	"DMS Purchase",
	"DMS Management",
	# Pacific, 26 Oct 2026: a Finance role for BRD C.12.1's Finance dashboard and the
	# payment-side actions (claim settlement, unloading and labour payments).
	"DMS Finance",
	"DMS Dealer",
]


def show_tally_to_erp_by_default():
	from dms_erp.patches.show_tally_to_erp_by_default import execute

	execute()


def store_sales_settings_defaults():
	from dms_erp.patches.store_sales_settings_defaults import execute

	execute()


def show_item_discount_in_item_tables():
	from dms_erp.sales.setup import show_item_discount_in_item_tables as show

	show()


def after_install():
	create_app_roles()
	setup_auth()
	setup_catalog()
	setup_pricing()
	setup_warehouse()
	setup_purchase()
	setup_sales()
	setup_print_formats()
	setup_permissions()
	show_tally_to_erp_by_default()  # a new site runs no patches, so tick it here as well
	store_sales_settings_defaults()  # same reason: the Desk shows an unsaved Single's boxes unticked
	show_item_discount_in_item_tables()  # likewise: applied by patch on existing sites, here on a new one


def after_migrate():
	create_app_roles()
	setup_auth()
	setup_catalog()
	setup_pricing()
	setup_warehouse()
	setup_purchase()
	setup_sales()
	setup_print_formats()
	setup_permissions()


def create_app_roles():
	for role in APP_ROLES:
		if frappe.db.exists("Role", role):
			continue
		frappe.get_doc(
			{
				"doctype": "Role",
				"role_name": role,
				"desk_access": 0,
			}
		).insert(ignore_permissions=True)
