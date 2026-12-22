import uuid
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.sales.order_api import guard_native_submit
from dms_erp.warehouse import tally_settings as S
from dms_erp.warehouse import tally_vouchers as V
from dms_erp.warehouse.test_fixtures import ensure_company, keep_drafts, make_dealer, make_supplier
from dms_erp.warehouse.test_tally_vouchers import CUSTOMER, ITEM, _account, _item, _row, _voucher

SUPPLIER = "TV Test Supplier"
ORDER = "Purchase Order (Agst Dealer PO)"
PROFORMA = "Proforma Invoice"


def _order(vtype=ORDER, rows=None, **extra):
	rows = rows if rows is not None else [{**_row(godown="", batch="", quantity="10 Box 0 peices", amount=-5000), "due": "28-Aug-26"}]
	return _voucher(vtype, rows, party=SUPPLIER, **extra)


class TestTallyPurchaseOrders(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		_item(ITEM, 1)
		make_supplier(SUPPLIER)

	def setUp(self):
		super().setUp()
		keep_drafts(self)
		frappe.db.delete("Tally Sync Log")

	def _run(self, vouchers):
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True), patch.object(V, "piece_unit", return_value=("peices", 9)):
			return V.receive_tally_vouchers(vouchers, company=self.company)

	def test_a_tally_purchase_order_is_a_purchase_order_with_its_type_number_and_due_date(self):
		out = self._run([_order()])
		self.assertEqual(out["unplacedTotal"], 0, out["unplaced"])
		po = frappe.get_doc("Purchase Order", out["created"][0]["name"])
		self.assertEqual((po.supplier, po.docstatus, str(po.transaction_date), str(po.schedule_date)), (SUPPLIER, 0, "2026-08-25", "2026-08-28"))
		self.assertEqual((po.tally_voucher_type, po.tally_voucher_no), (ORDER, out["created"][0]["voucher"]))
		self.assertTrue(po.tally_guid.startswith("test-"))
		line = po.items[0]
		self.assertEqual((line.item_code, line.qty, line.rate, line.amount, str(line.schedule_date)), (ITEM, 10, 500, 5000, "2026-08-28"))

	def test_all_four_of_pacifics_order_types_become_purchase_orders_and_keep_their_own_name(self):
		out = self._run([_order(t) for t in S.PURCHASE_ORDER_TYPES])
		self.assertEqual(out["unplacedTotal"], 0, out["unplaced"])
		kept = {frappe.db.get_value("Purchase Order", c["name"], "tally_voucher_type") for c in out["created"]}
		self.assertEqual(kept, set(S.PURCHASE_ORDER_TYPES))

	def test_a_due_date_before_the_order_date_is_not_used_and_a_missing_one_falls_back_to_it(self):
		early = {**_row(godown="", batch="", quantity="2 Box 0 peices", amount=-1000), "due": "1-Aug-26"}
		blank = {**_row(godown="", batch="", quantity="2 Box 0 peices", amount=-1000), "due": ""}
		out = self._run([_order(rows=[early]), _order(rows=[blank])])
		days = {str(frappe.db.get_value("Purchase Order", c["name"], "schedule_date")) for c in out["created"]}
		self.assertEqual(days, {"2026-08-25"})

	def test_a_line_tally_gave_no_rate_keeps_rate_zero_not_a_guess(self):
		line = {**_row(godown="", batch="", quantity="20 Box 0 peices", amount=0), "due": "28-Aug-26", "rate": ""}
		out = self._run([_order(rows=[line])])
		po = frappe.get_doc("Purchase Order", out["created"][0]["name"])
		self.assertEqual((po.items[0].qty, po.items[0].rate, po.grand_total), (20, 0, 0))

	def test_an_order_for_a_supplier_the_erp_lacks_is_not_placed_and_says_which(self):
		voucher = _voucher(ORDER, [_row(godown="", batch="")], party="TV Nobody Supplies")
		out = self._run([voucher])
		self.assertEqual((out["created"], out["unplacedTotal"]), ([], 1))
		self.assertIn("Supplier not in the ERP: TV Nobody Supplies", out["unplaced"][0]["reason"])

	def test_an_order_with_no_stock_lines_is_not_placed(self):
		out = self._run([_order(rows=[])])
		self.assertEqual(out["unplacedTotal"], 1)
		self.assertIn("no stock lines", out["unplaced"][0]["reason"])

	def test_an_item_the_erp_lacks_is_made_for_the_order_and_reported(self):
		new_item = f"TV Ordered Item {uuid.uuid4().hex[:5]} 09 Pcs"
		line = {**_row(item=new_item, godown="", batch="", quantity="5 Box 0 peices", amount=-2500), "due": "28-Aug-26"}
		out = self._run([_order(rows=[line])])
		self.assertEqual([i["item"] for i in out["newItems"]], [new_item])
		self.assertTrue(frappe.db.exists("Item", new_item))

	def test_the_same_order_pulled_twice_is_made_once(self):
		voucher = _order()
		first, again = self._run([voucher]), self._run([voucher])
		self.assertEqual((len(first["created"]), again["created"], again["alreadyInErp"]), (1, [], 1))

	def test_the_order_types_are_listed_but_off_until_ticked(self):
		frappe.db.delete("Tally Sync Import Type", {"parent": S.SETTINGS})  # a site whose settings list has no order rows yet
		doc = frappe.get_doc(S.SETTINGS)
		doc.ensure_rows()
		by_type = {r.voucher_type: r for r in doc.import_types}
		for t in S.PURCHASE_ORDER_TYPES:
			self.assertEqual((by_type[t].enabled, by_type[t].auto_submit), (0, 1))
			self.assertNotIn(t, S.DEFAULT_IMPORT_TYPES)


