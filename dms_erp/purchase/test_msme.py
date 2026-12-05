import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.purchase import msme
from dms_erp.purchase.setup import setup_purchase
from dms_erp.warehouse.test_fixtures import ensure_company, make_item, make_supplier

ACCOUNTS_USER = "msme.accounts@test.example"


class TestMsmeReminder(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_purchase()
		cls.company = frappe.db.get_value("Company", {}, "name")
		cls.item = make_item("MSME-TEST-ITEM", "Vitrified")
		cls.msme_supplier = make_supplier("MSME Test Supplier")
		cls.other_supplier = make_supplier("Not MSME Test Supplier")
		if not frappe.db.exists("User", ACCOUNTS_USER):
			user = frappe.get_doc({"doctype": "User", "email": ACCOUNTS_USER, "first_name": "Accounts", "send_welcome_email": 0})
			user.insert(ignore_permissions=True)
			user.add_roles("Accounts User")

	def setUp(self):
		frappe.db.set_value("Supplier", self.msme_supplier, "custom_msme", 1)
		frappe.db.set_value("Supplier", self.other_supplier, "custom_msme", 0)
		# Whatever else the site holds is somebody else's; only this test's invoices are judged.
		frappe.db.sql("update `tabPurchase Invoice` set custom_msme_reminded_on = %s", today())

	def _invoice(self, supplier, days_old, outstanding=1000):
		"""A submitted unpaid invoice as the reminder reads one. Forced rather than submitted for real:
		the ledger it would post needs accounts this test is not about."""
		doc = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"supplier": supplier,
				"company": self.company,
				"items": [{"item_code": self.item, "qty": 1, "rate": outstanding}],
			}
		)
		doc.flags.ignore_validate = True
		doc.flags.ignore_mandatory = True
		doc.insert(ignore_permissions=True)
		frappe.db.set_value(
			"Purchase Invoice",
			doc.name,
			{
				"docstatus": 1,
				"is_return": 0,
				"outstanding_amount": outstanding,
				"bill_date": add_days(today(), -days_old),
				"custom_msme_reminded_on": None,
			},
		)
		return doc.name

	def _due(self):
		return {row.name for row in msme.due_invoices()}

	def test_only_unpaid_msme_invoices_past_the_day_are_due(self):
		old = self._invoice(self.msme_supplier, 31)
		on_the_day = self._invoice(self.msme_supplier, 30)
		young = self._invoice(self.msme_supplier, 29)
		paid = self._invoice(self.msme_supplier, 45, outstanding=0)
		not_msme = self._invoice(self.other_supplier, 45)
		due = self._due()
		self.assertTrue({old, on_the_day} <= due)
		self.assertFalse({young, paid, not_msme} & due)

	def test_the_number_of_days_comes_from_settings(self):
		invoice = self._invoice(self.msme_supplier, 20)
		self.assertNotIn(invoice, self._due())
		frappe.db.set_single_value("DMS Purchase Settings", "msme_reminder_days", 15)
		self.assertIn(invoice, self._due())
		frappe.db.set_single_value("DMS Purchase Settings", "msme_reminder_days", 0)
		self.assertEqual(msme.reminder_days(), msme.DEFAULT_MSME_REMINDER_DAYS)

	def test_each_invoice_is_raised_once_with_one_notice_per_supplier(self):
		first = self._invoice(self.msme_supplier, 40)
		second = self._invoice(self.msme_supplier, 35)
		before = frappe.db.count("Notification Log", {"for_user": ACCOUNTS_USER})
		self.assertEqual(msme.send_msme_payment_reminders(), 2)
		self.assertEqual(frappe.db.count("Notification Log", {"for_user": ACCOUNTS_USER}), before + 1)
		for invoice in (first, second):
			self.assertEqual(str(frappe.db.get_value("Purchase Invoice", invoice, "custom_msme_reminded_on")), today())
		self.assertEqual(msme.send_msme_payment_reminders(), 0)
