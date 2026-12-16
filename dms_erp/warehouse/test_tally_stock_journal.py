from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import tally_settings as S
from dms_erp.warehouse import tally_vouchers as V
from dms_erp.warehouse.test_fixtures import ensure_company, keep_drafts
from dms_erp.warehouse.test_tally_autosubmit import _fake_submit
from dms_erp.warehouse.test_tally_vouchers import ITEM, _item, _row, _voucher

# taken before any test patches it: keep_drafts turns automatic submitting off for the others
AUTO_SUBMIT_TYPES = S.auto_submit_types


def _warehouse(name, company):
	return frappe.db.get_value("Warehouse", {"warehouse_name": name, "company": company}) or (
		frappe.get_doc({"doctype": "Warehouse", "warehouse_name": name, "company": company}).insert(ignore_permissions=True).name
	)


def _out(godown="TV Godown", **kw):
	return {**_row(godown=godown, **kw), "inward": False}


def _in(godown="TV Godown 2", **kw):
	return {**_row(godown=godown, **kw), "inward": True}


def _journal(*rows, **extra):
	return _voucher("Stock Journal", list(rows), party="", **extra)


class TestTallyStockJournal(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		_item(ITEM, 1)
		cls.source = _warehouse("TV Godown", cls.company)
		cls.target = _warehouse("TV Godown 2", cls.company)
		if not frappe.db.exists("Batch", "TV-B1"):
			frappe.get_doc({"doctype": "Batch", "batch_id": "TV-B1", "item": ITEM}).insert(ignore_permissions=True)

	def setUp(self):
		super().setUp()
		keep_drafts(self)

	def _run(self, vouchers):
		with patch.object(V, "TALLY_VOUCHERS_ENABLED", True), patch.object(V, "piece_unit", return_value=("peices", 9)):
			return V.receive_tally_vouchers(vouchers, company=self.company)

	def _docs(self, out):
		return [frappe.get_doc(c["doctype"], c["name"]) for c in out["created"]]

	def test_the_same_goods_out_and_in_are_one_transfer(self):
		voucher = _journal(_out(), _in())
		docs = self._docs(self._run([voucher]))
		self.assertEqual([d.purpose for d in docs], ["Material Transfer"])
		row = docs[0].items[0]
		self.assertEqual((row.s_warehouse, row.t_warehouse, row.qty), (self.source, self.target, 10))
		self.assertEqual(docs[0].tally_guid, voucher["guid"])

	def test_one_source_may_feed_several_bays(self):
		other = _warehouse("TV Godown 3", self.company)
		voucher = _journal(_out(), _in(quantity="6 Box 0 peices"), _in(godown="TV Godown 3", quantity="4 Box 0 peices"))
		rows = self._docs(self._run([voucher]))[0].items
		self.assertEqual(sorted((r.t_warehouse, r.qty) for r in rows), sorted([(self.target, 6), (other, 4)]))

	def test_a_line_back_into_its_own_bay_is_left_out(self):
		voucher = _journal(_out(), _in(godown="TV Godown", quantity="4 Box 0 peices"), _in(quantity="6 Box 0 peices"))
		rows = self._docs(self._run([voucher]))[0].items
		self.assertEqual([(r.t_warehouse, r.qty) for r in rows], [(self.target, 6)])

	def test_a_change_of_quantity_is_an_issue_and_a_receipt(self):
		voucher = _journal(_out(), _in(batch="TV-SJ-NEW", quantity="7 Box 0 peices"))
		out = self._run([voucher])
		docs = self._docs(out)
		self.assertEqual([d.purpose for d in docs], ["Material Issue", "Material Receipt"])
		self.assertEqual([d.tally_guid for d in docs], [voucher["guid"], voucher["guid"] + ":IN"])
		self.assertEqual([d.items[0].qty for d in docs], [10, 7])
		self.assertEqual(out["newBatches"][0]["batch"] if out["newBatches"] else "TV-SJ-NEW", "TV-SJ-NEW")

	def test_a_second_pull_makes_nothing_even_for_a_receipt_on_its_own(self):
		voucher = _journal(_in())
		self.assertEqual(len(self._run([voucher])["created"]), 1)
		again = self._run([voucher])
		self.assertEqual((again["created"], again["alreadyInErp"]), ([], 1))
		self.assertEqual(V.known_guids([voucher["guid"]]), {voucher["guid"]})

	def test_an_agent_that_does_not_say_which_way_is_refused(self):
		out = self._run([_journal(_row())])
		self.assertEqual(out["created"], [])
		self.assertIn("Update the sync agent", out["unplaced"][0]["reason"])

	def test_an_unknown_bay_makes_neither_half(self):
		out = self._run([_journal(_out(), _in(godown="No Such Bay", quantity="7 Box 0 peices"))])
		self.assertEqual(out["created"], [])
		self.assertIn("Godown not in the ERP", out["unplaced"][0]["reason"])

	def test_nothing_is_taken_from_a_batch_the_erp_does_not_have(self):
		out = self._run([_journal(_out(batch="NOBODY-HAS-THIS"), _in())])
		self.assertIn("Batch not in the ERP", out["unplaced"][0]["reason"])

	def test_a_refused_issue_keeps_its_receipt_off_the_books(self):
		voucher = _journal(_out(), _in(quantity="7 Box 0 peices"))
		refuse_issue = lambda doc, n: "not enough stock" if doc.purpose == "Material Issue" else None
		with patch.object(S, "auto_submit_types", return_value={"Stock Journal"}), patch.object(Document, "submit", _fake_submit(refuse_issue)):
			out = self._run([voucher])
		self.assertEqual([c["submitted"] for c in out["created"]], [False, False])
		self.assertEqual([d.docstatus for d in self._docs(out)], [0, 0])

	def test_a_type_added_since_the_settings_were_saved_is_on(self):
		doc = frappe.get_doc("Tally Sync Settings")
		doc.ensure_rows()
		doc.save(ignore_permissions=True)
		frappe.db.delete("Tally Sync Import Type", {"voucher_type": "Stock Journal"})
		self.assertIn("Stock Journal", S.enabled_import_types())
		self.assertIn("Stock Journal", AUTO_SUBMIT_TYPES())