class TestTallyProforma(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		_item(ITEM, 1)
		make_dealer(CUSTOMER)
		_account(cls.company, "TV Sales", "Income")

	def setUp(self):
		super().setUp()
		keep_drafts(self)
		frappe.db.delete("Tally Sync Log")

	def _run(self, vouchers):
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True), patch.object(V, "piece_unit", return_value=("peices", 9)):
			return V.receive_tally_vouchers(vouchers, company=self.company)

	def _proforma(self, **row):
		return _voucher(PROFORMA, [_row(godown="", batch="", account="", **row)], party=CUSTOMER)

	def test_a_proforma_is_a_draft_sales_order_and_moves_no_stock(self):
		before = frappe.db.count("Stock Ledger Entry")
		voucher = self._proforma()
		out = self._run([voucher])
		self.assertEqual(out["unplacedTotal"], 0, out["unplaced"])
		so = frappe.get_doc("Sales Order", out["created"][0]["name"])
		self.assertEqual((so.customer, so.docstatus, str(so.transaction_date), str(so.delivery_date)), (CUSTOMER, 0, "2026-08-25", "2026-08-25"))
		self.assertEqual((so.tally_voucher_type, so.tally_voucher_no, so.tally_guid), (PROFORMA, voucher["number"], voucher["guid"]))
		self.assertEqual((so.items[0].item_code, so.items[0].qty, so.items[0].amount), (ITEM, 10, 5000))
		self.assertEqual(frappe.db.count("Stock Ledger Entry"), before)

	def test_the_same_proforma_pulled_twice_is_made_once(self):
		voucher = self._proforma()
		first, again = self._run([voucher]), self._run([voucher])
		self.assertEqual((len(first["created"]), again["created"], again["alreadyInErp"]), (1, [], 1))

	def test_a_proforma_makes_no_item(self):
		out = self._run([self._proforma(item="TV Item Nobody Has")])
		self.assertEqual((out["created"], out["unplacedTotal"]), ([], 1))
		self.assertIn("Item not in the ERP", out["unplaced"][0]["reason"])
		self.assertFalse(frappe.db.exists("Item", "TV Item Nobody Has"))

	def test_a_pulled_order_is_not_held_to_the_checks_on_a_typed_one(self):
		"""A typed order with no ship-to address is refused at Submit; Tally's was booked already."""
		so = frappe.get_doc("Sales Order", self._run([self._proforma()])["created"][0]["name"])
		so.customer_address = so.shipping_address_name = None
		guard_native_submit(so)
		self.assertTrue(so.custom_stage_history)

	def test_a_cancelled_migrated_proforma_invoice_no_longer_hides_the_proforma(self):
		guid = f"test-{uuid.uuid4()}"
		held = [frappe._dict(tally_guid=guid, docstatus=2, tally_voucher_type=PROFORMA)]
		real = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			return held if doctype == "Sales Invoice" else real(doctype, *args, **kwargs)

		with patch.object(V.frappe, "get_all", get_all):
			self.assertEqual(V.known_guids([guid]), set())
			held[0].docstatus = 1
			self.assertEqual(V.known_guids([guid]), {guid})

	def test_proforma_is_off_until_ticked_and_never_submits_by_itself(self):
		frappe.db.delete("Tally Sync Import Type", {"parent": S.SETTINGS})
		doc = frappe.get_doc(S.SETTINGS)
		doc.ensure_rows()
		row = next(r for r in doc.import_types if r.voucher_type == PROFORMA)
		self.assertEqual((row.enabled, row.auto_submit), (0, 0))
		self.assertNotIn(PROFORMA, S.DEFAULT_IMPORT_TYPES)
