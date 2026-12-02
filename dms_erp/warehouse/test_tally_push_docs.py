import re
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.sales import tally_sync as T
from dms_erp.warehouse import tally_push_docs as D
from dms_erp.warehouse import tally_settings as S

CACHED = {
	("Company", "Pacific Inc", "abbr"): "PI",
	("Company", "Pacific Inc", "round_off_account"): "Round Off - PI",
	("Company", "Pacific Inc", "stock_received_but_not_billed"): "Stock Received But Not Billed - PI",
	("Customer", "CUST-1", "customer_name"): "Khus Online Solutions Private Limited",
	("Supplier", "SUP-1", "supplier_name"): "MetroCity Tiles Pvt Ltd",
	("Item", "ITEM-A", "has_batch_no"): 1,
	("Item", "ITEM-A", "is_stock_item"): 1,
	("Item", "ITEM-S", "has_batch_no"): 0,
	("Item", "ITEM-S", "is_stock_item"): 0,
	("Warehouse", "Bay D6 - PI", "warehouse_name"): "No.256/7 - Bay D6",
	("Warehouse", "Direct Sale - PI", "warehouse_name"): "Direct Sale",
	("Account", "HDFC - PI", "account_type"): "Bank",
	("Account", "Cash - PI", "account_type"): "Cash",
}


class _Doc:
	def __init__(self, **kw):
		self.__dict__.update({"doctype": "Payment Entry", "name": "DOC-1", "docstatus": 1, "company": "Pacific Inc", "posting_date": "2026-11-02", "sync_to_tally": 0, "tally_voucher_no": None, "tally_guid": None, "tally_sync_status": None, "is_return": 0, **kw})

	def get(self, key, default=None):
		return self.__dict__.get(key, default)

	def set(self, key, value):
		self.__dict__[key] = value

	def get_doc_before_save(self):
		return None


def _row(**kw):
	return frappe._dict({"idx": 1, "item_code": "ITEM-A", "warehouse": "Bay D6 - PI", "stock_uom": "Box", "stock_qty": 2.0, "qty": 2.0, "base_net_amount": 1000.0, "amount": 1000.0, "expense_account": "18% Purchase - PI", "income_account": "18% Sales - PI", **kw})


def _taxes(amount=90.0, heads=("09% Input CGST - PI", "09% Input SGST - PI")):
	return [frappe._dict(account_head=h, base_tax_amount_after_discount_amount=amount, add_deduct_tax="Add") for h in heads]


def _stock_doc(**kw):
	values = {
		"doctype": "Purchase Invoice", "name": "PINV-T-1", "supplier": "SUP-1", "customer": "CUST-1", "update_stock": 1, "bill_no": "SUP-INV-9", "bill_date": "2026-11-01",
		"items": [_row()], "taxes": _taxes(), "base_net_total": 1000.0, "base_rounding_adjustment": 0.0, "base_rounded_total": 1180.0, "base_grand_total": 1180.0,
	}
	values.update(kw)
	return _Doc(**values)


def _build(builder, doc, **patches):
	with (
		patch.object(frappe, "get_cached_value", side_effect=lambda dt, dn, f: CACHED.get((dt, dn, f))),
		patch.object(T, "piece_unit", return_value=None),
		patch.object(T, "tally_batch_name", side_effect=lambda b, i: b),
		patch.object(D, "_allocations", return_value=patches.get("allocs", [("Bay D6 - PI", "B-1", 2.0)])),
		patch.object(D, "bill_name", side_effect=patches.get("bill", lambda dt, n: "INV-BILL-1")),
	):
		return builder(doc)


def _balance(xml: str) -> float:
	"""What Tally checks: the party, charge and ledger lines of the voucher add up to zero (bill and bank lines are
	breakdowns of a ledger's own amount, and stock lines mirror their ledger allocation)."""
	body = re.sub(r"<(BILLALLOCATIONS|BANKALLOCATIONS|BATCHALLOCATIONS)\.LIST>.*?</\1\.LIST>", "", xml, flags=re.DOTALL)
	body = re.sub(r"<ALLINVENTORYENTRIES\.LIST>.*?(<ACCOUNTINGALLOCATIONS\.LIST>.*?</ACCOUNTINGALLOCATIONS\.LIST>).*?</ALLINVENTORYENTRIES\.LIST>", r"\1", body, flags=re.DOTALL)
	return round(sum(float(a) for a in re.findall(r"<AMOUNT>(-?[\d.]+)</AMOUNT>", body)), 2)


