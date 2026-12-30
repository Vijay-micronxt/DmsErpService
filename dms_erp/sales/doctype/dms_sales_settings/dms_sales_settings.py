import frappe
from frappe.model.document import Document

from dms_erp.catalog import dealer_codes
from dms_erp.warehouse import tally_settings


class DMSSalesSettings(Document):
	def on_update(self):
		# Desk reads field visibility from the DocType, not from this record, so apply it on save.
		dealer_codes.apply_visibility(bool(self.show_dealer_item_code))
		# Ticked on: make the codes the setting skipped while it was off (a lot of rows, so in the background).
		if self.show_dealer_item_code and self.has_value_changed("show_dealer_item_code") and not frappe.flags.in_test:
			frappe.enqueue(
				"dms_erp.catalog.dealer_codes.generate_for_all_dealers", queue="long", timeout=4 * 3600, enqueue_after_commit=True
			)
		tally_settings.apply_direction_switches(self)
