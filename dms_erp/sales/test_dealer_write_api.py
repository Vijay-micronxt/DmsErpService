from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.sales import dealer_api
from dms_erp.warehouse.test_fixtures import ensure_company

GROUP = "Dealer Write Test Group"


class TestDealerWriteApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		if not frappe.db.exists("Customer Group", GROUP):
			frappe.get_doc(
				{"doctype": "Customer Group", "customer_group_name": GROUP, "parent_customer_group": "All Customer Groups", "is_group": 0}
			).insert(ignore_permissions=True)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_create_dealer_sets_fields_and_credit_limit(self):
		dealer = dealer_api.create_dealer("DW Create Co", group=GROUP, dealer_type="Bulk", credit_limit=125000)
		self.assertEqual(dealer["name"], "DW Create Co")
		self.assertEqual(dealer["group"], GROUP)
		self.assertEqual(dealer["dealerType"], "Bulk")
		self.assertEqual(dealer["creditLimit"], 125000)

	def test_create_dealer_rejects_duplicate_name_and_bad_type(self):
		dealer_api.create_dealer("DW Dup Co", group=GROUP)
		with self.assertRaises(frappe.DuplicateEntryError):
			dealer_api.create_dealer("DW Dup Co", group=GROUP)
		with self.assertRaises(frappe.ValidationError):
			dealer_api.create_dealer("DW Bad Type Co", group=GROUP, dealer_type="Wholesale")

	def test_create_dealer_rejects_the_old_name_of_a_renamed_dealer(self):
		dealer_api.create_dealer("DW Rename Co", group=GROUP)
		dealer_api.update_dealer("DW Rename Co", {"name": "DW Renamed Co"})
		with self.assertRaises(frappe.DuplicateEntryError):
			dealer_api.create_dealer("DW Rename Co", group=GROUP)

	def test_update_dealer_rejects_renaming_to_a_name_another_dealer_uses(self):
		dealer_api.create_dealer("DW Rename A", group=GROUP)
		dealer_api.create_dealer("DW Rename B", group=GROUP)
		with self.assertRaises(frappe.DuplicateEntryError):
			dealer_api.update_dealer("DW Rename B", {"name": "DW Rename A"})
		self.assertEqual(dealer_api.update_dealer("DW Rename B", {"name": "DW Rename B"})["name"], "DW Rename B")

	def test_update_dealer_changes_fields_but_never_classification(self):
		dealer_api.create_dealer("DW Update Co", group=GROUP)
		updated = dealer_api.update_dealer(
			"DW Update Co", {"dealerType": "Project", "creditLimit": 90000, "classification": "Master Dealer"}
		)
		self.assertEqual(updated["dealerType"], "Project")
		self.assertEqual(updated["creditLimit"], 90000)
		self.assertNotEqual(updated["classification"], "Master Dealer")

		self.assertTrue(dealer_api.update_dealer("DW Update Co", {"disabled": True})["disabled"])

	def test_create_dealer_normalizes_the_phone_number(self):
		dealer = dealer_api.create_dealer("DW Phone Co", group=GROUP, phone="+91 96202 04657")
		self.assertEqual(dealer["phone"], "9620204657")
		self.assertEqual(frappe.db.get_value("Customer", "DW Phone Co", "custom_phone"), "9620204657")

	def test_create_dealer_rejects_an_invalid_phone_number(self):
		with self.assertRaises(frappe.ValidationError):
			dealer_api.create_dealer("DW Bad Phone Co", group=GROUP, phone="12345")

	def test_update_dealer_normalizes_the_phone_number(self):
		dealer_api.create_dealer("DW Phone Update Co", group=GROUP)
		updated = dealer_api.update_dealer("DW Phone Update Co", {"phone": "09620204657"})
		self.assertEqual(updated["phone"], "9620204657")

	def test_create_dealer_defaults_to_price_visible_and_can_hide_it(self):
		default_dealer = dealer_api.create_dealer("DW Price Default Co", group=GROUP)
		self.assertTrue(default_dealer["priceVisible"])

		hidden_dealer = dealer_api.create_dealer("DW Price Hidden Co", group=GROUP, price_visible=False)
		self.assertFalse(hidden_dealer["priceVisible"])

	def test_update_dealer_toggles_price_visible(self):
		dealer_api.create_dealer("DW Price Toggle Co", group=GROUP)
		hidden = dealer_api.update_dealer("DW Price Toggle Co", {"priceVisible": False})
		self.assertFalse(hidden["priceVisible"])
		shown = dealer_api.update_dealer("DW Price Toggle Co", {"priceVisible": True})
		self.assertTrue(shown["priceVisible"])

	def test_create_and_update_dealer_set_email(self):
		created = dealer_api.create_dealer("DW Email Co", group=GROUP, email="buyer@example.com")
		self.assertEqual(created["email"], "buyer@example.com")

		updated = dealer_api.update_dealer("DW Email Co", {"email": "new@example.com"})
		self.assertEqual(updated["email"], "new@example.com")

	def test_create_and_update_dealer_set_gstin_and_address(self):
		created = dealer_api.create_dealer(
			"DW GSTIN Co",
			group=GROUP,
			gstin="24aaaaa0000a1z5",
			address="12 MG Road, Bengaluru, Karnataka",
		)
		self.assertEqual(created["gstin"], "24AAAAA0000A1Z5")
		self.assertEqual(created["address"], "12 MG Road, Bengaluru, Karnataka")

		updated = dealer_api.update_dealer(
			"DW GSTIN Co",
			{"gstin": "29bbbbb1111b2z6", "address": "45 Residency Road, Bengaluru, Karnataka"},
		)
		self.assertEqual(updated["gstin"], "29BBBBB1111B2Z6")
		self.assertEqual(updated["address"], "45 Residency Road, Bengaluru, Karnataka")

	def test_create_dealer_defaults_to_not_out_of_station_and_can_set_it(self):
		default_dealer = dealer_api.create_dealer("DW Station Default Co", group=GROUP)
		self.assertFalse(default_dealer["outOfStation"])

		flagged_dealer = dealer_api.create_dealer("DW Station Flagged Co", group=GROUP, out_of_station=True)
		self.assertTrue(flagged_dealer["outOfStation"])

	def test_update_dealer_toggles_out_of_station(self):
		dealer_api.create_dealer("DW Station Toggle Co", group=GROUP)
		flagged = dealer_api.update_dealer("DW Station Toggle Co", {"outOfStation": True})
		self.assertTrue(flagged["outOfStation"])
		unflagged = dealer_api.update_dealer("DW Station Toggle Co", {"outOfStation": False})
		self.assertFalse(unflagged["outOfStation"])

	def test_editing_a_dealer_with_dues_and_no_limit_does_not_trip_the_credit_check(self):
		# Real report: the edit form always sent creditLimit 0, which appended a fresh
		# Rs.0 limit row, and ERPNext rejected the whole save because outstanding > 0 --
		# so even a phone-number change failed for any dealer with dues.
		dealer_api.create_dealer("DW Dues Co", group=GROUP)
		with patch("erpnext.selling.doctype.customer.customer.get_customer_outstanding", return_value=50000):
			updated = dealer_api.update_dealer("DW Dues Co", {"address": "1 Dues Street", "creditLimit": 0})
		self.assertEqual(updated["address"], "1 Dues Street")
		self.assertEqual(updated["creditLimit"], 0)
		self.assertFalse(frappe.get_all("Customer Credit Limit", filters={"parent": "DW Dues Co"}))

	def test_credit_limit_unchanged_is_a_no_op_and_zero_removes_it(self):
		dealer_api.create_dealer("DW Limit Co", group=GROUP, credit_limit=90000)
		with patch("erpnext.selling.doctype.customer.customer.get_customer_outstanding", return_value=120000):
			# Unchanged limit below today's dues: untouched, so the edit still saves.
			self.assertEqual(dealer_api.update_dealer("DW Limit Co", {"address": "x", "creditLimit": 90000})["creditLimit"], 90000)
			# A real lowering below dues is still refused by ERPNext, as it should be.
			with self.assertRaises(frappe.ValidationError):
				dealer_api.update_dealer("DW Limit Co", {"creditLimit": 1000})
			# 0 = no dealer-level limit: the row goes, nothing left to re-check.
			self.assertEqual(dealer_api.update_dealer("DW Limit Co", {"creditLimit": 0})["creditLimit"], 0)
		self.assertFalse(frappe.get_all("Customer Credit Limit", filters={"parent": "DW Limit Co"}))

	def test_update_dealer_clears_phone_email_gstin_and_address(self):
		dealer_api.create_dealer(
			"DW Clear Co", group=GROUP, phone="9876501234", email="dwclear@example.com", gstin="24aaaaa0000a1z5", address="Somewhere"
		)
		cleared = dealer_api.update_dealer("DW Clear Co", {"phone": "", "email": "", "gstin": "", "address": ""})
		self.assertFalse(cleared["phone"])
		self.assertFalse(cleared["email"])
		self.assertFalse(cleared["gstin"])
		self.assertFalse(cleared["address"])

	def test_create_customer_group_works_when_the_default_group_is_a_leaf(self):
		# Real report: Selling Settings' default Customer Group was a leaf, which ERPNext
		# refuses as a parent, so "+ new group" on the dealer form always failed.
		original = frappe.db.get_single_value("Selling Settings", "customer_group")
		frappe.db.set_single_value("Selling Settings", "customer_group", GROUP)  # a leaf group
		try:
			created = dealer_api.create_customer_group("DW Leaf Default Child")
			parent = frappe.db.get_value("Customer Group", created, "parent_customer_group")
			self.assertTrue(frappe.db.get_value("Customer Group", parent, "is_group"))
		finally:
			frappe.db.set_single_value("Selling Settings", "customer_group", original)

	def test_additional_phone_numbers_resolve_to_the_dealer_and_cannot_be_shared(self):
		# Client requirement 8.9: several people at one dealer, each with their own phone.
		from dms_erp.phone_utils import dealer_for_phone

		dealer_api.create_dealer("DW Phones A", group=GROUP, phone="9876511111")
		dealer_api.create_dealer("DW Phones B", group=GROUP, phone="9876522222")

		updated = dealer_api.update_dealer(
			"DW Phones A",
			{"additionalPhones": [{"phone": "+91 98765 33333", "name": "Ravi (sales)"}, "98765 44444", "9876511111"]},
		)
		# Normalized, the main number isn't repeated, names kept.
		self.assertEqual(
			updated["additionalPhones"], [{"phone": "9876533333", "name": "Ravi (sales)"}, {"phone": "9876544444", "name": None}]
		)
		self.assertEqual(dealer_for_phone("919876533333"), "DW Phones A")
		self.assertEqual(dealer_for_phone("9876511111"), "DW Phones A")

		# Another dealer's main or extra number is refused.
		with self.assertRaises(frappe.DuplicateEntryError):
			dealer_api.update_dealer("DW Phones B", {"additionalPhones": ["9876533333"]})
		with self.assertRaises(frappe.DuplicateEntryError):
			dealer_api.update_dealer("DW Phones B", {"additionalPhones": ["9876511111"]})
		with self.assertRaises(frappe.ValidationError):
			dealer_api.update_dealer("DW Phones B", {"additionalPhones": ["12345"]})

		# Removing them stops them resolving.
		self.assertEqual(dealer_api.update_dealer("DW Phones A", {"additionalPhones": []})["additionalPhones"], [])
		self.assertIsNone(dealer_for_phone("9876533333"))

	def test_write_requires_sales_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			dealer_api.create_dealer("DW Denied Co", group=GROUP)
		with self.assertRaises(frappe.PermissionError):
			dealer_api.update_dealer("DW Update Co", {"disabled": True})

	def test_dealer_msme_tick_sets_and_clears(self):
		self.assertFalse(dealer_api.create_dealer("DW Plain MSME Co", group=GROUP)["msme"])
		self.assertTrue(dealer_api.create_dealer("DW MSME Co", group=GROUP, msme=True)["msme"])
		self.assertFalse(dealer_api.update_dealer("DW MSME Co", {"msme": False})["msme"])
