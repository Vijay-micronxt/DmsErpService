from frappe.model.document import Document


class PickTask(Document):
	def validate(self):
		# Here rather than only in picking_api.patch_task: the Desk form saves the doc directly.
		from dms_erp.sales.picking_api import assert_allocation_is_sane

		assert_allocation_is_sane(self)
