import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class BayAllocation(Document):
	"""A Bay Allocation says "these boxes are in these bays", so it must never exist without the
	stock behind it. The rules live here rather than in allocation_api because ERP Desk saves the
	document directly: a form filled in by hand used to record a placement and receive nothing."""

	def before_insert(self):
		# The two writers that have posted the stock: create_allocation (flags it, posts next) and a
		# submitted Purchase Receipt recording where its lines went.
		if not (self.flags.posts_stock or self.purchase_receipt):
			frappe.throw(
				_("Use Receive Stock to make a bay allocation. Saving this form alone would not take the goods into stock."),
				frappe.ValidationError,
			)

	def validate(self):
		before = self.get_doc_before_save()
		if before and before.purchase_receipt and _placement(before) != _placement(self):
			frappe.throw(
				_("The stock for {0} is already received. Move it with a bay transfer, or cancel {1}.").format(
					self.name, before.purchase_receipt
				),
				frappe.ValidationError,
			)

	def on_update(self):
		if self.status == "Placed" and self.inward_truck and self.has_value_changed("status"):
			truck = frappe.get_doc("Inward Truck", self.inward_truck)
			truck.status = "Put-away"
			truck.save(ignore_permissions=True)


def _placement(doc) -> tuple:
	return (
		doc.item,
		doc.batch_no,
		flt(doc.total_qty, 6),
		tuple(sorted((row.bay, flt(row.qty, 6)) for row in doc.lines)),
	)