def _pe(**kw):
	values = {
		"doctype": "Payment Entry", "name": "ACC-PAY-T-1", "payment_type": "Receive", "party_type": "Customer", "party": "CUST-1", "paid_from": "Debtors - PI", "paid_to": "HDFC - PI",
		"paid_amount": 600.0, "received_amount": 600.0, "base_paid_amount": 600.0, "base_received_amount": 600.0, "reference_no": "UTR1", "reference_date": "2026-11-02",
		"references": [frappe._dict(reference_doctype="Sales Invoice", reference_name="SINV-T-1", allocated_amount=600.0)], "deductions": [], "taxes": [],
	}
	values.update(kw)
	return _Doc(**values)


class TestPaymentEntry(FrappeTestCase):
	def test_a_receipt_against_an_invoice_credits_the_party_with_that_bill_and_debits_the_bank(self):
		xml = _build(D.build_payment_entry_xml, _pe())
		self.assertIn('VCHTYPE="Bank Receipt"', xml)
		self.assertIn("<REFERENCE>ACC-PAY-T-1</REFERENCE>", xml)
		self.assertIn("<LEDGERNAME>Khus Online Solutions Private Limited</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>600.00</AMOUNT>", xml)
		self.assertIn("<BILLALLOCATIONS.LIST><NAME>INV-BILL-1</NAME><BILLTYPE>Agst Ref</BILLTYPE><AMOUNT>600.00</AMOUNT></BILLALLOCATIONS.LIST>", xml)
		self.assertIn("<LEDGERNAME>HDFC</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-600.00</AMOUNT>", xml)
		self.assertIn("<INSTRUMENTNUMBER>UTR1</INSTRUMENTNUMBER>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_what_is_not_allocated_to_an_invoice_goes_on_account_as_a_new_bill_named_after_the_entry(self):
		xml = _build(D.build_payment_entry_xml, _pe(references=[], paid_amount=500.0, base_paid_amount=500.0, received_amount=500.0, base_received_amount=500.0))
		self.assertIn("<BILLALLOCATIONS.LIST><NAME>ACC-PAY-T-1</NAME><BILLTYPE>New Ref</BILLTYPE><AMOUNT>500.00</AMOUNT></BILLALLOCATIONS.LIST>", xml)
		partly = _build(D.build_payment_entry_xml, _pe(paid_amount=900.0, base_paid_amount=900.0, received_amount=900.0, base_received_amount=900.0))
		self.assertEqual(partly.count("<BILLTYPE>Agst Ref</BILLTYPE>"), 1)
		self.assertIn("<BILLTYPE>New Ref</BILLTYPE><AMOUNT>300.00</AMOUNT>", partly)  # the 300 beyond the invoice
		self.assertEqual(_balance(partly), 0.0)

	def test_a_payment_to_a_supplier_debits_the_party_and_credits_the_bank(self):
		xml = _build(D.build_payment_entry_xml, _pe(payment_type="Pay", party_type="Supplier", party="SUP-1", paid_from="HDFC - PI", paid_to="Creditors - PI", references=[]))
		self.assertIn('VCHTYPE="Bank Payment"', xml)
		self.assertIn("<LEDGERNAME>MetroCity Tiles Pvt Ltd</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-600.00</AMOUNT>", xml)
		self.assertIn("<LEDGERNAME>HDFC</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>600.00</AMOUNT>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_a_cash_account_makes_a_cash_receipt_with_no_bank_details(self):
		xml = _build(D.build_payment_entry_xml, _pe(paid_to="Cash - PI", references=[], reference_no=""))
		self.assertIn('VCHTYPE="Cash Receipt"', xml)
		self.assertNotIn("BANKALLOCATIONS", xml)

	def test_a_transfer_between_your_own_accounts_is_a_contra(self):
		xml = _build(D.build_payment_entry_xml, _pe(payment_type="Internal Transfer", party_type=None, party=None, paid_from="HDFC - PI", paid_to="Cash - PI", references=[]))
		self.assertIn('VCHTYPE="Contra"', xml)
		self.assertIn("<LEDGERNAME>Cash</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-600.00</AMOUNT>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_what_cannot_be_mapped_is_refused_not_sent_half_right(self):
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_payment_entry_xml, _pe(deductions=[frappe._dict(amount=10)]))
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_payment_entry_xml, _pe(party_type="Employee", party="EMP-1"))
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_payment_entry_xml, _pe(base_received_amount=1.0))

	def test_a_payment_against_an_invoice_still_on_its_way_waits_for_it(self):
		def waiting(dt, name):
			raise T.TallyWaiting("Waiting")

		with self.assertRaises(T.TallyWaiting):
			_build(D.build_payment_entry_xml, _pe(), bill=waiting)

	def test_a_payment_against_an_invoice_tally_never_had_is_money_on_account(self):
		xml = _build(D.build_payment_entry_xml, _pe(), bill=lambda dt, n: None)
		self.assertNotIn("Agst Ref", xml)
		self.assertIn("<BILLALLOCATIONS.LIST><NAME>ACC-PAY-T-1</NAME><BILLTYPE>New Ref</BILLTYPE><AMOUNT>600.00</AMOUNT>", xml)


