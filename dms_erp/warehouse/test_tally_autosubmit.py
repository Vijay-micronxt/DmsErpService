from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import tally_settings as S
from dms_erp.warehouse import tally_vouchers as V
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer, make_supplier
from dms_erp.warehouse.test_tally_money import _line
from dms_erp.warehouse.test_tally_money import _voucher as _money_voucher
from dms_erp.warehouse.test_tally_vouchers import ITEM, _account, _item, _row, _voucher

CUSTOMER = "TV Test Customer"
SUPPLIER = "TV Test Supplier"


def _fake_submit(refuse=None, seen=None):
	"""A stand-in for Document.submit that marks the document submitted in the database, or refuses the way
	ERPNext does. What is under test is which documents the import submits, in what order, and what it does
	with a refusal -- not ERPNext's own submit, which needs real stock and ledgers to run."""
	refuse = refuse if refuse is not None else (lambda doc, n: None)
	count = {}

	def submit(self):
		count[self.name] = count.get(self.name, 0) + 1
		if seen is not None:
			seen.append(self.name)
		reason = refuse(self, count[self.name])
		if reason:
			frappe.throw(reason)
		frappe.db.set_value(self.doctype, self.name, "docstatus", 1, update_modified=False)

	return submit


class TestAutoSubmit(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		_item(ITEM, 1)
		make_dealer(CUSTOMER)
		make_supplier(SUPPLIER)
		_account(cls.company, "TV Sales", "Income")
		_account(cls.company, "TV Purchase", "Expense")
		cls.wh = frappe.db.get_value("Warehouse", {"warehouse_name": "TV Godown", "company": cls.company}) or (
			frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "TV Godown", "company": cls.company}).insert(ignore_permissions=True).name
		)
		if not frappe.db.exists("Batch", "TV-B1"):
			frappe.get_doc({"doctype": "Batch", "batch_id": "TV-B1", "item": ITEM}).insert(ignore_permissions=True)

	def setUp(self):
		super().setUp()
		frappe.db.delete("Tally Sync Log")

	def _tick(self, **by_type):
		"""Tick "Submit automatically" for the named voucher types (value is the tick; ('x', False) also unticks Import)."""
		doc = frappe.get_doc("Tally Sync Settings")
		doc.ensure_rows()
		for row in doc.import_types:
			row.auto_submit = 0
			row.enabled = 1  # a test that switched an import off must not leak into the next one
			if row.voucher_type in by_type:
				value = by_type[row.voucher_type]
				row.auto_submit = 1 if value else 0
				if value == "import-off":
					row.enabled = 0
		doc.save(ignore_permissions=True)

	def _run(self, vouchers, submit=None):
		with (
			patch.object(V, "TALLY_VOUCHERS_ENABLED", True),
			patch.object(V, "piece_unit", return_value=("peices", 9)),
			patch.object(Document, "submit", submit or _fake_submit()),
		):
			return V.receive_tally_vouchers(vouchers, company=self.company)

	def test_a_real_sale_with_no_stock_behind_it_is_refused_by_erpnext_and_stays_a_draft(self):
		# The case that motivates keeping drafts at all: Tally lets a batch go below zero, ERPNext does not.
		self._tick(Sales=True)
		frappe.db.delete("Bin", {"item_code": ITEM})
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True), patch.object(V, "piece_unit", return_value=("peices", 9)):
			out = V.receive_tally_vouchers([_voucher("Sales", [_row(quantity="900 Box 0 peices")])], company=self.company)
		made = out["created"][0]
		self.assertEqual((out["submitted"], len(out["notSubmitted"])), (0, 1))
		self.assertEqual(self._docstatus(made), 0)
		self.assertTrue(frappe.db.exists("Sales Invoice", made["name"]))  # the draft survived the rolled-back submit
		self.assertIn("could not be submitted automatically", self._log(made["name"])["message"])

	def test_a_refusal_is_shown_as_plain_text_not_markup(self):
		self.assertEqual(
			V._plain("Batch No <strong>A-1</strong> of an Item <strong>Tile</strong>has negative stock"),
			"Batch No A-1 of an Item Tile has negative stock",
		)

	def _docstatus(self, entry):
		return frappe.db.get_value(entry["doctype"], entry["name"], "docstatus")

	def _log(self, name):
		return frappe.db.get_value("Tally Sync Log", {"reference_name": name}, ["status", "message"], as_dict=True)

	def test_by_default_every_imported_type_is_submitted_automatically(self):
		frappe.db.delete("Tally Sync Import Type", {"parent": "Tally Sync Settings"})  # settings never saved
		self.assertEqual(S.auto_submit_types(), set(S.DEFAULT_IMPORT_TYPES))
		doc = frappe.get_doc("Tally Sync Settings")
		doc.ensure_rows()
		self.assertTrue(all(row.auto_submit for row in doc.import_types))
		# the Purchase Order types and the plain Journal are listed but off until somebody ticks them
		self.assertEqual({r.voucher_type for r in doc.import_types if not r.enabled}, set(S.OPT_IN_TYPES))

	def test_nothing_is_submitted_when_no_type_is_ticked(self):
		self._tick()
		out = self._run([_voucher("Sales", [_row()])])
		self.assertEqual((out["submitted"], out["notSubmitted"]), (0, []))
		self.assertEqual(self._docstatus(out["created"][0]), 0)
		self.assertEqual(self._log(out["created"][0]["name"])["message"], "Draft made; check it, then submit.")

	def test_a_ticked_type_is_submitted_and_the_log_says_so(self):
		self._tick(Sales=True)
		out = self._run([_voucher("Sales", [_row()])])
		made = out["created"][0]
		self.assertEqual((out["submitted"], self._docstatus(made)), (1, 1))
		self.assertEqual(self._log(made["name"])["message"], "Draft made and submitted automatically.")

	def test_only_the_ticked_types_are_submitted(self):
		self._tick(Purchase=True)
		out = self._run([_voucher("Sales", [_row()]), _voucher("Purchase", [_row(account="TV Purchase")])])
		by_type = {c["type"]: self._docstatus(c) for c in out["created"]}
		self.assertEqual(by_type, {"Sales": 0, "Purchase": 1})

	def test_a_type_that_is_not_imported_is_never_auto_submitted(self):
		self._tick(Sales="import-off")
		self.assertNotIn("Sales", S.auto_submit_types())

	def test_a_refused_submit_leaves_the_draft_with_the_reason_and_the_rest_still_go(self):
		self._tick(Sales=True)
		bad, good = _voucher("Sales", [_row()]), _voucher("Sales", [_row()])
		refused = {}

		def refuse(doc, n):
			if not refused:  # the first document submitted is refused every time
				refused["name"] = doc.name
			return "Insufficient stock for the batch." if doc.name == refused["name"] else None

		out = self._run([bad, good], submit=_fake_submit(refuse))
		self.assertEqual(out["submitted"], 1)
		self.assertEqual(len(out["notSubmitted"]), 1)
		left = out["notSubmitted"][0]
		self.assertEqual((left["name"], left["reason"]), (refused["name"], "Insufficient stock for the batch."))
		self.assertEqual(frappe.db.get_value("Sales Invoice", refused["name"], "docstatus"), 0)
		message = self._log(refused["name"])["message"]
		self.assertIn("could not be submitted automatically", message)
		self.assertIn("Insufficient stock for the batch.", message)
		self.assertEqual(self._log(refused["name"])["status"], "Success")  # the draft was made

	def test_a_document_refused_only_for_what_was_not_on_the_books_yet_goes_in_the_second_pass(self):
		self._tick(Sales=True, Purchase=True)
		order = []

		def refuse(doc, n):
			# the sale is refused the first time round, as if the stock behind it had not been submitted yet
			return "Insufficient stock." if doc.doctype == "Sales Invoice" and n == 1 else None

		out = self._run(
			[_voucher("Sales", [_row()]), _voucher("Purchase", [_row(account="TV Purchase")])],
			submit=_fake_submit(refuse, seen=order),
		)
		self.assertEqual((out["submitted"], out["notSubmitted"]), (2, []))
		self.assertEqual(len(order), 3)  # two first-pass submits, then the sale again

	def test_drafts_are_submitted_in_date_order_so_stock_comes_in_before_it_goes_out(self):
		self._tick(Sales=True, Purchase=True)
		order = []
		sale = _voucher("Sales", [_row()], date="20260825")
		purchase = _voucher("Purchase", [_row(account="TV Purchase")], date="20260825")
		out = self._run([sale, purchase], submit=_fake_submit(seen=order))
		types = {c["name"]: c["type"] for c in out["created"]}
		self.assertEqual([types[n] for n in order], ["Purchase", "Sales"])

	def test_the_agent_gets_the_counts_in_the_result(self):
		self._tick(Sales=True)
		out = self._run([_voucher("Sales", [_row()])], submit=_fake_submit(lambda doc, n: "No."))
		self.assertEqual((out["submitted"], len(out["notSubmitted"])), (0, 1))
		self.assertEqual(set(out["notSubmitted"][0]), {"type", "voucher", "doctype", "name", "reason"})


