import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

from dms_erp.purchase.supplier_enquiry import assert_not_repeated


class VendorEnquiry(Document):
	def validate(self):
		if self.is_new():
			assert_not_repeated(self)
		# What record_vendor_response does, so an answer typed on the form counts the same.
		if self.availability == "Partial" and not self.ready_qty:
			frappe.throw(_("Partial availability needs a ready quantity greater than 0."), frappe.ValidationError)
		if self.availability == "Must Produce":
			self.ready_qty = 0
		if self.availability and self.status == "Open":
			self.status = "Responded"
			self.responded_by = frappe.session.user
			self.responded_at = now_datetime()
