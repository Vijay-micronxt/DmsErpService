from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.sales import freight


class TestFreightCharge(FrappeTestCase):
	"""The row bookkeeping only: totals and GST are ERPNext's and india_compliance's to compute."""

	def _quotation(self, amount):
		doc = frappe.new_doc("Quotation")
		doc.company = "Test Co"
		doc.custom_freight = amount
		for account in ("SGST", "CGST"):
			doc.append("taxes", {"charge_type": "On Net Total", "account_head": account, "rate": 9})
		return doc

	def _sync(self, doc):
		with (
			patch.object(frappe.db, "get_single_value", return_value="Freight - T"),
			patch.object(frappe, "get_cached_value", side_effect=lambda dt, name, field: "Test Co" if dt == "Account" else None),
		):
			freight._sync_charge(doc)

	def _rows(self, doc):
		return [(row.idx, row.charge_type, row.row_id, row.account_head) for row in doc.taxes]

	def test_gst_is_pointed_at_the_freight_row_and_back(self):
		doc = self._quotation(1000)
		for _attempt in range(2):
			self._sync(doc)
		self.assertEqual(
			self._rows(doc),
			[
				(1, "Actual", None, "Freight - T"),
				(2, "On Previous Row Total", "1", "SGST"),
				(3, "On Previous Row Total", "1", "CGST"),
			],
		)
		self.assertEqual(freight.charged(doc), 1000)

		doc.custom_freight = 0
		self._sync(doc)
		self.assertEqual(self._rows(doc), [(1, "On Net Total", None, "SGST"), (2, "On Net Total", None, "CGST")])

	def test_negative_freight_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self._sync(self._quotation(-1))
