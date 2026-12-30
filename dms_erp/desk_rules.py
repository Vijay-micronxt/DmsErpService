"""BRD C.11 trigger #5 for ERP Desk's own Cancel, Amend and Submit buttons.

document_api gates the staff app, but Desk acts on the document directly, so a submitted order
could be cancelled there with no approval, no record, and without the bookkeeping that goes with a
cancel. These run as doc_events (hooks.py) on every document in document_api.DOCUMENTS:

- cancelling, or submitting an amendment, is Management's; anyone else is sent to the request button
  (public/js/dms_documents.js), which queues the same Approval Request the staff app does;
- what must happen with a cancel or an amendment happens here, whichever screen did it;
- Management doing it straight from Desk is written to the approval ledger, as it is from the app.

An approved request replays under document_api._as_system or the approver's own session, so it
passes the role check without a special case. `flags.dms_gated` marks the paths that already write
their own ledger entry.
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from dms_erp import document_api
from dms_erp.approvals.api import DECIDE_ROLES, raise_approval_request


def _is_manager() -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & DECIDE_ROLES)


def before_insert(doc, method=None):
	"""Desk's Amend copies everything. The copy is a new voucher that has not reached Tally, and a
	new order has not been cancelled or moved through any stage."""
	if not doc.get("amended_from"):
		return
	document_api._clear_tally_fields(doc)
	if doc.doctype == "Sales Order":
		doc.custom_fulfillment_stage = "Confirmed"
		doc.set("custom_stage_history", [])


def validate(doc, method=None):
	"""What Management is being asked to approve must not change while they look at it."""
	if doc.is_new() or doc.docstatus != 0 or not doc.get("amended_from") or _is_manager():
		return
	if document_api._pending(doc.doctype, doc.name):
		document_api._assert_not_waiting(doc.doctype, doc.name)


def before_submit(doc, method=None):
	if not doc.get("amended_from"):
		return
	if not doc.flags.dms_prevalidated and not _is_manager():
		frappe.throw(
			_("An amendment needs Management approval. Use Send for Approval instead of Submit."), frappe.PermissionError
		)
	if doc.doctype == "Purchase Receipt":
		from dms_erp.purchase.receipt_api import _assert_bays_fit

		_assert_bays_fit(doc)


def on_submit(doc, method=None):
	if not doc.get("amended_from"):
		return
	if doc.doctype == "Purchase Receipt":
		from dms_erp.purchase.receipt_api import record_allocations

		record_allocations(doc)

	# The inquiry should lead to the live document, not the cancelled one.
	field = {"Quotation": "linked_quotation", "Sales Order": "linked_sales_order"}.get(doc.doctype)
	if field and frappe.get_meta("Inquiry").has_field(field):
		for inquiry in frappe.get_all("Inquiry", filters={field: doc.amended_from}, fields=["name", "status"]):
			frappe.db.set_value("Inquiry", inquiry.name, field, doc.name)
			# Cancelling the order put the inquiry back to Open; its amendment is the order again.
			if doc.doctype == "Sales Order" and inquiry.status == "Open":
				frappe.db.set_value("Inquiry", inquiry.name, "status", "Converted to Order")

	if not (doc.flags.dms_gated or doc.flags.dms_prevalidated):
		_record(doc, "submit_amendment", f"submitted {doc.name}, an amendment of {doc.doctype} {doc.amended_from}")


def before_cancel(doc, method=None):
	if not _is_manager():
		frappe.throw(
			_("Cancelling a submitted document needs Management approval. Use Request Cancel instead."),
			frappe.PermissionError,
		)
	# A quotation being re-issued with changed lines is not being withdrawn.
	if not doc.flags.dms_amending:
		document_api._assert_unblocked(doc.doctype, doc.name)
	if doc.doctype == "Sales Order" and doc.custom_fulfillment_stage != "Cancelled":
		doc.custom_fulfillment_stage = "Cancelled"
		doc.append("custom_stage_history", {"stage": "Cancelled", "at": now_datetime(), "by": frappe.session.user})


def on_cancel(doc, method=None):
	if doc.doctype == "Purchase Receipt":
		from dms_erp.purchase.receipt_api import release_allocations

		release_allocations(doc.name)
	elif doc.doctype == "Sales Order":
		# Nothing left to pick. Picked ones stay as the record of stock someone has already moved.
		for task in frappe.get_all("Pick Task", filters={"sales_order": doc.name, "status": ["!=", "Picked"]}, pluck="name"):
			frappe.delete_doc("Pick Task", task, ignore_permissions=True, force=True)
		# An amendment is the same order again, not a withdrawn request.
		if not doc.flags.dms_amending:
			from dms_erp.sales.order_api import reopen_inquiry_of

			reopen_inquiry_of(doc.name)
	if not (doc.flags.dms_gated or doc.flags.dms_amending):
		_record(doc, "cancel_document", f"cancelled {doc.doctype} {doc.name}")


def _record(doc, action: str, what: str):
	raise_approval_request(
		trigger_type=document_api.TRIGGER,
		reason=f"{frappe.session.user} {what} in ERP Desk.",
		payload={"doctype": doc.doctype, "name": doc.name, "action": action},
		reference_doctype=doc.doctype,
		reference_name=doc.name,
		status="Approved",
		decided_by=frappe.session.user,
		decided_at=now_datetime(),
		decision_note="Auto-approved: done in ERP Desk by an already-authorized user.",
	)
