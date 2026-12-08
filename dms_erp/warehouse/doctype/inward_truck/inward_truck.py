import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class InwardTruck(Document):
	"""Checks that have to hold however the truck is saved, from the staff app or from ERP Desk."""

	def validate(self):
		if not self.items:
			frappe.throw(_("Add at least one item to the truck."), frappe.ValidationError)
		for row in self.items:
			if cint(row.boxes) <= 0:
				frappe.throw(_("Boxes must be greater than 0 for {0}.").format(row.item), frappe.ValidationError)
		self.boxes = sum(cint(row.boxes) for row in self.items)

		before = self.get_doc_before_save()
		earlier = {row.name: row for row in before.items} if before else {}
		for row in self.items:
			old = earlier.get(row.name)
			if not row.purchase_order or (old and old.purchase_order == row.purchase_order):
				continue
			order = frappe.db.get_value("Purchase Order", row.purchase_order, ["supplier", "custom_drop_ship_sales_order"], as_dict=True)
			# BRD C.3.3 -- a drop-ship PO ships straight from the supplier to the customer and never
			# lands in our warehouse (Pickup Run and Route Plan guard the same thing).
			if order and order.custom_drop_ship_sales_order:
				frappe.throw(
					_("{0} is a drop-ship Purchase Order and cannot be booked onto an Inward Truck.").format(row.purchase_order),
					frappe.ValidationError,
				)
			if order and order.supplier != self.supplier:
				frappe.throw(
					_("{0} is from {1}. Another supplier's goods need their own inward entry.").format(row.purchase_order, order.supplier),
					frappe.ValidationError,
				)

		if before and before.allocation_slip:
			for row in self.items:
				old = earlier.get(row.name)
				if old and old.batch_no and row.batch_no != old.batch_no:
					frappe.throw(
						_("{0} is already allocated (as {1}) -- its batch is fixed by that Bay Allocation now.").format(
							self.name, before.allocation_slip
						),
						frappe.ValidationError,
					)
