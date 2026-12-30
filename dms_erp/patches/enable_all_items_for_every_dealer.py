"""Every item enabled for every dealer that has no catalog yet (client decision, 30 Dec 2026).

A dealer who already has a Dealer Catalog is left alone: that catalog was chosen by staff, and
widening it would switch back on items they deliberately left off. New items still reach it
(dealer_catalog_api.on_item_insert)."""

import frappe

from dms_erp.catalog import dealer_catalog_api


def execute():
	if not dealer_catalog_api.all_items_by_default():
		return
	for dealer in frappe.get_all("Customer", filters={"disabled": 0}, pluck="name"):
		dealer_catalog_api.enable_everything(dealer)
		frappe.db.commit()
