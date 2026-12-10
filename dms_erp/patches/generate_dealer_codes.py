"""Rows made before codes were generated hold the item's own code as a placeholder. Give each of
them the dealer code it should have had."""

import frappe

from dms_erp.catalog import dealer_codes


def execute():
	rows = frappe.db.sql(
		"""select customer_name as dealer, parent as item from `tabItem Customer Detail`
		where parenttype = 'Item' and ref_code = parent and ifnull(customer_name, '') != ''
		order by creation""",
		as_dict=True,
	)
	items_by_dealer: dict[str, list[str]] = {}
	for row in rows:
		items_by_dealer.setdefault(row.dealer, []).append(row.item)
	for dealer, items in items_by_dealer.items():
		dealer_codes.ensure_rows(dealer, items)
