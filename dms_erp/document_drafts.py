"""What the staff app's draft documents (Purchase Receipt, Purchase Invoice, Payment Entry) share.

Which drafts the app may touch is the important part. A site also holds drafts nobody here wrote:
Tally vouchers the import could not submit, and whatever somebody has half-typed in Desk. Posting or
deleting one of those from a phone would be posting someone else's accounting, so each module only
accepts the drafts `is_app_draft` allows."""

import frappe
from frappe import _
from frappe.utils import flt

STATES = ("draft", "submitted", "cancelled")


def from_tally(doc) -> bool:
	return bool(doc.get("tally_guid") or doc.get("tally_voucher_no"))


def assert_roles(roles: set[str], message: str):
	if not set(frappe.get_roles(frappe.session.user)) & roles:
		frappe.throw(message, frappe.PermissionError)


def load_app_draft(doctype: str, name: str, is_app_draft):
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus != 0:
		frappe.throw(_("{0} is not a draft any more.").format(name), frappe.ValidationError)
	if not (doc.get("amended_from") or is_app_draft(doc)):
		frappe.throw(_("{0} was not raised from here. Open it in ERP Desk.").format(name), frappe.ValidationError)
	return doc


def assert_not_amendment(doc):
	if doc.get("amended_from"):
		frappe.throw(
			_("{0} is an amendment: discard it from the cancelled document {1}.").format(doc.name, doc.amended_from),
			frappe.ValidationError,
		)


def save_as_system(doc, action: str = "save"):
	"""insert / save / submit past ERPNext's account and master permissions, which warehouse and
	purchase staff deliberately don't have, keeping the staff member's name on the document. Only for
	use after a role check."""
	from dms_erp.document_api import _as_system

	user = frappe.session.user
	creating = action == "insert"
	with _as_system():
		doc.flags.ignore_permissions = True
		getattr(doc, action)()
	values = {"modified_by": user, **({"owner": user} if creating else {})}
	frappe.db.set_value(doc.doctype, doc.name, values, update_modified=False)
	return doc


def apply_order_advances(invoice):
	"""Takes the advance paid on the invoice's sales or purchase order(s) off the invoice, so only the
	balance is left to pay. ERPNext's own "Get Advances", limited to payments made against those
	orders: a party's other unadjusted money is Finance's to match, not ours to consume.

	Left switched on, ERPNext reworks it on every save and on submit, so an advance recorded while
	the invoice is still a draft is picked up too."""
	field = "sales_order" if invoice.doctype == "Sales Invoice" else "purchase_order"
	if invoice.get("is_return") or not any(row.get(field) for row in invoice.items):
		return
	invoice.allocate_advances_automatically = 1
	invoice.only_include_allocated_payments = 1
	invoice.set_advances()


def advance_of(doc) -> float:
	return flt(sum(flt(row.allocated_amount) for row in doc.get("advances") or []), 2)
