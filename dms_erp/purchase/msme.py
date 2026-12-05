"""Payment reminders for suppliers registered as MSMEs.

An unpaid, submitted purchase invoice from a supplier ticked MSME is flagged once, a set number of
days after the supplier's own invoice date (the posting date where that was never entered). "Unpaid"
is what the ERP knows: the invoice's outstanding amount. A payment recorded only in Tally and not in
the ERP leaves the invoice outstanding here, so the reminder says to check before paying.

Each invoice is stamped with the day it was flagged, which is the record that it was done and what
stops it being raised again. One notification per supplier, not per invoice: switching this on over
an existing ledger would otherwise bury everyone.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, fmt_money, formatdate, getdate, today

DEFAULT_MSME_REMINDER_DAYS = 30
NOTIFY_ROLES = ["Accounts User", "Accounts Manager", "DMS Management"]


def reminder_days() -> int:
	return cint(frappe.db.get_single_value("DMS Purchase Settings", "msme_reminder_days")) or DEFAULT_MSME_REMINDER_DAYS


def due_invoices() -> list:
	"""MSME invoices that have reached the reminder day, are still unpaid and have not been flagged."""
	suppliers = frappe.get_all("Supplier", filters={"custom_msme": 1}, pluck="name")
	if not suppliers:
		return []
	cutoff = getdate(add_days(today(), -reminder_days()))
	rows = frappe.get_all(
		"Purchase Invoice",
		filters={
			"supplier": ["in", suppliers],
			"docstatus": 1,
			"is_return": 0,
			"outstanding_amount": [">", 0],
			"custom_msme_reminded_on": ["is", "not set"],
		},
		fields=["name", "supplier", "supplier_name", "bill_no", "bill_date", "posting_date", "outstanding_amount"],
		order_by="posting_date asc",
	)
	return [r for r in rows if getdate(r.bill_date or r.posting_date) <= cutoff]


def send_msme_payment_reminders() -> int:
	"""Scheduled daily (hooks.py). Returns how many invoices were flagged."""
	from dms_erp.approvals.api import _users_with_any_role

	by_supplier: dict[str, list] = {}
	for row in due_invoices():
		by_supplier.setdefault(row.supplier, []).append(row)
	if not by_supplier:
		return 0
	users = _users_with_any_role(NOTIFY_ROLES)
	if not users:
		# Nobody to tell: leave the invoices unflagged so they are raised once someone is set up.
		return 0
	days = reminder_days()
	flagged = 0
	for rows in by_supplier.values():
		oldest = rows[0]
		invoice_date = formatdate(oldest.bill_date or oldest.posting_date)
		total = fmt_money(sum(flt(r.outstanding_amount) for r in rows), currency="INR")
		subject = _("MSME payment due: {0} has {1} invoice(s) unpaid {2}+ days, {3} outstanding").format(
			oldest.supplier_name or oldest.supplier, len(rows), days, total
		)
		lines = "".join(
			f"<li>{frappe.utils.escape_html(r.name)} ({frappe.utils.escape_html(r.bill_no or '-')}, "
			f"{formatdate(r.bill_date or r.posting_date)}): {fmt_money(r.outstanding_amount, currency='INR')}</li>"
			for r in rows[:50]
		)
		note = _("Oldest invoice dated {0}. Check for payments not yet entered in the ERP before paying.").format(invoice_date)
		for user in users:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": user,
					"type": "Alert",
					"document_type": "Purchase Invoice",
					"document_name": oldest.name,
					"subject": subject,
					"email_content": f"<p>{note}</p><ul>{lines}</ul>",
				}
			).insert(ignore_permissions=True)
		for row in rows:
			frappe.db.set_value("Purchase Invoice", row.name, "custom_msme_reminded_on", today(), update_modified=False)
		flagged += len(rows)
	return flagged
