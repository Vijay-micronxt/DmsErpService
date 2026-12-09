from frappe.model.document import Document

from dms_erp.desk_guard import block_hand_edit


class UnloadingCharge(Document):
	def validate(self):
		# Paying posts the Payment Entry.
		block_hand_edit(self, "status", ("Paid",), "Use Mark Paid.")
