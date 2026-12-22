from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog.setup import setup_catalog
from dms_erp.finance import claims_api
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.setup.install import create_app_roles
from dms_erp.warehouse import allocation_api, stock_api, transfer_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_item, make_supplier


def _finance_user(email="claims-year-end-finance@example.com"):
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Year End Finance", "send_welcome_email": 0, "roles": [{"role": "DMS Finance"}]}
		).insert(ignore_permissions=True)
	return email


class TestClaimsApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		create_app_roles()
		cls.supplier = make_supplier("Claims Test Supplier")
		cls.item = make_item("CLAIM-TEST-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		cls.main_bay = make_bay("CLAIM-MAIN-01", bay_type="main", categories=["Vitrified"])
		cls.buffer_bay = make_bay("CLAIM-BUF-01", bay_type="buffer", categories=["Vitrified"])
		cls.damage_bay = make_bay("CLAIM-DMG-01", bay_type="damage", categories=["Vitrified"])

	def tearDown(self):
		frappe.set_user("Administrator")
		# DMS Accounting Settings is a Single (global state) — never leave it
		# configured for the next test.
		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 0)
		for field in (
			"default_company",
			"default_bank_account",
			"insurance_claim_receivable_account",
			"insurance_settlement_variance_account",
		):
			frappe.db.set_single_value("DMS Accounting Settings", field, None)

	def _make_damage_transfer(self, batch, qty=20):
		allocation_api.create_allocation(
			item=self.item, batch_no=batch, total_qty=qty + 10, lines=[{"bay": "CLAIM-MAIN-01", "qty": qty + 10}], supplier=self.supplier
		)
		transfer = transfer_api.transfer_stock(
			from_bay="CLAIM-MAIN-01",
			to_bay="CLAIM-DMG-01",
			item=self.item,
			batch_no=batch,
			qty=qty,
			transfer_type="Damage→Insurance Claim",
			reason="Insurance Claim",
			damage_type="Broken",
		)
		return transfer["id"]

	def test_file_claim_snapshots_transfer_and_links_back(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-1")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=25600, remarks="Transit damage")

		self.assertEqual(claim["itemCode"], self.item)
		self.assertEqual(claim["batchNumber"], "CLAIM-BATCH-1")
		self.assertEqual(claim["qty"], 20)
		self.assertEqual(claim["status"], "Filed")
		self.assertEqual(frappe.db.get_value("Stock Entry", stock_entry, "custom_claim_ref"), claim["id"])

	def test_claim_without_insurer_takes_the_suppliers_insurance_holder(self):
		frappe.db.set_value("Supplier", self.supplier, "custom_insurance_holder", "New India Assurance - POL-77")
		claim = claims_api.file_claim(claim_type="Shortage", supplier=self.supplier, claim_amount=1000)

		self.assertEqual(claim["insurer"], "New India Assurance - POL-77")

	def test_insurer_typed_on_the_claim_wins_over_the_suppliers(self):
		frappe.db.set_value("Supplier", self.supplier, "custom_insurance_holder", "New India Assurance - POL-77")
		claim = claims_api.file_claim(claim_type="Shortage", supplier=self.supplier, insurer="HDFC Ergo", claim_amount=1000)

		self.assertEqual(claim["insurer"], "HDFC Ergo")

	def test_claim_stays_blank_when_neither_side_has_an_insurer(self):
		frappe.db.set_value("Supplier", self.supplier, "custom_insurance_holder", None)
		claim = claims_api.file_claim(claim_type="Shortage", supplier=self.supplier, claim_amount=500)

		self.assertFalse(claim["insurer"])

	def test_file_claim_rejects_duplicate_for_same_transfer(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-2")
		claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)
		with self.assertRaises(frappe.DuplicateEntryError):
			claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

	def test_file_claim_rejects_non_damage_transfer(self):
		allocation_api.create_allocation(
			item=self.item, batch_no="CLAIM-BATCH-3", total_qty=30, lines=[{"bay": "CLAIM-MAIN-01", "qty": 30}], supplier=self.supplier
		)
		ordinary_transfer = transfer_api.transfer_stock(
			from_bay="CLAIM-MAIN-01", to_bay="CLAIM-BUF-01", item=self.item, batch_no="CLAIM-BATCH-3", qty=10,
			transfer_type="Main→Buffer", reason="Consolidation",
		)
		with self.assertRaises(frappe.ValidationError):
			claims_api.file_claim(stock_entry=ordinary_transfer["id"], insurer="HDFC Ergo", claim_amount=500)

	def test_update_claim_status_settles_with_amount(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-4")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		settled = claims_api.update_claim_status(claim["id"], "Settled", settled_amount=900)
		self.assertEqual(settled["status"], "Settled")
		self.assertEqual(settled["settledAmount"], 900)
		self.assertIsNotNone(settled["settledAt"])

	def test_update_claim_status_never_posts_when_setting_unchecked(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-4B")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		settled = claims_api.update_claim_status(claim["id"], "Settled", settled_amount=900)
		self.assertIsNone(settled["settlementJournalEntry"])

	def test_update_claim_status_rejects_when_posting_on_but_accounts_missing(self):
		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 1)

		stock_entry = self._make_damage_transfer("CLAIM-BATCH-4C")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		with self.assertRaises(frappe.ValidationError):
			claims_api.update_claim_status(claim["id"], "Settled", settled_amount=900)
		self.assertEqual(claims_api.get_claim(claim["id"])["status"], "Filed")

	def test_update_claim_status_posts_journal_entry_with_variance(self):
		company = ensure_company()
		accounts = frappe.get_all("Account", filters={"company": company, "is_group": 0}, pluck="name", limit=3)
		if len(accounts) < 3:
			self.skipTest("Test company has no Chart of Accounts to pick three leaf accounts from.")
		bank_account, receivable_account, variance_account = accounts

		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 1)
		frappe.db.set_single_value("DMS Accounting Settings", "default_company", company)
		frappe.db.set_single_value("DMS Accounting Settings", "default_bank_account", bank_account)
		frappe.db.set_single_value("DMS Accounting Settings", "insurance_claim_receivable_account", receivable_account)
		frappe.db.set_single_value("DMS Accounting Settings", "insurance_settlement_variance_account", variance_account)

		stock_entry = self._make_damage_transfer("CLAIM-BATCH-4D")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		settled = claims_api.update_claim_status(claim["id"], "Settled", settled_amount=900)
		self.assertIsNotNone(settled["settlementJournalEntry"])

		je = frappe.get_doc("Journal Entry", settled["settlementJournalEntry"])
		self.assertEqual(je.docstatus, 1)
		by_account = {row.account: (row.debit_in_account_currency, row.credit_in_account_currency) for row in je.accounts}
		self.assertEqual(by_account[bank_account], (900, 0))
		self.assertEqual(by_account[receivable_account], (0, 1000))
		self.assertEqual(by_account[variance_account], (100, 0))  # shortfall, claimed - settled

	def test_update_claim_status_rejects_variance_without_variance_account(self):
		company = ensure_company()
		accounts = frappe.get_all("Account", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
		if len(accounts) < 2:
			self.skipTest("Test company has no Chart of Accounts to pick two leaf accounts from.")
		bank_account, receivable_account = accounts

		frappe.db.set_single_value("DMS Accounting Settings", "post_accounting_entries", 1)
		frappe.db.set_single_value("DMS Accounting Settings", "default_company", company)
		frappe.db.set_single_value("DMS Accounting Settings", "default_bank_account", bank_account)
		frappe.db.set_single_value("DMS Accounting Settings", "insurance_claim_receivable_account", receivable_account)
		# insurance_settlement_variance_account deliberately left unset.

		stock_entry = self._make_damage_transfer("CLAIM-BATCH-4E")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		with self.assertRaises(frappe.ValidationError):
			claims_api.update_claim_status(claim["id"], "Settled", settled_amount=900)

	def test_claim_summary_aggregates_by_status(self):
		se1 = self._make_damage_transfer("CLAIM-BATCH-5")
		se2 = self._make_damage_transfer("CLAIM-BATCH-6")
		c1 = claims_api.file_claim(stock_entry=se1, insurer="HDFC Ergo", claim_amount=1000)
		c2 = claims_api.file_claim(stock_entry=se2, insurer="HDFC Ergo", claim_amount=500)
		claims_api.update_claim_status(c2["id"], "Settled", settled_amount=450)

		summary = claims_api.claim_summary()
		self.assertGreaterEqual(summary["receivable"], 1000)
		self.assertGreaterEqual(summary["settled"], 450)

	def test_list_claims_is_paginated_and_filters_by_status(self):
		se1 = self._make_damage_transfer("CLAIM-BATCH-PAGE-1")
		se2 = self._make_damage_transfer("CLAIM-BATCH-PAGE-2")
		se3 = self._make_damage_transfer("CLAIM-BATCH-PAGE-3")
		c1 = claims_api.file_claim(stock_entry=se1, insurer="HDFC Ergo", claim_amount=100)
		claims_api.file_claim(stock_entry=se2, insurer="HDFC Ergo", claim_amount=200)
		claims_api.file_claim(stock_entry=se3, insurer="HDFC Ergo", claim_amount=300)
		claims_api.update_claim_status(c1["id"], "Settled", settled_amount=100)

		page = claims_api.list_claims(limit=2, offset=0)
		self.assertGreaterEqual(page["total"], 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)

		by_status = claims_api.list_claims(status="Settled")
		self.assertEqual(by_status["total"], 1)
		self.assertEqual(by_status["items"][0]["id"], c1["id"])

	def test_file_claim_defaults_to_insurance_type_and_derives_supplier(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-TYPE-1")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)
		self.assertEqual(claim["claimType"], "Insurance")
		self.assertEqual(claim["supplier"], self.supplier)

	def test_shortage_claim_with_no_stock_entry_requires_supplier(self):
		with self.assertRaises(frappe.ValidationError):
			claims_api.file_claim(claim_type="Shortage", claim_amount=500)

	def test_shortage_claim_with_no_stock_entry_and_explicit_supplier(self):
		claim = claims_api.file_claim(claim_type="Shortage", claim_amount=500, supplier=self.supplier, remarks="Short by 5 boxes at receipt")
		self.assertEqual(claim["claimType"], "Shortage")
		self.assertEqual(claim["supplier"], self.supplier)
		self.assertIsNone(claim["stockEntry"])
		self.assertIsNone(claim["itemCode"])

	def test_shortage_claim_does_not_touch_unrelated_stock_entries(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-SHORTAGE-GUARD")
		existing_claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)
		self.assertEqual(frappe.db.get_value("Stock Entry", stock_entry, "custom_claim_ref"), existing_claim["id"])

		claims_api.file_claim(claim_type="Shortage", claim_amount=500, supplier=self.supplier)

		self.assertEqual(frappe.db.get_value("Stock Entry", stock_entry, "custom_claim_ref"), existing_claim["id"])

	def test_update_claim_status_records_approved_amount_and_settlement_mode(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-TYPE-2")
		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		claims_api.update_claim_status(claim["id"], "Approved", approved_amount=900)
		settled = claims_api.update_claim_status(claim["id"], "Settled", settled_amount=900, settlement_mode="Vendor Credit Note")

		self.assertEqual(settled["approvedAmount"], 900)
		self.assertEqual(settled["settlementMode"], "Vendor Credit Note")
		self.assertEqual(settled["netLoss"], 100)

	def test_accumulated_claims_by_supplier_groups_open_claims(self):
		se1 = self._make_damage_transfer("CLAIM-BATCH-ACCUM-1")
		se2 = self._make_damage_transfer("CLAIM-BATCH-ACCUM-2")
		claims_api.file_claim(stock_entry=se1, insurer="HDFC Ergo", claim_amount=1000)
		claims_api.file_claim(stock_entry=se2, insurer="HDFC Ergo", claim_amount=500)

		grouped = claims_api.accumulated_claims_by_supplier()
		row = next(r for r in grouped if r["supplier"] == self.supplier)
		self.assertGreaterEqual(row["claimCount"], 2)
		self.assertGreaterEqual(row["totalClaimed"], 1500)

	def test_claims_pending_year_end_reconciliation_lists_only_open_claims(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-YEAREND")
		open_claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)

		se2 = self._make_damage_transfer("CLAIM-BATCH-YEAREND-2")
		settled_claim = claims_api.file_claim(stock_entry=se2, insurer="HDFC Ergo", claim_amount=1000)
		claims_api.update_claim_status(settled_claim["id"], "Settled", settled_amount=1000)

		pending = claims_api.claims_pending_year_end_reconciliation()
		ids = [c["id"] for c in pending]
		self.assertIn(open_claim["id"], ids)
		self.assertNotIn(settled_claim["id"], ids)

	def test_year_end_notify_is_a_noop_on_an_ordinary_day(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-YEAREND-NOOP")
		claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1000)
		finance_user = _finance_user()
		frappe.db.delete("Notification Log", {"for_user": finance_user})

		with patch("dms_erp.finance.claims_api.today", return_value="2026-10-26"):
			claims_api.notify_year_end_claim_reconciliation()

		self.assertEqual(frappe.db.count("Notification Log", {"for_user": finance_user}), 0)

	def test_year_end_notify_alerts_finance_on_31_march_when_claims_are_pending(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-YEAREND-MAR31")
		claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=1500)
		finance_user = _finance_user()
		frappe.db.delete("Notification Log", {"for_user": finance_user})

		with patch("dms_erp.finance.claims_api.today", return_value="2026-03-31"):
			claims_api.notify_year_end_claim_reconciliation()

		self.assertGreaterEqual(frappe.db.count("Notification Log", {"for_user": finance_user}), 1)

	def test_year_end_notify_does_not_alert_when_nothing_is_pending(self):
		# Other tests in this class leave their own open claims lying around (same
		# accumulating-state pattern test_claims_pending_year_end_reconciliation_lists_only_open_claims
		# already relies on), so "nothing pending" can't be asserted from real DB state here --
		# this forces that specific condition directly instead.
		finance_user = _finance_user()
		frappe.db.delete("Notification Log", {"for_user": finance_user})

		with (
			patch("dms_erp.finance.claims_api.today", return_value="2026-04-01"),
			patch("dms_erp.finance.claims_api._claims_pending_year_end_reconciliation", return_value=[]),
		):
			claims_api.notify_year_end_claim_reconciliation()

		self.assertEqual(frappe.db.count("Notification Log", {"for_user": finance_user}), 0)

	def test_write_requires_warehouse_or_management_role(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-7")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=100)

	def test_list_stock_lots_exposes_damage_type_and_claim_ref(self):
		stock_entry = self._make_damage_transfer("CLAIM-BATCH-8")

		before = [l for l in stock_api.list_stock(bay="CLAIM-DMG-01") if l["batchNumber"] == "CLAIM-BATCH-8"][0]
		self.assertEqual(before["damageType"], "damage")
		self.assertIsNone(before["claimRef"])

		claim = claims_api.file_claim(stock_entry=stock_entry, insurer="HDFC Ergo", claim_amount=2000)

		after = [l for l in stock_api.list_stock(bay="CLAIM-DMG-01") if l["batchNumber"] == "CLAIM-BATCH-8"][0]
		self.assertEqual(after["claimRef"], claim["id"])

		main_lot = [l for l in stock_api.list_stock(bay="CLAIM-MAIN-01") if l["batchNumber"] != "CLAIM-BATCH-8"]
		if main_lot:
			self.assertIsNone(main_lot[0]["damageType"])
			self.assertIsNone(main_lot[0]["claimRef"])


class TestClaimsReadAccess(FrappeTestCase):
	"""Claims carry supplier names and amounts; the read endpoints had no role check at
	all, so a dealer signed in to the portal could list every claim."""

	@staticmethod
	def _user(email, role):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0, "roles": [{"role": role}]}
			).insert(ignore_permissions=True)
		return email

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_a_dealer_cannot_read_any_claims_endpoint(self):
		frappe.set_user(self._user("claims.reader.dealer@pacific.test", "DMS Dealer"))
		for call in (
			lambda: claims_api.list_claims(),
			lambda: claims_api.get_claim("ANY-CLAIM"),
			lambda: claims_api.accumulated_claims_by_supplier(),
			lambda: claims_api.claims_pending_year_end_reconciliation(),
			lambda: claims_api.claim_summary(),
		):
			with self.assertRaises(frappe.PermissionError):
				call()

	def test_staff_can_read_the_per_supplier_accumulation(self):
		frappe.set_user(self._user("claims.reader.purchase@pacific.test", "DMS Purchase"))
		self.assertIsInstance(claims_api.accumulated_claims_by_supplier(), list)
		self.assertIn("receivable", claims_api.claim_summary())
