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


def check_desk_choice(doc, method=None):
	"""Quotation / Sales Order `validate`: the lower-advance rule for a form saved in ERP Desk.

	The app's own paths call `assert_may_choose` before saving with `ignore_permissions`, and replay
	approved requests that way too, so only a save made under the user's own permissions is looked at
	here. A document made from a quotation or an amendment carries that one's terms, which were already
	allowed -- Sales converting a quotation Management gave special terms must not be stopped."""
	if doc.flags.ignore_permissions or frappe.flags.in_import or frappe.flags.in_patch:
		return
	dealer = doc.get("party_name") if doc.doctype == "Quotation" else doc.get("customer")
	if not dealer or (doc.doctype == "Quotation" and doc.get("quotation_to") != "Customer"):
		return
	before = None if doc.is_new() else doc.get_doc_before_save()
	current = before.get("payment_terms_template") if before else None
	if not before:
		source, name = doc.doctype, doc.get("amended_from")
		if not name and doc.doctype == "Sales Order":
			source, name = "Quotation", next((row.prevdoc_docname for row in doc.items if row.get("prevdoc_docname")), None)
		current = frappe.db.get_value(source, name, "payment_terms_template") if name else None
	assert_may_choose(dealer, doc.get("payment_terms_template"), current=current)
