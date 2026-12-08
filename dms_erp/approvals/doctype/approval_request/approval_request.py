import frappe
from frappe import _
from frappe.model.document import Document


class ApprovalRequest(Document):
	"""Approving is what runs the held-back action (approvals.api.decide_approval). Setting the status
	by hand in Desk marked a request Approved while nothing happened, so only that path may set it."""

	def before_insert(self):
		if not self.flags.dms_raised:
			frappe.throw(_("Approval requests are raised by the action that needs approval, not by hand."), frappe.ValidationError)

	def validate(self):
		before = self.get_doc_before_save()
		if before and before.status != self.status and not self.flags.dms_deciding:
			frappe.throw(_("Use the Approve or Reject button to decide this request."), frappe.ValidationError)
