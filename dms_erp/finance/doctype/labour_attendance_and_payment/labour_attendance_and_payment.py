import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import format_date, getdate, today

from dms_erp.desk_guard import block_hand_change, block_hand_edit

DEFAULT_SHIFT = "Day"


class LabourAttendanceAndPayment(Document):
	def validate(self):
		# Each payment posts a Payment Entry and decides the status.
		block_hand_edit(self, "status", ("Partially Paid", "Paid"), "Use Record Payment.")
		block_hand_change(self, "amount_paid", "Use Record Payment.")
		self.check_new_attendance_days()

	def check_new_attendance_days(self):
		"""A day is marked on the day itself, and each date and shift once.

		Every present line is paid at the daily rate, so a back-dated or repeated line is money paid
		for a day nobody checked. The rule lives here, not in the staff app, because ERP Desk saves
		the document directly: the staff app locks its date box to today, but a Desk form would
		otherwise still take any date. Only new lines are checked, so history already on a record
		(including repeats that predate this rule) never blocks a payment on it. Patches and imports
		repair data and are left alone.
		"""
		if frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_import:
			return
		before = None if self.is_new() else self.get_doc_before_save()
		old_rows = list(before.attendance) if before else []
		known = {row.name for row in old_rows}
		taken = {(getdate(row.date), row.shift or DEFAULT_SHIFT) for row in old_rows}
		current_day = getdate(today())
		for row in self.attendance:
			if row.name in known:
				continue
			day = getdate(row.date)
			shift = row.shift or DEFAULT_SHIFT
			if day != current_day:
				frappe.throw(
					_("Row {0}: attendance can only be marked for today ({1}), not {2}.").format(
						row.idx, format_date(current_day), format_date(day)
					),
					frappe.ValidationError,
				)
			if (day, shift) in taken:
				frappe.throw(
					_("Row {0}: {1} ({2} shift) is already recorded for this labourer.").format(row.idx, format_date(day), _(shift)),
					frappe.DuplicateEntryError,
				)
			taken.add((day, shift))
