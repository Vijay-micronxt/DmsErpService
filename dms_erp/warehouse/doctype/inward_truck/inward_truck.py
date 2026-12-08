import frappe
from frappe import _
from frappe.model.document import Document


class InwardTruck(Document):
	"""Checks that have to hold however the truck is saved, from the staff app or from ERP Desk."""

	def validate(self):
		# BRD C.3.3 -- a drop-ship PO ships straight from the supplier to the customer and never
		# lands in our warehouse (Pickup Run and Route Plan guard the same thing).
		if (
			self.purchase_order
			and self.has_value_changed("purchase_order")
			and frappe.db.get_value("Purchase Order", self.purchase_order, "custom_drop_ship_sales_order")
		):
			frappe.throw(
				_("{0} is a drop-ship Purchase Order and cannot be booked onto an Inward Truck.").format(self.purchase_order),
				frappe.ValidationError,
			)

		before = self.get_doc_before_save()
		if before and before.allocation_slip and before.batch_no and self.batch_no != before.batch_no:
			frappe.throw(
				_("{0} is already allocated (as {1}) -- its batch is fixed by that Bay Allocation now.").format(
					self.name, before.allocation_slip
				),
				frappe.ValidationError,
			)