class TestBillName(FrappeTestCase):
	def _name(self, doctype, values):
		meta = frappe._dict(has_field=lambda f: True)
		with patch.object(frappe, "get_meta", return_value=meta), patch.object(frappe.db, "get_value", return_value=frappe._dict(values)):
			return D.bill_name(doctype, "DOC-X")

	def test_a_tally_made_invoice_keeps_its_own_bill_name(self):
		self.assertEqual(self._name("Sales Invoice", {"tally_bill_no": "PI/1/26-27", "tally_voucher_no": "PI/1/26-27"}), "PI/1/26-27")
		self.assertEqual(self._name("Sales Invoice", {"tally_voucher_no": "PI/2/26-27"}), "PI/2/26-27")

	def test_an_invoice_this_erp_sent_is_named_after_the_erp_document_or_the_suppliers_invoice(self):
		self.assertEqual(self._name("Sales Invoice", {"tally_sync_status": "Synced"}), "DOC-X")
		self.assertEqual(self._name("Purchase Invoice", {"tally_sync_status": "Synced", "bill_no": "SUP-9"}), "SUP-9")

	def test_an_invoice_on_its_way_makes_the_document_wait_and_one_never_sent_has_no_bill(self):
		with self.assertRaises(T.TallyWaiting):
			self._name("Sales Invoice", {"tally_sync_status": "Pending"})
		with self.assertRaises(T.TallyWaiting):
			self._name("Sales Invoice", {"tally_sync_status": "Failed"})
		self.assertIsNone(self._name("Sales Invoice", {}))


class TestJournalAndTransfer(FrappeTestCase):
	def _je(self, **kw):
		accounts = [
			frappe._dict(account="Expense - PI", debit=250.0, credit=0.0, party_type=None, party=None),
			frappe._dict(account="HDFC - PI", debit=0.0, credit=250.0, party_type=None, party=None),
		]
		return _Doc(doctype="Journal Entry", name="ACC-JV-T-1", accounts=kw.pop("accounts", accounts), user_remark="Rent", **kw)

	def test_a_journal_debits_negative_credits_positive_and_balances(self):
		xml = _build(D.build_journal_entry_xml, self._je())
		self.assertIn('VCHTYPE="Journal"', xml)
		self.assertIn("<LEDGERNAME>Expense</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-250.00</AMOUNT>", xml)
		self.assertIn("<LEDGERNAME>HDFC</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>250.00</AMOUNT>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_an_unbalanced_or_empty_journal_is_refused(self):
		bad = [frappe._dict(account="Expense - PI", debit=250.0, credit=0.0), frappe._dict(account="HDFC - PI", debit=0.0, credit=200.0)]
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_journal_entry_xml, self._je(accounts=bad))
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_journal_entry_xml, self._je(accounts=[]))

	def test_a_party_line_carries_a_bill(self):
		accounts = [
			frappe._dict(account="Debtors - PI", debit=100.0, credit=0.0, party_type="Customer", party="CUST-1", reference_type="Sales Invoice", reference_name="SINV-T-1"),
			frappe._dict(account="Income - PI", debit=0.0, credit=100.0, party_type=None, party=None),
		]
		xml = _build(D.build_journal_entry_xml, self._je(accounts=accounts))
		self.assertIn("<LEDGERNAME>Khus Online Solutions Private Limited</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-100.00</AMOUNT><BILLALLOCATIONS.LIST><NAME>INV-BILL-1</NAME><BILLTYPE>Agst Ref</BILLTYPE>", xml)

	def _transfer(self, **kw):
		row = frappe._dict(idx=1, item_code="ITEM-A", qty=2.0, transfer_qty=2.0, stock_uom="Box", s_warehouse="Bay D6 - PI", t_warehouse="Direct Sale - PI", batch_no="B-1", basic_rate=100.0, serial_and_batch_bundle=None)
		return _Doc(doctype="Stock Entry", name="MAT-T-1", purpose="Material Transfer", items=[row], **kw)

	def test_a_transfer_is_a_stock_journal_out_of_one_godown_and_into_another(self):
		xml = _build(D.build_stock_entry_xml, self._transfer())
		self.assertIn('VCHTYPE="Stock Journal"', xml)
		out = re.search(r"<INVENTORYENTRIESOUT\.LIST>.*?</INVENTORYENTRIESOUT\.LIST>", xml, re.DOTALL).group(0)
		inn = re.search(r"<INVENTORYENTRIESIN\.LIST>.*?</INVENTORYENTRIESIN\.LIST>", xml, re.DOTALL).group(0)
		self.assertIn("<GODOWNNAME>No.256/7 - Bay D6</GODOWNNAME><BATCHNAME>B-1</BATCHNAME>", out)
		self.assertIn("<GODOWNNAME>Direct Sale</GODOWNNAME><BATCHNAME>B-1</BATCHNAME>", inn)

	def test_a_stock_entry_that_is_not_a_transfer_is_refused(self):
		doc = self._transfer()
		doc.purpose = "Material Issue"
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_stock_entry_xml, doc)


