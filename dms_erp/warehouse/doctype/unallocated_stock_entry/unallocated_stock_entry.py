import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class UnallocatedStockEntry(Document):
	"""The same life cycle whether the entry is scanned in the staff app or typed into ERP Desk:
	it starts Pending, and is resolved once, by a real allocation or by a note saying where it went."""

	def before_insert(self):
		self.status = "Pending"
		self.resolved_allocation = None
		self.scanned_by = self.scanned_by or frappe.session.user
		self.scanned_at = self.scanned_at or now_datetime()

	def validate(self):
		before = self.get_doc_before_save()
		if not before or before.status == self.status:
			return
		if before.status != "Pending":
			frappe.throw(_("This entry is already {0}.").format(before.status), frappe.ValidationError)
		if self.status == "Allocated" and not self.resolved_allocation:
			frappe.throw(_("Use Allocate to Bay, so the stock is actually received."), frappe.ValidationError)
		if self.status == "Consolidated" and not (self.remarks or "").strip():
			frappe.throw(_("A remark describing what this was consolidated into is required."), frappe.ValidationError)
