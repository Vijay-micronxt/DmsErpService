"""Telling Purchase when a dealer enquires for more than is in stock, so the balance is actually
checked with the factory -- the portal tells the dealer it is."""

import frappe
from frappe import _
from frappe.utils import flt, now_datetime

from dms_erp.catalog.box_qty import qty_text

NOTIFY_ROLES = ["DMS Purchase"]


def notify_purchase(inquiry: str, short_rows: list[dict]):
	"""`short_rows` is [{item, asked, available}]. Never fails the dealer's enquiry."""
	if not short_rows:
		return
	frappe.db.savepoint("dms_shortfall")
	try:
		from dms_erp.approvals.api import _users_with_any_role

		dealer = frappe.db.get_value("Inquiry", inquiry, "dealer")
		dealer_name = frappe.db.get_value("Customer", dealer, "customer_name") or dealer
		parts = [
			_("{0}: {1} of {2} to check").format(r["item"], qty_text(r["item"], flt(r["asked"]) - flt(r["available"])), qty_text(r["item"], r["asked"]))
			for r in short_rows
		]
		subject = _("Check with factory: {0} ({1}) short on {2} item(s)").format(inquiry, dealer_name, len(short_rows))
		body = "".join(f"<li>{frappe.utils.escape_html(p)}</li>" for p in parts)
		users = _users_with_any_role(NOTIFY_ROLES)
		if users:
			# What lets the portal say the balance is being checked: it is only true once somebody was asked.
			frappe.db.set_value("Inquiry", inquiry, "factory_check_requested_at", now_datetime(), update_modified=False)
		for user in users:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": user,
					"type": "Alert",
					"document_type": "Inquiry",
					"document_name": inquiry,
					"subject": subject,
					"email_content": f"<ul>{body}</ul>",
				}
			).insert(ignore_permissions=True)
	except Exception:  # noqa: BLE001 -- by design: a notification must not lose a dealer's enquiry
		frappe.db.rollback(save_point="dms_shortfall")
		frappe.clear_messages()
		frappe.log_error(title=f"Factory check notification for {inquiry} failed")