class TestPurchaseAndNotes(FrappeTestCase):
	def test_a_purchase_brings_stock_in_so_lines_and_taxes_are_debits_and_the_supplier_is_the_credit(self):
		xml = _build(D.build_purchase_invoice_xml, _stock_doc())
		self.assertIn('VCHTYPE="Purchase (New)"', xml)
		self.assertIn("<LEDGERNAME>MetroCity Tiles Pvt Ltd</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>1180.00</AMOUNT>", xml)
		self.assertIn("<BILLALLOCATIONS.LIST><NAME>SUP-INV-9</NAME><BILLTYPE>New Ref</BILLTYPE><AMOUNT>1180.00</AMOUNT>", xml)  # the supplier's own invoice number
		self.assertIn("<STOCKITEMNAME>ITEM-A</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>", xml)
		self.assertIn("<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>18% Purchase</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-1000.00</AMOUNT>", xml)
		self.assertIn("<LEDGERNAME>09% Input CGST</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-90.00</AMOUNT>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_a_purchase_return_is_a_debit_note_that_settles_the_original_bill(self):
		doc = _stock_doc(is_return=1, return_against="PINV-T-0", items=[_row(stock_qty=-1.0, qty=-1.0, base_net_amount=-500.0)], taxes=_taxes(-45.0), base_net_total=-500.0, base_rounded_total=-590.0, base_grand_total=-590.0)
		xml = _build(D.build_purchase_invoice_xml, doc, allocs=[("Bay D6 - PI", "B-1", -1.0)])
		self.assertIn('VCHTYPE="Debit Note"', xml)
		self.assertIn("<LEDGERNAME>MetroCity Tiles Pvt Ltd</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>-590.00</AMOUNT>", xml)
		self.assertIn("<BILLTYPE>Agst Ref</BILLTYPE><AMOUNT>-590.00</AMOUNT>", xml)
		self.assertIn("<STOCKITEMNAME>ITEM-A</STOCKITEMNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_a_purchase_with_no_stock_is_an_accounting_voucher_booked_to_its_expense_ledgers(self):
		doc = _stock_doc(update_stock=0, items=[_row(item_code="ITEM-S", stock_qty=1.0, qty=1.0)])
		xml = _build(D.build_purchase_invoice_xml, doc)
		self.assertNotIn("ALLINVENTORYENTRIES", xml)
		self.assertIn("<LEDGERNAME>18% Purchase</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>-1000.00</AMOUNT>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_a_line_booked_to_the_holding_account_is_refused(self):
		doc = _stock_doc(items=[_row(expense_account="Stock Received But Not Billed - PI")])
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_purchase_invoice_xml, doc)

	def test_a_stock_line_with_no_batch_is_refused_not_guessed(self):
		with self.assertRaises(T.TallyMappingError):
			_build(D.build_purchase_invoice_xml, _stock_doc(), allocs=[])

	def test_a_receipt_note_carries_the_receipts_name_on_each_batch_and_no_bill(self):
		doc = _stock_doc(doctype="Purchase Receipt", name="PR-T-1", taxes=[], base_rounded_total=1000.0, base_grand_total=1000.0)
		xml = _build(D.build_purchase_receipt_xml, doc)
		self.assertIn('VCHTYPE="Receipt Note"', xml)
		self.assertIn("<TRACKINGNUMBER>PR-T-1</TRACKINGNUMBER>", xml)
		self.assertNotIn("BILLALLOCATIONS", xml)
		self.assertNotIn("<ISINVOICE>Yes</ISINVOICE>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_a_sales_return_is_a_credit_note_that_settles_the_dealers_bill(self):
		doc = _stock_doc(doctype="Sales Invoice", name="SINV-T-RET", is_return=1, return_against="SINV-T-1", items=[_row(stock_qty=-1.0, qty=-1.0, base_net_amount=-500.0)], taxes=_taxes(-45.0), base_net_total=-500.0, base_rounded_total=-590.0, base_grand_total=-590.0)
		xml = _build(D.build_credit_note_xml, doc, allocs=[("Bay D6 - PI", "B-1", -1.0)])
		self.assertIn('VCHTYPE="Credit Note"', xml)
		self.assertIn("<LEDGERNAME>Khus Online Solutions Private Limited</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER><AMOUNT>590.00</AMOUNT>", xml)
		self.assertIn("<BILLALLOCATIONS.LIST><NAME>INV-BILL-1</NAME><BILLTYPE>Agst Ref</BILLTYPE><AMOUNT>590.00</AMOUNT>", xml)
		self.assertIn("<STOCKITEMNAME>ITEM-A</STOCKITEMNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE>", xml)
		self.assertEqual(_balance(xml), 0.0)

	def test_a_voucher_type_can_be_set_for_a_company_that_names_it_differently(self):
		with patch.dict(frappe.local.conf, {"dms_erp_tally_purchase_voucher_type": "Purchase Local"}):
			self.assertIn('VCHTYPE="Purchase Local"', _build(D.build_purchase_invoice_xml, _stock_doc()))


class TestQueueing(FrappeTestCase):
	def _on(self, label):
		doc = frappe.get_doc(S.SETTINGS)
		doc.update({"erp_to_tally_enabled": 1})
		for row in doc.push_types:
			row.enabled = 1 if row.document_type == label else 0
		doc.save(ignore_permissions=True)

	def _hook(self, doc):
		with patch.object(D, "_set") as setter, patch.object(S, "auto_push_applies", return_value=True):
			D.on_submit(doc)
		return setter.call_args.kwargs if setter.called else None

	def test_with_the_type_off_nothing_is_touched(self):
		doc = frappe.get_doc(S.SETTINGS)
		doc.update({"erp_to_tally_enabled": 0})
		doc.save(ignore_permissions=True)
		self.assertIsNone(self._hook(_pe()))

	def test_a_submitted_payment_is_queued_when_its_type_is_on_and_only_that_type(self):
		self._on("Payment Entry")
		self.assertEqual(self._hook(_pe())["tally_sync_status"], "Pending")
		self.assertIsNone(self._hook(_stock_doc()))  # a purchase invoice, whose own type is off

	def test_a_document_that_came_from_tally_is_never_sent_back(self):
		self._on("Journal Entry")
		je = _Doc(doctype="Journal Entry", name="JV-T", tally_guid="abc")
		self.assertEqual(self._hook(je)["tally_sync_status"], "Skipped")

	def test_a_stock_entry_that_is_not_a_transfer_is_skipped_with_the_reason(self):
		self._on("Stock Entry")
		self.assertEqual(self._hook(_Doc(doctype="Stock Entry", name="MAT-T", purpose="Material Issue"))["tally_sync_status"], "Skipped")
		self.assertEqual(self._hook(_Doc(doctype="Stock Entry", name="MAT-T2", purpose="Material Transfer"))["tally_sync_status"], "Pending")

	def test_a_problem_in_the_sync_never_stops_a_document_being_submitted(self):
		self._on("Payment Entry")
		with patch.object(D, "_queue", side_effect=RuntimeError("boom")), patch.object(frappe, "log_error") as logged:
			D.on_submit(_pe())  # does not raise
		logged.assert_called_once()

	def test_a_report_from_the_agent_marks_the_document_and_logs_it(self):
		self._on("Payment Entry")
		real = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			return "Pending" if doctype == "Payment Entry" and args and args[-1] == "tally_sync_status" else real(doctype, *args, **kwargs)

		with (
			patch.object(frappe.db, "get_value", side_effect=get_value),
			patch.object(D, "_set") as setter,
			patch.object(D.ts, "write_log") as log,
			patch.object(D.frappe, "get_doc", return_value=_pe()),
		):
			D.report("Payment Entry", "ACC-PAY-T-1", 1, "BR/0001/26-27")
		self.assertEqual(setter.call_args.kwargs["tally_sync_status"], "Synced")
		self.assertEqual((log.call_args.args[1], log.call_args.args[3], log.call_args.args[5]), ("Success", "ACC-PAY-T-1", "BR/0001/26-27"))

	def test_only_the_adapter_types_can_be_reported(self):
		with self.assertRaises(frappe.ValidationError):
			D.report("Quotation", "Q-1", 1)
