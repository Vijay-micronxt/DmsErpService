from unittest import mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.finance import labour_api
from dms_erp.warehouse.test_fixtures import ensure_company

CONTROLLER = "dms_erp.finance.doctype.labour_attendance_and_payment.labour_attendance_and_payment"


def add_day(record_id, date, **kwargs):
	"""The site only takes attendance for today, so a test enters each day as if it were that date."""
	with mock.patch(f"{CONTROLLER}.today", return_value=date):
		return labour_api.add_attendance_day(record_id, date=date, **kwargs)


class TestLabourApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()

	def tearDown(self):
		frappe.set_user("Administrator")
		# DMS Accounting Settings is a Single (global state) — never leave it
		# configured for the next test.
		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 0)
		for field in ("default_company", "default_bank_account", "unloading_expense_account"):
			frappe.db.set_single_value("DMS Accounting Settings", field, None)

	def test_create_labour_record_starts_at_zero_due(self):
		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)
		self.assertEqual(record["amountDue"], 0)
		self.assertEqual(record["status"], "Pending")
		self.assertEqual(record["attendance"], [])

	def test_add_attendance_day_recomputes_amount_due_from_present_days_only(self):
		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)

		record = add_day(record["id"], "2026-09-01", present=True, work_done="Unloading")
		self.assertEqual(record["amountDue"], 500)

		record = add_day(record["id"], "2026-09-02", present=True, work_done="Movement")
		self.assertEqual(record["amountDue"], 1000)

		# An absent day doesn't add to amount due.
		record = add_day(record["id"], "2026-09-03", present=False)
		self.assertEqual(record["amountDue"], 1000)
		self.assertEqual(len(record["attendance"]), 3)

	def test_add_attendance_day_links_back_to_an_unloading_voucher(self):
		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)
		record = add_day(
			record["id"], "2026-09-01", present=True, work_done="Unloading", linked_unloading_voucher="UNL-2026-0001"
		)
		self.assertEqual(record["attendance"][0]["linkedUnloadingVoucher"], "UNL-2026-0001")

	def test_a_night_shift_on_the_same_date_is_a_second_payment(self):
		record = labour_api.create_labour_record(labourer_name="Double Shift Labourer", daily_rate=600)
		add_day(record["id"], "2026-09-01", shift="Day")

		record = add_day(record["id"], "2026-09-01", shift="Night")

		self.assertEqual(record["amountDue"], 1200)
		self.assertEqual([a["shift"] for a in record["attendance"]], ["Day", "Night"])
		with self.assertRaises(frappe.ValidationError):
			add_day(record["id"], "2026-09-02", shift="Evening")

	def test_the_same_date_cannot_be_recorded_twice(self):
		record = labour_api.create_labour_record(labourer_name="Duplicate Day Labourer", daily_rate=600)
		add_day(record["id"], "2026-09-01", present=True)

		with self.assertRaises(frappe.DuplicateEntryError):
			add_day(record["id"], "2026-09-01", present=True)

		self.assertEqual(labour_api.get_labour_record(record["id"])["amountDue"], 600)

	def test_record_payment_transitions_pending_to_partially_paid_to_paid(self):
		record = labour_api.create_labour_record(labourer_name="Suresh Bhai", daily_rate=500)
		record = add_day(record["id"], "2026-09-01", present=True)
		record = add_day(record["id"], "2026-09-02", present=True)
		self.assertEqual(record["amountDue"], 1000)

		partially = labour_api.record_payment(record["id"], amount_paid=400, payment_mode="Cash")
		self.assertEqual(partially["status"], "Partially Paid")
		self.assertEqual(partially["amountPaid"], 400)

		paid = labour_api.record_payment(record["id"], amount_paid=600, payment_mode="UPI", payment_reference="UPI-REF-1")
		self.assertEqual(paid["status"], "Paid")
		self.assertEqual(paid["amountPaid"], 1000)
		self.assertEqual(paid["paymentMode"], "UPI")
		# Every part-payment stays listed, in order, with its own mode and reference.
		self.assertEqual([(p["amount"], p["paymentMode"], p["paymentReference"]) for p in paid["payments"]], [(400, "Cash", None), (600, "UPI", "UPI-REF-1")])

	def test_record_payment_rejects_invalid_payment_mode(self):
		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)
		with self.assertRaises(frappe.ValidationError):
			labour_api.record_payment(record["id"], amount_paid=100, payment_mode="Wire Transfer")

	def test_record_payment_cannot_exceed_what_is_still_due(self):
		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=600)
		# Nothing earned yet, so nothing can be paid.
		with self.assertRaises(frappe.ValidationError):
			labour_api.record_payment(record["id"], amount_paid=100, payment_mode="Cash")

		add_day(record["id"], "2026-09-01", present=True)
		with self.assertRaises(frappe.ValidationError):
			labour_api.record_payment(record["id"], amount_paid=1000, payment_mode="Cash")
		with self.assertRaises(frappe.ValidationError):
			labour_api.record_payment(record["id"], amount_paid=0, payment_mode="Cash")

		labour_api.record_payment(record["id"], amount_paid=600, payment_mode="Cash")
		# Settled: even one rupee more is refused, not silently added.
		with self.assertRaises(frappe.ValidationError):
			labour_api.record_payment(record["id"], amount_paid=1, payment_mode="Cash")

	def test_record_payment_never_posts_when_setting_unchecked(self):
		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)
		add_day(record["id"], "2026-09-01", present=True)
		paid = labour_api.record_payment(record["id"], amount_paid=500, payment_mode="Cash")
		self.assertIsNone(paid["paymentEntry"])
		# The payment is still listed, only without an entry.
		self.assertEqual([(p["amount"], p["paymentEntry"]) for p in paid["payments"]], [(500, None)])

	def test_record_payment_posts_payment_entry_when_setting_is_on(self):
		company = ensure_company()
		accounts = frappe.get_all("Account", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
		if len(accounts) < 2:
			self.skipTest("Test company has no Chart of Accounts to pick two leaf accounts from.")
		bank_account, expense_account = accounts

		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 1)
		frappe.db.set_single_value("DMS Accounting Settings", "default_company", company)
		frappe.db.set_single_value("DMS Accounting Settings", "default_bank_account", bank_account)
		frappe.db.set_single_value("DMS Accounting Settings", "unloading_expense_account", expense_account)

		record = labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)
		add_day(record["id"], "2026-09-01", present=True)
		paid = labour_api.record_payment(record["id"], amount_paid=500, payment_mode="Cash")

		self.assertIsNotNone(paid["paymentEntry"])
		pe = frappe.get_doc("Payment Entry", paid["paymentEntry"])
		self.assertEqual(pe.docstatus, 1)
		self.assertEqual(pe.paid_amount, 500)
		self.assertEqual(paid["payments"][0]["paymentEntry"], paid["paymentEntry"])

	def test_each_part_payment_lists_its_own_payment_entry(self):
		company = ensure_company()
		accounts = frappe.get_all("Account", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
		if len(accounts) < 2:
			self.skipTest("Test company has no Chart of Accounts to pick two leaf accounts from.")
		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 1)
		frappe.db.set_single_value("DMS Accounting Settings", "default_company", company)
		frappe.db.set_single_value("DMS Accounting Settings", "default_bank_account", accounts[0])
		frappe.db.set_single_value("DMS Accounting Settings", "unloading_expense_account", accounts[1])

		record = labour_api.create_labour_record(labourer_name="Parts Labourer", daily_rate=500)
		add_day(record["id"], "2026-09-01", present=True)
		labour_api.record_payment(record["id"], amount_paid=200, payment_mode="Cash")
		done = labour_api.record_payment(record["id"], amount_paid=300, payment_mode="Cash")

		entries = [p["paymentEntry"] for p in done["payments"]]
		self.assertEqual(len(set(entries)), 2)
		self.assertEqual(done["paymentEntry"], entries[-1])
		self.assertEqual([frappe.db.get_value("Payment Entry", e, "paid_amount") for e in entries], [200, 300])

	def test_write_requires_warehouse_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			labour_api.create_labour_record(labourer_name="Ramesh Bhai", daily_rate=500)

	def test_list_labour_records_is_paginated_and_filters_by_status(self):
		labour_api.create_labour_record(labourer_name="Page Labourer A", daily_rate=500)
		labour_api.create_labour_record(labourer_name="Page Labourer B", daily_rate=500)

		page = labour_api.list_labour_records(limit=1, offset=0)
		self.assertGreaterEqual(page["total"], 2)
		self.assertEqual(len(page["items"]), 1)

		pending = labour_api.list_labour_records(status="Pending")
		self.assertGreaterEqual(pending["total"], 2)

	def test_attendance_can_only_be_marked_for_today(self):
		record = labour_api.create_labour_record(labourer_name="Today Only Labourer", daily_rate=500)

		for other_day in (add_days(today(), -1), add_days(today(), 1)):
			with self.assertRaises(frappe.ValidationError):
				labour_api.add_attendance_day(record["id"], date=other_day, present=True)

		record = labour_api.add_attendance_day(record["id"], date=today(), present=True)
		self.assertEqual(record["amountDue"], 500)

	def test_a_desk_save_follows_the_same_rule(self):
		"""ERP Desk saves the document directly, so the rule is on the document, not only the API."""
		record = labour_api.create_labour_record(labourer_name="Desk Labourer", daily_rate=500)

		doc = frappe.get_doc("Labour Attendance And Payment", record["id"])
		doc.append("attendance", {"date": add_days(today(), -3), "shift": "Day", "present": 1})
		with self.assertRaises(frappe.ValidationError):
			doc.save()

		doc = frappe.get_doc("Labour Attendance And Payment", record["id"])
		doc.append("attendance", {"date": today(), "shift": "Day", "present": 1})
		doc.append("attendance", {"date": today(), "shift": "Day", "present": 1})
		with self.assertRaises(frappe.DuplicateEntryError):
			doc.save()

		doc = frappe.get_doc("Labour Attendance And Payment", record["id"])
		doc.append("attendance", {"date": today(), "shift": "Day", "present": 1})
		doc.append("attendance", {"date": today(), "shift": "Night", "present": 1})
		doc.save()
		self.assertEqual(len(doc.attendance), 2)

	def test_old_days_on_a_record_never_block_a_payment(self):
		record = labour_api.create_labour_record(labourer_name="History Labourer", daily_rate=500)
		add_day(record["id"], "2026-09-01", present=True)

		record = labour_api.record_payment(record["id"], amount_paid=500, payment_mode="Cash")

		self.assertEqual(record["status"], "Paid")
