import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.desk_guard import block_hand_edit


class TestDeskGuard(FrappeTestCase):
	def _doc(self, status: str, **flags):
		doc = frappe.new_doc("Unloading Charge")
		doc.status = status
		doc.flags.update(flags)
		return doc

	def test_form_edit_to_the_locked_status_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			block_hand_edit(self._doc("Paid"), "status", ("Paid",), "Use Mark Paid.")

	def test_the_staff_app_action_passes(self):
		block_hand_edit(self._doc("Paid", dms_action=True), "status", ("Paid",), "Use Mark Paid.")

	def test_other_statuses_are_free(self):
		block_hand_edit(self._doc("Pending"), "status", ("Paid",), "Use Mark Paid.")

	def test_imports_and_patches_are_not_blocked(self):
		frappe.flags.in_import = True
		try:
			block_hand_edit(self._doc("Paid"), "status", ("Paid",), "Use Mark Paid.")
		finally:
			frappe.flags.in_import = False
