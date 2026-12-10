from frappe.model.document import Document

from dms_erp.catalog import dealer_codes


class DMSSalesSettings(Document):
	def on_update(self):
		# Desk reads field visibility from the DocType, not from this record, so apply it on save.
		dealer_codes.apply_visibility(bool(self.show_dealer_item_code))
