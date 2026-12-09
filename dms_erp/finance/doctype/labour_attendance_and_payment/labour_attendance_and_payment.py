from frappe.model.document import Document

from dms_erp.desk_guard import block_hand_change, block_hand_edit


class LabourAttendanceAndPayment(Document):
	def validate(self):
		# Each payment posts a Payment Entry and decides the status.
		block_hand_edit(self, "status", ("Partially Paid", "Paid"), "Use Record Payment.")
		block_hand_change(self, "amount_paid", "Use Record Payment.")