class TestAutoSubmitRealSubmit(FrappeTestCase):
	"""One case through ERPNext's own submit, no stand-in: a bank receipt moves no stock, so it needs nothing
	but accounts, and it proves the savepoint / permission handling holds against the real thing."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		make_dealer("AS Real Customer")
		cls.bank = _account(cls.company, "AS Bank", "Asset", "Bank")

	def test_a_bank_receipt_is_really_submitted_and_posts_balanced_entries(self):
		doc = frappe.get_doc("Tally Sync Settings")
		doc.ensure_rows()
		for row in doc.import_types:
			row.enabled = 1
			row.auto_submit = 1 if row.voucher_type == "Bank Receipt" else 0
		doc.save(ignore_permissions=True)
		voucher = _money_voucher("Bank Receipt", [_line("AS Real Customer", 7321), _line("AS Bank", -7321, instrument="ASREAL1", instrument_date="20260808")])
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True):
			out = V.receive_tally_vouchers([voucher], company=self.company)
		self.assertEqual((out["unplacedTotal"], out["submitted"], out["notSubmitted"]), (0, 1, []), out)
		made = out["created"][0]
		self.assertEqual(frappe.db.get_value("Payment Entry", made["name"], "docstatus"), 1)
		gl = frappe.get_all("GL Entry", filters={"voucher_no": made["name"], "is_cancelled": 0}, fields=["debit", "credit"])
		self.assertEqual(len(gl), 2)
		self.assertEqual(round(sum(g.debit for g in gl), 2), round(sum(g.credit for g in gl), 2))
