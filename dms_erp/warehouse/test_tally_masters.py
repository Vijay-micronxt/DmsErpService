from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import tally_masters as M
from dms_erp.warehouse import tally_vouchers as V
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer, make_supplier
from dms_erp.warehouse.test_tally_vouchers import _account, _item

CUSTOMER = "TMA Test Customer"
SUPPLIER = "TMA Test Supplier"
ITEM = "TMA Test Item"


def _ledger(name, kind):
	return {"name": name, "kind": kind}


class TestTallyMasters(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		make_dealer(CUSTOMER)
		make_supplier(SUPPLIER)
		_item(ITEM, 1)
		cls.bank = _account(cls.company, "TMA Bank", "Asset", "Bank")
		cls.untyped_bank = _account(cls.company, "TMA Bank Without Type", "Asset")
		cls.tax = _account(cls.company, "TMA Output Tax", "Liability", "Tax")
		cls.expense = _account(cls.company, "TMA Water", "Expense")
		abbr = frappe.get_cached_value("Company", cls.company, "abbr")
		parent = frappe.db.get_value("Account", {"company": cls.company, "root_type": "Expense", "is_group": 1, "parent_account": ["is", "set"]})
		for name in ("TMA Loading Charges", "TMA Unloading Charges"):
			if not frappe.db.exists("Account", f"{name} - {abbr}"):
				frappe.get_doc({"doctype": "Account", "account_name": name, "parent_account": parent, "company": cls.company, "is_group": 1}).insert(ignore_permissions=True)
		leaf_parent = f"TMA Loading Charges - {abbr}"
		if not frappe.db.exists("Account", f"TMA Loading Charges (Ledger) - {abbr}"):
			frappe.get_doc({"doctype": "Account", "account_name": "TMA Loading Charges (Ledger)", "parent_account": leaf_parent, "company": cls.company, "is_group": 0}).insert(ignore_permissions=True)
		if not frappe.db.get_value("Warehouse", {"warehouse_name": "TMA Godown", "company": cls.company}):
			frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "TMA Godown", "company": cls.company}).insert(ignore_permissions=True)

	def _check(self, ledgers=(), items=(), godowns=()):
		return M.check_tally_masters(list(ledgers), list(items), list(godowns), company=self.company)

	def test_what_the_erp_has_is_not_reported_and_what_it_lacks_is(self):
		out = self._check(
			ledgers=[_ledger(CUSTOMER, "customer"), _ledger("TMA Nobody Ltd", "customer"), _ledger(SUPPLIER, "supplier"), _ledger("TMA Nobody Supplies", "supplier"), _ledger("TMA Water", "account"), _ledger("TMA No Such Ledger", "account")],
			items=[ITEM, "TMA No Such Item"],
			godowns=["TMA Godown", "TMA No Such Godown"],
		)
		self.assertEqual(out["missing"]["customers"], ["TMA Nobody Ltd"])
		self.assertEqual(out["missing"]["suppliers"], ["TMA Nobody Supplies"])
		self.assertEqual(out["missing"]["accounts"], ["TMA No Such Ledger"])
		self.assertEqual(out["missing"]["stockItems"], ["TMA No Such Item"])
		self.assertEqual(out["missing"]["godowns"], ["TMA No Such Godown"])
		self.assertEqual(out["counts"]["customers"], {"inTally": 2, "missing": 1})
		self.assertEqual(out["wrong"], {})

	def test_an_item_whose_tally_name_differs_only_in_spaces_or_capitals_is_not_missing(self):
		spaced = ITEM.replace(" ", "  ", 1).upper()
		self.assertNotEqual(spaced, ITEM)
		out = self._check(items=[spaced, "TMA No Such Item"])
		self.assertEqual(out["missing"]["stockItems"], ["TMA No Such Item"])

	def test_names_are_matched_ignoring_case_as_the_import_does(self):
		out = self._check(
			ledgers=[_ledger(CUSTOMER.upper(), "customer"), _ledger(SUPPLIER.lower(), "supplier"), _ledger("tma water", "account"), _ledger("TMA LOADING CHARGES", "account")],
			items=[ITEM.upper()],
		)
		self.assertEqual({k: v for k, v in out["missingTotal"].items() if v}, {})
		self.assertEqual(out["wrong"], {})

	def test_a_godown_found_by_its_main_leaf_counts_as_present(self):
		abbr = frappe.get_cached_value("Company", self.company, "abbr")
		group = frappe.db.get_value("Warehouse", {"warehouse_name": "TMA Parent Godown", "company": self.company}) or frappe.get_doc(
			{"doctype": "Warehouse", "warehouse_name": "TMA Parent Godown", "company": self.company, "is_group": 1}
		).insert(ignore_permissions=True).name
		if not frappe.db.get_value("Warehouse", {"warehouse_name": "TMA Parent Godown (Main)", "company": self.company}):
			frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "TMA Parent Godown (Main)", "company": self.company, "parent_warehouse": group}).insert(ignore_permissions=True)
		self.assertEqual(self._check(godowns=["TMA Parent Godown"])["missing"]["godowns"], [])
		self.assertTrue(abbr)

	def test_a_bank_or_tax_ledger_whose_account_has_the_wrong_type_is_flagged(self):
		out = self._check(ledgers=[_ledger("TMA Bank", "bank"), _ledger("TMA Bank Without Type", "bank"), _ledger("TMA Output Tax", "tax"), _ledger("TMA Water", "tax")])
		problems = out["wrong"]
		self.assertEqual(list(problems), ["bank ledger whose account is not of type Bank", "tax ledger whose account is not of type Tax"])
		self.assertIn("TMA Bank Without Type", problems["bank ledger whose account is not of type Bank"][0])
		self.assertIn("TMA Water", problems["tax ledger whose account is not of type Tax"][0])
		self.assertEqual(len(problems["bank ledger whose account is not of type Bank"]), 1)

	def test_a_group_account_needs_a_ledger_leaf_to_post_to(self):
		out = self._check(ledgers=[_ledger("TMA Loading Charges", "account"), _ledger("TMA Unloading Charges", "account")])
		bad = next(v for k, v in out["wrong"].items() if "GROUP account" in k)
		self.assertEqual(bad, ["TMA Unloading Charges"])  # Loading has its "(Ledger)" leaf, Unloading has none
		self.assertEqual(out["missing"]["accounts"], ["TMA Unloading Charges"])

	def test_the_settings_the_import_relies_on_are_listed(self):
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", False), patch.dict(frappe.local.conf, {"dms_erp_tally_vouchers_enabled": 0}):
			off = {r["check"]: r for r in self._check()["setup"]}
		self.assertFalse(off["Import switched on (Tally Sync Settings)"]["ok"])
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True):
			on = {r["check"]: r for r in self._check()["setup"]}
		self.assertTrue(on["Import switched on (Tally Sync Settings)"]["ok"])
		for doctype in V.GUID_DOCTYPES:
			self.assertIn(f"{doctype} has the Tally id field (tally_guid)", on)

	def test_it_reads_json_as_the_agent_sends_it_and_refuses_a_flood(self):
		import json

		out = M.check_tally_masters(json.dumps([_ledger(CUSTOMER, "customer")]), json.dumps([ITEM]), json.dumps(["TMA Godown"]), company=self.company)
		self.assertEqual(out["missingTotal"], {"customers": 0, "suppliers": 0, "accounts": 0, "stockItems": 0, "godowns": 0})
		with self.assertRaises(frappe.ValidationError):
			M.check_tally_masters([_ledger(f"n{i}", "account") for i in range(M.MAX_NAMES + 1)], [], [], company=self.company)

	def test_an_unknown_company_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			M.check_tally_masters([], [], [], company="No Such Company")

	def test_it_changes_nothing(self):
		before = (frappe.db.count("Customer"), frappe.db.count("Item"), frappe.db.count("Account"), frappe.db.count("Warehouse"))
		self._check(ledgers=[_ledger("TMA Nobody Ltd", "customer"), _ledger("TMA No Such Ledger", "account")], items=["TMA No Such Item"], godowns=["TMA No Such Godown"])
		self.assertEqual(before, (frappe.db.count("Customer"), frappe.db.count("Item"), frappe.db.count("Account"), frappe.db.count("Warehouse")))
