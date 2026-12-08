"""ERP Desk acts on documents directly, past the API modules, so these check the approval rules that
live on the documents themselves."""

import frappe
from frappe.tests.utils import FrappeTestCase


class TestDeskRules(FrappeTestCase):
	def test_a_request_cannot_be_made_by_hand(self):
		doc = frappe.get_doc(
			{"doctype": "Approval Request", "trigger_type": "Pricing Override", "status": "Approved", "reason": "by hand"}
		)
		self.assertRaises(frappe.ValidationError, doc.insert, ignore_permissions=True)

	def test_a_status_cannot_be_set_by_hand(self):
		from dms_erp.approvals.api import raise_approval_request

		raised = raise_approval_request(trigger_type="Pricing Override", reason="test", payload={})
		doc = frappe.get_doc("Approval Request", raised["id"])
		doc.status = "Approved"
		self.assertRaises(frappe.ValidationError, doc.save, ignore_permissions=True)

	def test_cancel_in_desk_is_managements_alone(self):
		from dms_erp import desk_rules

		frappe.set_user("Guest")
		try:
			self.assertRaises(frappe.PermissionError, desk_rules.before_cancel, frappe.new_doc("Sales Order"))
		finally:
			frappe.set_user("Administrator")

	def test_a_closed_reorder_plan_cannot_change(self):
		plan = frappe.get_doc({"doctype": "Reorder Plan", "status": "Draft"}).insert(ignore_permissions=True)
		plan.status = "Closed"
		plan.save(ignore_permissions=True)
		plan.status = "Reviewed"
		self.assertRaises(frappe.ValidationError, plan.save, ignore_permissions=True)
