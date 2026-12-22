import frappe
from frappe.model.document import Document


class DMSCatalogSettings(Document):
	def validate(self):
		from dms_erp.catalog.display_monitoring import parse_months

		try:
			self.display_reminder_months = ", ".join(str(m) for m in parse_months(self.display_reminder_months))
		except ValueError as error:
			frappe.throw(str(error), frappe.ValidationError)

	def on_update(self):
		# status_label() keeps the label table for the rest of the request; a change made in
		# this request (a test, a script) must be seen straight away.
		frappe.local.dms_status_labels = None
