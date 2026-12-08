import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime


class DealerPurchaseOrder(Document):
	def validate(self):
		"""A PO is one dealer's. Whatever it is linked to must be that same dealer's document -- a PO
		cannot be hung on someone else's inquiry, quotation or order, by Desk or by the API."""
		for field, doctype, dealer_field in (
			("inquiry", "Inquiry", "dealer"),
			("quotation", "Quotation", "party_name"),
			("sales_order", "Sales Order", "customer"),
		):
			linked = self.get(field)
			if linked and frappe.db.get_value(doctype, linked, dealer_field) != self.dealer:
				frappe.throw(_("{0} {1} does not belong to {2}.").format(doctype, linked, self.dealer), frappe.ValidationError)

		self._check_follow_up()

	def _check_follow_up(self):
		"""The same rule as customer_po.set_po_follow_up, for a follow-up closed by editing the form."""
		before = self.get_doc_before_save()
		if not before or before.follow_up_status == self.follow_up_status:
			return
		closed = self.follow_up_status in ("Followed up", "Not needed")
		if closed and not (self.follow_up_note or "").strip():
			frappe.throw(_("Add a short note on what came of it."), frappe.ValidationError)
		self.followed_up_by = frappe.session.user if closed else None
		self.followed_up_on = now_datetime() if closed else None

	def on_update(self):
		"""Linking an order from Desk puts the PO's file on it, as customer_po.update_dealer_po does."""
		if self.sales_order and self.po_file:
			from dms_erp.sales.customer_po import _link_file_to

			_link_file_to("Sales Order", self.sales_order, self.po_file)
