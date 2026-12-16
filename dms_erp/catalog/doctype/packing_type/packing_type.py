import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


class PackingType(Document):
	def validate(self):
		if flt(self.allowance_mm) < 0:
			frappe.throw(_("Allowance cannot be negative. Use the item's thickness adjustment to take thickness off one item."), frappe.ValidationError)

	def on_update(self):
		if self.is_default:
			# One default only: a second would make "the item has no packing type" ambiguous.
			frappe.db.sql(
				"update `tabPacking Type` set is_default = 0 where name != %s and is_default = 1", (self.name,)
			)
		if self.has_value_changed("allowance_mm") and not self.is_new():
			# Many items can share one packing type, so the refresh runs in the background.
			frappe.enqueue(
				"dms_erp.catalog.box_thickness.recompute_items_for_packing_type",
				packing_type=self.name,
				enqueue_after_commit=True,
			)
