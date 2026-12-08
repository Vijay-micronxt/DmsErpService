"""Saving in ERP Desk goes straight to the document, past the API modules, so these check the rules
that live on the documents themselves."""

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase import pickup_run_api, route_plan_api, transporter_api


class TestDeskRules(FrappeTestCase):
	def test_a_new_pickup_cannot_skip_draft(self):
		for doctype, check in (("Pickup Run", pickup_run_api.check_run), ("Route Plan", route_plan_api.check_plan)):
			doc = frappe.new_doc(doctype)
			doc.status = "Dispatched"
			self.assertRaises(frappe.ValidationError, check, doc)

	def test_one_plate_twice_on_a_transporter_is_refused(self):
		doc = frappe.new_doc("Transporter")
		doc.transporter_name = "Desk Rule Transporter"
		for plate in ("zz 01 desk", "ZZ 01 DESK"):
			doc.append("vehicles", {"vehicle_number": plate, "vehicle_type": "Truck", "mode": "Road", "capacity_tonnes": 10})
		self.assertRaises(frappe.ValidationError, transporter_api.check_transporter, doc)
