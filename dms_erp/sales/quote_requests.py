"""What happens when a dealer asks for a quotation on an enquiry: Accounts gets a draft quotation at
the dealer's own price, and a notification pointing at it.

A draft, never a submitted quotation: nothing reaches the dealer until a person in Accounts has
looked at it, adjusted it and submitted it, and every price, stock and approval check runs at that
submission (quotation_api.submit_draft_quotation). Where a draft cannot be made (no address on file,
only custom-style rows) Accounts is still told, with the reason.

Runs on the back of a dealer's request, so nothing here may fail it: the request itself is already
saved, and any problem is logged for staff.
"""

import frappe
from frappe import _

ACCOUNTS_ROLES = ["Accounts User", "Accounts Manager"]
FALLBACK_ROLES = ["DMS Management"]
DRAFT_VALIDITY_DAYS = 7


def draft_for(inquiry: str) -> str | None:
	"""The unsubmitted quotation already made for this enquiry, if any."""
	return frappe.db.get_value("Quotation", {"custom_inquiry": inquiry, "docstatus": 0}, "name", order_by="creation desc")


def _make_draft(inquiry_doc) -> tuple[str | None, str | None]:
	"""(quotation name, None), or (None, why not)."""
	from dms_erp.sales.order_channel import auto_classify_channel
	from dms_erp.sales.quotation_api import _create_quotation
	from dms_erp.sales.utils import default_billing_shipping_for

	existing = draft_for(inquiry_doc.name)
	if existing:
		return existing, None
	lines = [
		{
			"item": row.item,
			"qty": row.qty,
			"damaged_stock": bool(row.get("damaged_stock")),
			"preferred_batch_no": row.get("preferred_batch_no") or None,
		}
		for row in inquiry_doc.items
		if row.item
	]
	if not lines:
		return None, _("it has only custom style requests, with no catalog item")
	bill_to, ship_to = default_billing_shipping_for(inquiry_doc.dealer)
	if not bill_to or not ship_to:
		return None, _("the dealer has no billing and shipping address on file")
	created = _create_quotation(
		dealer=inquiry_doc.dealer,
		lines=lines,
		markup_pct=0,
		customer_address=bill_to,
		shipping_address_name=ship_to,
		validity_days=DRAFT_VALIDITY_DAYS,
		inquiries=[inquiry_doc.name],
		channel=auto_classify_channel(inquiry_doc.dealer, lines),
		draft=True,
	)
	return created["id"], None


def _notify(inquiry_doc, quotation: str | None, why_not: str | None):
	from dms_erp.approvals.api import _users_with_any_role

	dealer = frappe.db.get_value("Customer", inquiry_doc.dealer, "customer_name") or inquiry_doc.dealer
	if quotation:
		subject = _("{0} asked for a quotation: draft {1} is ready to review").format(dealer, quotation)
		target = ("Quotation", quotation)
	else:
		subject = _("{0} asked for a quotation on {1}. Prepare it by hand: {2}").format(dealer, inquiry_doc.name, why_not)
		target = ("Inquiry", inquiry_doc.name)
	for user in _users_with_any_role(ACCOUNTS_ROLES) or _users_with_any_role(FALLBACK_ROLES):
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": target[0],
				"document_name": target[1],
				"subject": subject,
			}
		).insert(ignore_permissions=True)


def handle(inquiry: str):
	"""Called as the system (dealer_portal_api._run_as_system) after the request is saved."""
	doc = frappe.get_doc("Inquiry", inquiry)
	quotation = why_not = None
	frappe.db.savepoint("dms_quote_request")
	try:
		quotation, why_not = _make_draft(doc)
	except Exception:  # noqa: BLE001 -- the dealer's request stands whatever happens to the draft
		frappe.db.rollback(save_point="dms_quote_request")
		frappe.clear_messages()
		frappe.log_error(title=f"Draft quotation for {inquiry} failed")
		why_not = _("the draft could not be made automatically (see Error Log)")
	frappe.db.savepoint("dms_quote_notice")
	try:
		_notify(doc, quotation, why_not)
	except Exception:  # noqa: BLE001 -- as above
		frappe.db.rollback(save_point="dms_quote_notice")
		frappe.clear_messages()
		frappe.log_error(title=f"Quote request notification for {inquiry} failed")
