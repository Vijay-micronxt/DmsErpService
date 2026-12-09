import frappe
from frappe import _
from frappe.model.document import Document

from dms_erp.desk_guard import block_hand_edit


class InsuranceClaim(Document):
	def validate(self):
		# Settling posts the Journal Entry. Deciding a claim is the same people's as in the staff app.
		block_hand_edit(self, "status", ("Settled",), "Use Settle.")
		before = self.get_doc_before_save()
		if before and before.status != self.status and not self.flags.get("dms_action"):
			from dms_erp.finance.claims_api import CLAIM_DECIDE_ROLES

			if not set(frappe.get_roles(frappe.session.user)) & CLAIM_DECIDE_ROLES:
				frappe.throw(_("Only Warehouse, Management or Finance can decide a claim."), frappe.PermissionError)
