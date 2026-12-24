import frappe
from frappe import _
from frappe.model.document import Document

from dms_erp.desk_guard import block_hand_edit


class SampleRequest(Document):
	def validate(self):
		# Approval is Warehouse's or Management's, and issuing moves the stock out.
		block_hand_edit(
			self, "approval_status", ("Approved", "Rejected", "Issued", "Cancelled"), "Use the Approve, Reject, Cancel and Issue buttons."
		)

	def on_trash(self):
		# Approved must be cancelled first, so it is never removed in one click; an Issued one has a
		# stock entry and a placement slip behind it that deleting the request would orphan.
		if self.approval_status == "Approved":
			frappe.throw(_("Cancel the request before deleting it."), frappe.ValidationError)
		if self.approval_status == "Issued":
			frappe.throw(_("An issued sample has stock moved out and can't be deleted."), frappe.ValidationError)
