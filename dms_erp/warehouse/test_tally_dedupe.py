import uuid
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import tally_settings as S
from dms_erp.warehouse import tally_vouchers as V
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	keep_drafts,
	make_dealer,
	make_supplier,
)
from dms_erp.warehouse.test_tally_money import _line
from dms_erp.warehouse.test_tally_money import _voucher as _money_voucher
from dms_erp.warehouse.test_tally_vouchers import ITEM, _account, _item, _row, _voucher

CUSTOMER = "TV Test Customer"
SUPPLIER = "TV Test Supplier"
OTHER_SUPPLIER = "TD Other Supplier"
DAY = "20260825"


class TestAlreadyInTheErp(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		_item(ITEM, 1)
		make_dealer(CUSTOMER)
		make_supplier(SUPPLIER)
		make_supplier(OTHER_SUPPLIER)
		_account(cls.company, "TV Sales", "Income")
		_account(cls.company, "TV Purchase", "Expense")
		_account(cls.company, "TD Bank", "Asset", "Bank")
		_account(cls.company, "TD Cash", "Asset", "Cash")
		from dms_erp.warehouse.tally_settings import ensure_state_fields

		ensure_state_fields("Sales Invoice")
		cls.wh = frappe.db.get_value("Warehouse", {"warehouse_name": "TV Godown", "company": cls.company}) or (
			frappe.get_doc({"doctype": "Warehouse", "warehouse_name": "TV Godown", "company": cls.company}).insert(ignore_permissions=True).name
		)
		if not frappe.db.exists("Batch", "TV-B1"):
			frappe.get_doc({"doctype": "Batch", "batch_id": "TV-B1", "item": ITEM}).insert(ignore_permissions=True)

	def setUp(self):
		super().setUp()
		keep_drafts(self)
		frappe.db.delete("Tally Sync Log")
		# its own cheque / transfer number, so nothing an earlier test made can match this test's receipts
		self.inst = f"CMS{uuid.uuid4().hex[:8]}"

	def _run(self, vouchers):
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True), patch.object(V, "piece_unit", return_value=("peices", 9)):
			return V.receive_tally_vouchers(vouchers, company=self.company)

	def _erp_typed(self, out, **values):
		"""Turn the first draft the import made into one 'typed in the ERP': no Tally id and no Tally voucher number, as a
		person would have made it."""
		made = out["created"][0]
		frappe.db.set_value(made["doctype"], made["name"], {"tally_guid": None, "tally_voucher_no": None, "tally_voucher_type": None, **values}, update_modified=False)
		return made["doctype"], made["name"]

	def _log(self, **filters):
		return frappe.db.get_value("Tally Sync Log", filters, ["status", "message", "reference_name"], as_dict=True)

	# ---------------------------------------------------------------- a sale the ERP sent to Tally
	def test_a_sales_voucher_the_erp_sent_is_not_pulled_back_as_a_second_invoice(self):
		first = self._run([_voucher("Sales", [_row()], number="X-1")])
		dt, name = self._erp_typed(first, tally_synced_voucher_no="TS-100", tally_sync_status="Synced", posting_date="2026-08-25")
		again = self._run([_voucher("Sales", [_row()], number="TS-100", date=DAY)])
		self.assertEqual((again["created"], again["alreadyInErp"]), ([], 1))
		self.assertEqual((again["matchedExisting"][0]["doctype"], again["matchedExisting"][0]["name"]), (dt, name))
		self.assertEqual(self._log(reference_name=name)["status"], "Skipped")
		self.assertIn("not made again", self._log(reference_name=name)["message"])

	# ---------------------------------------------------------------- imported by hand or from Excel: a number but no Tally id
	def test_a_sale_carrying_the_tally_number_but_no_tally_id_is_not_made_again_and_gets_the_id_remembered(self):
		first = self._run([_voucher("Sales", [_row()], number="PI/05342/26-27")])
		dt, name = self._erp_typed(first, tally_voucher_type="Sales", tally_voucher_no="PI/05342/26-27")
		again = self._run([_voucher("Sales", [_row()], number="PI/05342/26-27", date=DAY)])
		self.assertEqual((again["created"], again["alreadyInErp"]), ([], 1))
		self.assertEqual((again["matchedExisting"][0]["doctype"], again["matchedExisting"][0]["name"]), (dt, name))
		self.assertIn("without Tally's id", again["matchedExisting"][0]["why"])
		self.assertEqual(self._log(reference_name=name)["status"], "Skipped")
		self.assertTrue(frappe.db.get_value(dt, name, "tally_guid"))  # remembered, so the next run finds it by id

	def test_a_different_number_is_a_different_sale_and_a_return_is_not_mistaken_for_an_invoice(self):
		first = self._run([_voucher("Sales", [_row()], number="X-IMP-1")])
		self._erp_typed(first, tally_voucher_type="Sales", tally_voucher_no="PI/05343/26-27")
		other = self._run([_voucher("Sales", [_row()], number="PI/05344/26-27", date=DAY)])
		self.assertEqual(len(other["created"]), 1)
		# a credit note is a return, the invoice is not
		self.assertIsNone(V.already_in_erp(_voucher("Credit Note", [_row(amount=-5000)], number="PI/05343/26-27", date=DAY), self.company))

	def test_the_same_number_is_found_for_a_purchase_and_a_delivery_note_too(self):
		purchase = self._run([_voucher("Purchase", [_row(account="TV Purchase")], number="X-IMP-2")])
		pdt, pname = self._erp_typed(purchase, tally_voucher_type="Purchase", tally_voucher_no="214/26-27")
		self.assertEqual(V.already_in_erp(_voucher("Purchase", [_row(account="TV Purchase")], number="214/26-27", date=DAY), self.company)[:2], (pdt, pname))
		note = self._run([_voucher("Delivery Note", [_row()], number="X-IMP-3")])
		ndt, nname = self._erp_typed(note, tally_voucher_type="Delivery Note", tally_voucher_no="4402/26-27")
		self.assertEqual(V.already_in_erp(_voucher("Delivery Note", [_row()], number="4402/26-27", date=DAY), self.company)[:2], (ndt, nname))

	# ---------------------------------------------------------------- a number alone does not identify a voucher
	# Pacific's Tally numbers Purchase and Purchase Transit separately, both from plain 1, 2, 3: all 83 of its Transit numbers
	# are also a Purchase number, nearly all from another supplier. Matching on the number alone skipped them, stock and all.
	def _held_purchase(self, number, **values):
		"""A purchase the ERP holds under this Tally number, without a Tally id (so only the number match could find it)."""
		out = self._run([_voucher("Purchase", [_row(account="TV Purchase")], number=number, reference=f"OLD-{uuid.uuid4().hex[:8]}")])
		return self._erp_typed(out, **{"tally_voucher_type": "Purchase", "tally_voucher_no": number, **values})

	def _arriving(self, number, vtype="Purchase", **kwargs):
		kwargs.setdefault("reference", f"NEW-{uuid.uuid4().hex[:8]}")
		return _voucher(vtype, [_row(account="TV Purchase")], number=number, date=DAY, **kwargs)

	def test_the_same_number_on_another_voucher_type_is_a_new_voucher(self):
		number = f"T{uuid.uuid4().hex[:8]}"
		self._held_purchase(number)
		out = self._run([self._arriving(number, "Purchase Transit")])
		self.assertEqual((len(out["created"]), out["alreadyInErp"]), (1, 0), out)

	def test_the_same_number_and_type_from_another_supplier_is_a_new_voucher(self):
		number = f"T{uuid.uuid4().hex[:8]}"
		self._held_purchase(number)
		out = self._run([self._arriving(number, party=OTHER_SUPPLIER)])
		self.assertEqual((len(out["created"]), out["alreadyInErp"]), (1, 0), out)

	def test_the_same_number_type_and_supplier_in_another_financial_year_is_a_new_voucher(self):
		number = f"T{uuid.uuid4().hex[:8]}"
		self._held_purchase(number, posting_date="2024-06-10")
		out = self._run([self._arriving(number)])
		self.assertEqual((len(out["created"]), out["alreadyInErp"]), (1, 0), out)

	def test_a_document_that_already_belongs_to_another_tally_voucher_is_never_matched_by_number(self):
		number = f"T{uuid.uuid4().hex[:8]}"
		self._held_purchase(number, tally_guid=f"someone-else-{number}")
		out = self._run([self._arriving(number)])
		self.assertEqual((len(out["created"]), out["alreadyInErp"]), (1, 0), out)

	def test_a_document_typed_with_the_number_but_no_voucher_type_is_still_matched(self):
		number = f"T{uuid.uuid4().hex[:8]}"
		_dt, name = self._held_purchase(number, tally_voucher_type=None)
		out = self._run([self._arriving(number)])
		self.assertEqual((out["created"], out["alreadyInErp"]), ([], 1), out)
		self.assertEqual(out["matchedExisting"][0]["name"], name)

	def test_a_sent_sale_with_the_same_number_to_another_dealer_is_a_different_sale(self):
		make_dealer("TD Other Customer")
		number = f"TS{uuid.uuid4().hex[:8]}"
		first = self._run([_voucher("Sales", [_row()], number=f"X{number}")])
		self._erp_typed(first, tally_synced_voucher_no=number, tally_sync_status="Synced", posting_date="2026-08-25")
		out = self._run([_voucher("Sales", [_row()], number=number, date=DAY, party="TD Other Customer")])
		self.assertEqual((len(out["created"]), out["alreadyInErp"]), (1, 0), out)

	def test_a_sent_purchase_does_not_swallow_the_same_number_of_another_voucher_type(self):
		from dms_erp.warehouse.tally_settings import ensure_state_fields

		ensure_state_fields("Purchase Invoice")
		number = f"TP{uuid.uuid4().hex[:8]}"
		self._held_purchase(f"X{number}", tally_voucher_type=None, tally_voucher_no=None, tally_synced_voucher_no=number, tally_sync_status="Synced", posting_date="2026-08-25")
		self.assertIsNone(V.already_in_erp(self._arriving(number, "Purchase Transit"), self.company))
		self.assertIsNotNone(V.already_in_erp(self._arriving(number, "Purchase (New)"), self.company))

	def test_the_same_bill_number_from_the_same_supplier_in_another_financial_year_is_a_new_invoice(self):
		bill = f"B{uuid.uuid4().hex[:8]}"
		out = self._run([_voucher("Purchase", [_row(account="TV Purchase")], reference=bill)])
		self._erp_typed(out, posting_date="2024-06-10")
		self.assertIsNone(V.already_in_erp(self._arriving("no-such-number", reference=bill), self.company))

	def test_without_a_bill_number_the_voucher_number_only_matches_within_its_own_voucher_type(self):
		number = f"T{uuid.uuid4().hex[:8]}"
		self._held_purchase(number, bill_no=number)
		self.assertIsNone(V.already_in_erp(self._arriving(number, "Purchase Transit", reference=""), self.company))

	def test_the_same_number_in_another_month_or_a_different_number_is_a_different_voucher(self):
		first = self._run([_voucher("Sales", [_row()], number="X-2")])
		self._erp_typed(first, tally_synced_voucher_no="TS-200", tally_sync_status="Synced", posting_date="2026-08-25")
		other_month = self._run([_voucher("Sales", [_row()], number="TS-200", date="20260915")])
		other_number = self._run([_voucher("Sales", [_row()], number="TS-201", date=DAY)])
		self.assertEqual((len(other_month["created"]), len(other_number["created"])), (1, 1))

	def test_an_unlicensed_tally_that_moves_a_voucher_to_the_1st_still_matches_the_erp_document_of_that_month(self):
		first = self._run([_voucher("Sales", [_row()], number="X-5")])
		self._erp_typed(first, tally_synced_voucher_no="TS-500", tally_sync_status="Synced", posting_date="2026-08-25")
		moved = self._run([_voucher("Sales", [_row()], number="TS-500", date="20260801")])
		self.assertEqual((moved["created"], moved["alreadyInErp"]), ([], 1))

	def test_a_voucher_of_an_erp_document_that_was_cancelled_is_not_made_again_and_says_to_cancel_it_in_tally(self):
		first = self._run([_voucher("Sales", [_row()], number="X-6")])
		dt, name = self._erp_typed(first, tally_synced_voucher_no="TS-600", tally_sync_status="Synced", posting_date="2026-08-25")
		frappe.db.set_value(dt, name, "docstatus", 2, update_modified=False)  # cancelled in the ERP after it was sent
		again = self._run([_voucher("Sales", [_row()], number="TS-600", date=DAY)])
		self.assertEqual((again["created"], again["alreadyInErp"]), ([], 1))
		self.assertIn("cancel this voucher in Tally by hand", again["matchedExisting"][0]["why"])
		self.assertIn("cancel this voucher in Tally by hand", self._log(reference_name=name)["message"])

	def test_a_reference_that_is_an_erp_document_sent_to_tally_matches_but_a_credit_notes_does_not(self):
		first = self._run([_voucher("Sales", [_row()], number="X-3")])
		_dt, name = self._erp_typed(first, tally_sync_status="Synced")
		sale = self._run([_voucher("Sales", [_row()], number="TS-300", reference=name)])
		self.assertEqual((sale["created"], sale["alreadyInErp"]), ([], 1))
		# a credit note's Reference is the invoice it reverses -- never a sign that the note itself exists
		note = self._run([_voucher("Credit Note", [_row(amount=-5000)], number="CN-300", reference=name)])
		self.assertEqual(len(note["created"]), 1, note["unplaced"])

	def test_a_matched_document_remembers_the_tally_id_so_the_next_run_finds_it_by_id(self):
		first = self._run([_voucher("Sales", [_row()], number="X-4")])
		dt, name = self._erp_typed(first, tally_synced_voucher_no="TS-400", tally_sync_status="Synced", posting_date="2026-08-25")
		v = _voucher("Sales", [_row()], number="TS-400", date=DAY)
		self._run([v])
		self.assertEqual(frappe.db.get_value(dt, name, "tally_guid"), v["guid"])
		third = self._run([v])
		self.assertEqual((third["created"], third["alreadyInErp"], third["matchedExisting"]), ([], 1, []))  # by id now, not by a match

	# ---------------------------------------------------------------- a purchase
	def test_a_purchase_with_the_same_supplier_and_bill_number_is_not_made_twice(self):
		first = self._run([_voucher("Purchase", [_row(account="TV Purchase")], reference="BILL-77")])
		self._erp_typed(first)
		again = self._run([_voucher("Purchase", [_row(account="TV Purchase")], reference="BILL-77")])
		self.assertEqual((again["created"], again["alreadyInErp"], again["unplacedTotal"]), ([], 1, 0))  # a clean skip, not ERPNext's refusal
		self.assertIn("bill number BILL-77", again["matchedExisting"][0]["why"])

	def test_the_same_bill_number_from_another_supplier_is_a_different_invoice(self):
		first = self._run([_voucher("Purchase", [_row(account="TV Purchase")], reference="BILL-88")])
		self._erp_typed(first)
		other = self._run([_voucher("Purchase", [_row(account="TV Purchase")], party=OTHER_SUPPLIER, reference="BILL-88")])
		self.assertEqual(len(other["created"]), 1, other["unplaced"])

	# ---------------------------------------------------------------- receipts and payments
	def _receipt(self, amount=5000, instrument=None, party=CUSTOMER, day=DAY, vtype="Bank Receipt"):
		instrument = self.inst if instrument is None else instrument
		bank = "TD Bank" if vtype.startswith("Bank") else "TD Cash"
		return _money_voucher(vtype, [_line(party, amount), _line(bank, -amount, instrument=instrument)], party=party, date=day)

	def test_a_receipt_typed_in_both_places_is_made_once(self):
		first = self._run([self._receipt()])
		dt, name = self._erp_typed(first)
		again = self._run([self._receipt()])
		self.assertEqual((again["created"], again["alreadyInErp"]), ([], 1))
		self.assertEqual(again["matchedExisting"][0]["name"], name)
		self.assertTrue(frappe.db.get_value(dt, name, "tally_guid"))  # and it now remembers the Tally voucher

	def test_a_receipt_that_differs_in_amount_reference_date_or_dealer_is_a_different_receipt(self):
		first = self._run([self._receipt()])
		self._erp_typed(first)
		for other in (self._receipt(amount=5001), self._receipt(instrument=self.inst + "X"), self._receipt(day="20260826")):
			out = self._run([other])
			self.assertEqual(len(out["created"]), 1, out["unplaced"])

	def test_two_real_receipts_that_both_came_from_tally_are_never_mistaken_for_each_other(self):
		first = self._run([self._receipt()])
		self.assertEqual(len(first["created"]), 1)
		second = self._run([self._receipt()])  # a new Tally voucher id; the first kept its own id
		self.assertEqual(len(second["created"]), 1, second["unplaced"])

	def test_a_cash_receipt_matches_on_its_voucher_number(self):
		v = self._receipt(vtype="Cash Receipt", instrument="")
		first = self._run([v])
		self._erp_typed(first)
		again = self._run([{**v, "guid": "other-guid"}])  # the same Tally voucher number, arriving with another id
		self.assertEqual((again["created"], again["alreadyInErp"]), ([], 1))

	def test_a_contra_is_never_matched(self):
		contra = _money_voucher("Contra", [_line("TD Bank", 100, instrument="C1"), _line("TD Cash", -100)])
		first = self._run([contra])
		self._erp_typed(first)
		again = self._run([{**contra, "guid": "contra-2"}])
		self.assertEqual(len(again["created"]), 1, again["unplaced"])

	def test_the_skip_is_logged_with_where_it_already_is(self):
		first = self._run([self._receipt()])
		_dt, name = self._erp_typed(first)
		self._run([self._receipt()])
		row = frappe.db.get_value("Tally Sync Log", {"status": "Skipped", "reference_name": name}, ["direction", "message"], as_dict=True)
		self.assertEqual(row.direction, "Tally to ERP")
		self.assertIn(f"Payment Entry {name}", row.message)
		self.assertEqual(S.IMPORT, "import")
