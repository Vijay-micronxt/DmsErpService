from frappe.model.document import Document

from dms_erp.purchase import transporter_api


class Transporter(Document):
	def validate(self):
		transporter_api.check_transporter(self)
