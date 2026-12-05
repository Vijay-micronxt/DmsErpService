"""Choosing payment terms per document (Quotation, Sales Order, Sales Invoice).

The terms are ERPNext's own Payment Terms Template on the document, so due dates and
the payment schedule stay native. What needs a rule of its own: the order's terms also
decide the advance the dispatch gate waits for (sales.advance), so letting anyone pick
terms with a lower advance than the dealer's would be a way round that gate. Only the
roles that may confirm an advance by hand may do that.
"""

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.sales.advance import advance_pct_of

LOWER_ADVANCE_ROLES = {"DMS Management", "System Manager"}


def dealer_terms(dealer: str) -> str | None:
	return frappe.db.get_value("Customer", dealer, "payment_terms") or None


def assert_may_choose(dealer: str, template: str | None, current: str | None = None):
	"""`current` is what the document already carries: keeping it is not a new choice, so
	Sales can still submit a draft whose terms Management picked."""
	if not template or template == current:
		return
	if not frappe.db.exists("Payment Terms Template", template):
		frappe.throw(_("Payment terms {0} do not exist.").format(template), frappe.ValidationError)
	standard = advance_pct_of(dealer_terms(dealer))
	chosen = advance_pct_of(template)
	if chosen < standard and not set(frappe.get_roles(frappe.session.user)) & LOWER_ADVANCE_ROLES:
		frappe.throw(
			_("{0} asks for {1}% advance, less than this dealer's {2}%. Only Management can choose it.").format(
				template, f"{flt(chosen):g}", f"{flt(standard):g}"
			),
			frappe.PermissionError,
		)


def apply_terms(doc, template: str | None):
	"""None leaves the document as it is; "" goes back to the dealer's own terms. The old
	schedule is dropped so ERPNext rebuilds the due dates from the new terms."""
	if template is None:
		return
	dealer = doc.get("customer") or doc.get("party_name")
	doc.payment_terms_template = template or dealer_terms(dealer)
	reset_schedule(doc)


def reset_schedule(doc):
	doc.set("payment_schedule", [])
	if doc.doctype == "Sales Invoice":
		doc.due_date = None
