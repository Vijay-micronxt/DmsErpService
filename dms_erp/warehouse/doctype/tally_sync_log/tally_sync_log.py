from frappe.model.document import Document
from frappe.utils import add_days, now_datetime


class TallySyncLog(Document):
	@staticmethod
	def clear_old_logs(days=90):
		"""Frappe's Log Settings calls this: successful and skipped rows older than `days` go; a failure or a
		voucher that could not be placed stays until it is fixed (it is overwritten when it succeeds)."""
		import frappe

		frappe.db.delete("Tally Sync Log", {"status": ["in", ("Success", "Skipped")], "last_tried": ["<", add_days(now_datetime(), -days)]})
