import uuid
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import tally_master_pull as P
from dms_erp.warehouse import tally_vouchers as V
from dms_erp.warehouse.test_fixtures import ensure_company

GSTIN = "29AAGFA8283P1ZM"


def _tag():
	return uuid.uuid4().hex[:8]


def _item(**extra):
	return {"name": f"TMP Matt Tile {_tag()} 09 Pcs", "group": f"TMP Series {_tag()}", "guid": f"tmp-{uuid.uuid4()}", "unit": "Box", "hsn": "69072100", **extra}


def _party(**extra):
	return {
		"name": f"TMP Party {_tag()}",
		"group": f"TMP Debtors {_tag()}",
		"address": ["12, Varthur Main Road", "Bangalore"],
		"state": "Karnataka",
		"pincode": "560010",
		"country": "India",
		"gstin": "",
		**extra,
	}


class TestTallyMasterPull(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		if not frappe.db.exists("UOM", "peices"):
			frappe.get_doc({"doctype": "UOM", "uom_name": "peices"}).insert(ignore_permissions=True)

	def _send(self, **records):
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True):
			return P.receive_tally_masters(company=self.company, **records)

	def test_an_item_is_made_like_the_migrated_ones_with_its_group(self):
		record = _item()
		out = self._send(items=[record])
		self.assertEqual((out["skipped"], out["created"]["items"], out["created"]["itemGroups"]), ([], [record["name"]], [record["group"]]))
		item = frappe.get_doc("Item", record["name"])
		self.assertEqual((item.stock_uom, item.has_batch_no, item.is_sales_item, item.item_group), ("Box", 1, 1, record["group"]))
		self.assertEqual({u.uom: round(u.conversion_factor, 6) for u in item.uoms}, {"Box": 1, "peices": round(1 / 9, 6)})

	def test_an_item_without_an_hsn_is_bought_but_not_sold_and_says_so(self):
		record = _item(hsn="")
		out = self._send(items=[record])
		self.assertEqual(frappe.db.get_value("Item", record["name"], "is_sales_item"), 0)
		self.assertIn("No valid HSN", out["notes"][0]["note"])

	def test_what_the_erp_already_has_is_left_exactly_as_it_is(self):
		record = _item()
		self._send(items=[record])
		frappe.db.set_value("Item", record["name"], "description", "edited by staff")
		again = self._send(items=[{**record, "hsn": "69072300"}])
		self.assertEqual((again["created"], again["already"]), ({}, 1))
		self.assertEqual(frappe.db.get_value("Item", record["name"], "description"), "edited by staff")

	def test_a_customer_is_filed_under_its_tally_group_with_its_address(self):
		record = _party()
		out = self._send(customers=[record])
		self.assertEqual(out["skipped"], [], out)
		customer = frappe.get_doc("Customer", out["created"]["customers"][0])
		self.assertEqual((customer.customer_name, customer.customer_group, customer.territory), (record["name"], record["group"], "All Territories"))
		address = frappe.get_all(
			"Dynamic Link", filters={"link_doctype": "Customer", "link_name": customer.name, "parenttype": "Address"}, pluck="parent"
		)
		self.assertEqual(len(address), 1)
		self.assertEqual(frappe.db.get_value("Address", address[0], ["city", "state", "pincode"]), ("Karnataka", "Karnataka", "560010"))

	def test_a_dealer_directly_in_a_group_that_holds_others_goes_under_its_direct_group(self):
		holder = f"TMP Holder {_tag()}"
		frappe.get_doc({"doctype": "Customer Group", "customer_group_name": holder, "parent_customer_group": "All Customer Groups", "is_group": 1}).insert(
			ignore_permissions=True
		)
		out = self._send(customers=[_party(group=holder), _party(group=holder)])
		self.assertEqual((out["skipped"], out["created"]["customerGroups"]), ([], [f"{holder} (Direct)"]))
		self.assertEqual({frappe.db.get_value("Customer", n, "customer_group") for n in out["created"]["customers"]}, {f"{holder} (Direct)"})

	def _account_group(self, root_type="Expense"):
		label = f"TMP Group {_tag()}"
		top = frappe.db.get_value("Account", {"company": self.company, "root_type": root_type, "is_group": 1, "parent_account": ["is", "not set"]})
		doc = frappe.get_doc({"doctype": "Account", "account_name": label, "parent_account": top, "company": self.company, "is_group": 1})
		doc.insert(ignore_permissions=True)
		return label, doc.name

	def test_an_account_is_made_under_the_group_of_the_same_name_as_its_tally_group(self):
		group, parent = self._account_group()
		name = f"TMP Ledger {_tag()}"
		out = self._send(accounts=[{"name": name, "group": group, "kind": "account"}])
		self.assertEqual((out["skipped"], out["created"]["accounts"]), ([], [name]))
		account = frappe.get_doc("Account", V._posting_account(name, self.company))
		self.assertEqual((account.parent_account, account.root_type, account.is_group), (parent, "Expense", 0))
		self.assertEqual(self._log("Account", name).status, "Success")
		again = self._send(accounts=[{"name": name, "group": group, "kind": "account"}])
		self.assertEqual((again["created"], again["already"]), ({}, 1))

	def test_a_tax_or_bank_ledger_gets_the_account_type_the_import_needs(self):
		group, _parent = self._account_group("Liability")
		for kind, wanted in (("tax", "Tax"), ("bank", "Bank"), ("cash", "Cash"), ("roundoff", "Round Off")):
			name = f"TMP {kind} {_tag()}"
			self._send(accounts=[{"name": name, "group": group, "kind": kind}])
			self.assertEqual(frappe.db.get_value("Account", V._posting_account(name, self.company), "account_type"), wanted)

	def test_an_account_whose_tally_group_is_not_in_the_chart_is_left_for_the_accountant(self):
		name = f"TMP Lost Ledger {_tag()}"
		out = self._send(accounts=[{"name": name, "group": f"TMP No Such Group {_tag()}", "kind": "account"}])
		self.assertEqual(out["created"], {})
		self.assertIsNone(V._account(name, self.company))
		row = self._log("Account", name)
		self.assertEqual(row.status, "Not placed")
		self.assertIn("create the account by hand", row.message)

	def test_a_ledger_named_like_a_group_gets_the_ledger_leaf_inside_it(self):
		group, parent = self._account_group()
		out = self._send(accounts=[{"name": group, "group": "anything", "kind": "account"}])
		self.assertEqual(out["created"]["accounts"], [group], out)
		leaf = V._posting_account(group, self.company)
		self.assertEqual(frappe.db.get_value("Account", leaf, ["account_name", "parent_account"]), (f"{group} (Ledger)", parent))

	def test_an_account_spelled_only_slightly_differently_is_not_made_twice(self):
		group, _parent = self._account_group()
		name = f"TMP Binder Clip {_tag()}"
		self._send(accounts=[{"name": name, "group": group, "kind": "account"}])
		out = self._send(accounts=[{"name": name.replace("Binder Clip", "Binder-Clip."), "group": group, "kind": "account"}])
		self.assertEqual(out["created"], {})
		self.assertIn("spacing or punctuation", out["skipped"][0]["reason"])

	def _log(self, doctype, name):
		return frappe.db.get_value("Tally Sync Log", {"reference_doctype": doctype, "reference_name": name}, ["status", "message", "attempts"], as_dict=True)

	def test_what_is_created_and_what_is_not_are_both_in_the_sync_log(self):
		good, bad = _item(), _item(unit="NoSuchUnit")
		self._send(items=[good, bad])
		self.assertEqual(self._log("Item", good["name"]).status, "Success")
		row = self._log("Item", bad["name"])
		self.assertEqual(row.status, "Not placed")
		self.assertIn("Unit not in the ERP: NoSuchUnit", row.message)
		# fixed and pulled again: the same row turns into a success instead of piling up
		self._send(items=[{**bad, "unit": "Box"}])
		row = self._log("Item", bad["name"])
		self.assertEqual((row.status, row.attempts), ("Success", 2))

	def test_a_name_tally_gave_no_details_for_is_logged(self):
		name = f"TMP Ghost {_tag()}"
		out = self._send(unreadable=[{"kind": "customers", "name": name}])
		self.assertEqual(out["skipped"][0]["name"], name)
		self.assertEqual(self._log("Customer", name).status, "Not placed")

	def test_a_party_spelled_only_slightly_differently_is_not_made_twice(self):
		record = _party()
		self._send(customers=[record])
		other = record["name"].replace("TMP Party ", "T.M.P Party-")
		out = self._send(customers=[{**record, "name": other}])
		self.assertEqual(out["created"].get("customers"), None, out)
		self.assertIn("spacing or punctuation", out["skipped"][0]["reason"])
		self.assertEqual(self._log("Customer", other).status, "Not placed")

	def test_a_second_party_with_the_same_gstin_is_left_for_a_person(self):
		if not frappe.get_meta("Customer").has_field("gstin"):
			self.skipTest("India Compliance is not installed")
		gstin = "29ABHPS4411M1Z8"
		frappe.db.set_value("Customer", {"gstin": gstin}, "gstin", "", update_modified=False)  # rolled back with the test
		first = self._send(customers=[_party(gstin=gstin)])
		second = self._send(customers=[_party(gstin=gstin)])
		self.assertEqual(len(first["created"]["customers"]), 1, first)
		self.assertIn("same GSTIN", second["skipped"][0]["reason"])

	def test_an_item_spelled_only_slightly_differently_is_not_made_twice(self):
		record = _item()
		self._send(items=[record])
		out = self._send(items=[{**record, "name": record["name"].replace(" 09 Pcs", " - 09 Pcs"), "guid": f"tmp-{uuid.uuid4()}"}])
		self.assertEqual(out["created"], {})
		self.assertIn("spacing or punctuation", out["skipped"][0]["reason"])

	def test_a_godown_whose_parent_is_missing_is_not_put_somewhere_else(self):
		child = f"TMP Orphan Bay {_tag()}"
		out = self._send(godowns=[{"name": child, "parent": f"TMP Nowhere {_tag()}", "has_children": False}])
		self.assertEqual(out["created"], {})
		self.assertIn("parent godown", out["skipped"][0]["reason"])
		self.assertFalse(frappe.db.exists("Warehouse", {"warehouse_name": child}))

	def test_a_bad_gstin_does_not_hold_back_the_dealer(self):
		record = _party(gstin="NOT-A-GSTIN")
		out = self._send(customers=[record])
		self.assertEqual(len(out["created"]["customers"]), 1, out)
		self.assertTrue(any("GSTIN" in n["note"] for n in out["notes"]) or not frappe.db.get_value("Customer", out["created"]["customers"][0], "gstin"))

	def test_a_supplier_is_made_once(self):
		record = _party(gstin="")
		first, again = self._send(suppliers=[record]), self._send(suppliers=[record])
		self.assertEqual(len(first["created"]["suppliers"]), 1, first)
		self.assertEqual((again["created"], again["already"]), ({}, 1))

	def test_one_record_erpnext_refuses_does_not_stop_the_others(self):
		bad, good = _item(unit="NoSuchUnit"), _item()
		out = self._send(items=[bad, good])
		self.assertEqual(out["created"]["items"], [good["name"]])
		self.assertEqual((out["skipped"][0]["name"], out["skipped"][0]["kind"]), (bad["name"], "items"))
		self.assertFalse(frappe.db.exists("Item", bad["name"]))

	def test_a_lock_held_by_somebody_else_stops_the_request_instead_of_being_blamed_on_each_record(self):
		with patch.object(P, "_make_item", side_effect=frappe.QueryTimeoutError), self.assertRaises(frappe.QueryTimeoutError):
			self._send(items=[_item(), _item()])

	def test_godowns_are_made_parent_first_and_a_holder_of_others_gets_a_main_leaf(self):
		parent, child = f"TMP Godown {_tag()}", f"TMP Bay {_tag()}"
		out = self._send(godowns=[{"name": child, "parent": parent, "has_children": False}, {"name": parent, "parent": "", "has_children": True}])
		self.assertEqual(out["skipped"], [], out)
		holder = frappe.db.get_value("Warehouse", {"warehouse_name": parent, "company": self.company}, ["name", "is_group"], as_dict=True)
		self.assertEqual(holder.is_group, 1)
		self.assertEqual(frappe.db.get_value("Warehouse", {"warehouse_name": child, "company": self.company}, "parent_warehouse"), holder.name)
		self.assertTrue(V.resolve_warehouse(parent, self.company, {}))  # a voucher naming the parent finds its "(Main)" leaf
		again = self._send(godowns=[{"name": parent, "parent": "", "has_children": True}])
		self.assertEqual((again["created"], again["already"]), ({}, 1))

	def test_the_kill_switch_stops_it(self):
		off = patch.dict(frappe.local.conf, {"dms_erp_tally_vouchers_enabled": 0})
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", False), off, self.assertRaises(frappe.ValidationError):
			P.receive_tally_masters(items=[_item()], company=self.company)
