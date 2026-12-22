from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase import supplier_enquiry
from dms_erp.purchase.setup import setup_purchase
from dms_erp.warehouse.test_fixtures import ensure_company, make_item, make_supplier

ITEM = "SUPENQ-TEST-ITEM"


class TestSupplierEnquiry(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_purchase()
		make_item(ITEM, "Vitrified")
		cls.supplier = make_supplier("SupEnq Test Supplier")
		frappe.db.set_value("Item", ITEM, "custom_default_supplier", cls.supplier)
		frappe.db.set_value("Supplier", cls.supplier, "email_id", "supplier@test.example")

	def setUp(self):
		frappe.db.delete("Vendor Enquiry", {"item": ITEM})
		self._settings(0, 0)
		self.waiting = 20
		demand = patch.object(supplier_enquiry, "_grouped_inquiry_qty", lambda statuses: {ITEM: self.waiting})
		self.mails = []
		mail = patch.object(frappe, "sendmail", lambda **kwargs: self.mails.append(kwargs))
		for p in (demand, mail):
			p.start()
			self.addCleanup(p.stop)

	def _settings(self, threshold, email):
		frappe.db.set_single_value("DMS Purchase Settings", "supplier_enquiry_threshold_qty", threshold)
		frappe.db.set_single_value("DMS Purchase Settings", "send_supplier_enquiry_email", email)

	def test_records_an_enquiry_and_mails_nobody_until_switched_on(self):
		name = supplier_enquiry.enquire(ITEM)
		self.assertEqual(frappe.db.get_value("Vendor Enquiry", name, "qty_required"), 20)
		self.assertEqual(self.mails, [])

	def test_emails_the_supplier_when_switched_on(self):
		self._settings(0, 1)
		name = supplier_enquiry.enquire(ITEM)
		self.assertEqual(self.mails[0]["recipients"], ["supplier@test.example"])
		self.assertTrue(frappe.db.get_value("Vendor Enquiry", name, "emailed_on"))

	def test_the_address_entered_in_the_staff_app_is_used(self):
		self._settings(0, 1)
		for entered, contact, expected in (
			("app@test.example", "contact@test.example", "app@test.example"),
			("app@test.example", None, "app@test.example"),
			(None, "supplier@test.example", "supplier@test.example"),
		):
			frappe.db.delete("Vendor Enquiry", {"item": ITEM})
			frappe.db.set_value("Supplier", self.supplier, {"custom_email": entered, "email_id": contact})
			supplier_enquiry.enquire(ITEM)
			self.assertEqual(self.mails[-1]["recipients"], [expected])

	def test_the_same_item_is_not_asked_twice_in_a_day(self):
		self.assertTrue(supplier_enquiry.enquire(ITEM))
		self.assertIsNone(supplier_enquiry.enquire(ITEM))
		by_hand = frappe.get_doc({"doctype": "Vendor Enquiry", "item": ITEM, "supplier": self.supplier, "qty_required": 1})
		self.assertRaises(frappe.DuplicateEntryError, by_hand.insert)

	def test_a_shortage_at_the_threshold_is_not_asked_about(self):
		self._settings(80, 0)
		self.waiting = 80
		self.assertIsNone(supplier_enquiry.enquire(ITEM))
		self.waiting = 79
		self.assertTrue(supplier_enquiry.enquire(ITEM))
