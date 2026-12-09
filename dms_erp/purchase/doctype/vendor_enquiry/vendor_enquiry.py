import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class VendorEnquiry(Document):
	def validate(self):
		# What record_vendor_response does, so an answer typed on the form counts the same.
		if self.availability == "Partial" and not self.ready_qty:
			frappe.throw(_("Partial availability needs a ready quantity greater than 0."), frappe.ValidationError)
		if self.availability == "Must Produce":
			self.ready_qty = 0
		if self.availability and self.status == "Open":
			self.status = "Responded"
			self.responded_by = frappe.session.user
			self.responded_at = now_datetime()
