from frappe.model.document import Document

from dms_erp.desk_guard import block_hand_edit


class DisplayPlacementSlip(Document):
	def validate(self):
		# Pulling a display back also takes the dealer's catalog visibility away.
		block_hand_edit(self, "status", ("Pulled Back",), "Use Pull Back.")
