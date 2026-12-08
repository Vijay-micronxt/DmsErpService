"""Fills DMS Sales Settings > Freight Account from how this site already bills freight: the income
account most used for a freight or transport charge on its sales invoices. Left empty when there is
none, for someone to choose."""

import frappe


def execute():
	if frappe.db.get_single_value("DMS Sales Settings", "freight_account"):
		return
	rows = frappe.db.sql(
		"""select t.account_head
		from `tabSales Taxes and Charges` t
		inner join `tabAccount` a on a.name = t.account_head
		where t.parenttype = 'Sales Invoice' and t.docstatus = 1 and a.root_type = 'Income'
			and (a.account_name like '%%freight%%' or a.account_name like '%%transport%%')
		group by t.account_head
		order by count(*) desc
		limit 1"""
	)
	if rows:
		frappe.db.set_single_value("DMS Sales Settings", "freight_account", rows[0][0])
