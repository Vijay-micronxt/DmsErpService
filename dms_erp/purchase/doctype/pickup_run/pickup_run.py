from frappe.model.document import Document

from dms_erp.purchase import pickup_run_api


class PickupRun(Document):
	def validate(self):
		pickup_run_api.check_run(self)

	def on_update(self):
		pickup_run_api.book_trucks(self)
