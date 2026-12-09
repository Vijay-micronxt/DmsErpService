from frappe.model.document import Document

from dms_erp.desk_guard import block_hand_edit


class SampleRequest(Document):
	def validate(self):
		# Approval is Warehouse's or Management's, and issuing moves the stock out.
		block_hand_edit(self, "approval_status", ("Approved", "Rejected", "Issued"), "Use the Approve, Reject and Issue buttons.")
