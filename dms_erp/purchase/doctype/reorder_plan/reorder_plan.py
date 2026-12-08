import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class ReorderPlan(Document):
	"""A plan edited and saved in ERP Desk follows the same steps as the staff app's buttons:
	Draft, Reviewed, Closed, never backwards, and nothing changes once closed."""

	def validate(self):
		before = self.get_doc_before_save()
		old = before.status if before else None
		if old == "Closed":
			frappe.throw(_("This plan is closed and can no longer be adjusted."), frappe.ValidationError)
		if old is None and self.status != "Draft":
			frappe.throw(_("A new plan starts as Draft."), frappe.ValidationError)
		if old == "Reviewed" and self.status == "Draft":
			frappe.throw(_("A reviewed plan cannot go back to Draft."), frappe.ValidationError)
		if any((row.adjusted_qty or 0) < 0 for row in self.items):
			frappe.throw(_("Adjusted quantity cannot be negative."), frappe.ValidationError)
		if self.status == "Reviewed" and old != "Reviewed":
			self.reviewed_by = frappe.session.user
			self.reviewed_at = now_datetime()
