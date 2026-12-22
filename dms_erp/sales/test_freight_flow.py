"""One quotation followed all the way to the invoice, with a line discount, freight and GST on it.

freight.py is unit-tested on its row bookkeeping only. What a dealer is actually charged is decided by ERPNext's own
totals running over those rows at every step -- quotation, order, delivery note, invoice -- and by what each screen
reads back, so this walks the real documents and checks the money at each stop instead of trusting any one of them.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, today

from dms_erp.catalog import dealer_catalog_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.sales import (
	dealer_portal_api,
	dealer_roles,
	delivery_note_api,
	freight,
	invoice_api,
	order_api,
	picking_api,
	quotation_api,
)
from dms_erp.warehouse import allocation_api
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_bay,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)

DISPATCH = str(add_days(today(), 30))

# 10 boxes at the approved 360, 5% off the line, freight 1000 before GST, 18% GST on goods plus freight.
QTY, LIST_RATE, DISCOUNT_PCT, FREIGHT, GST_PCT = 10, 360, 5, 1000, 18
RATE = 342  # 360 less 5%
GOODS = QTY * RATE  # 3420
GST = flt((GOODS + FREIGHT) * GST_PCT / 100, 2)  # 795.60
GRAND = flt(GOODS + FREIGHT + GST, 2)  # 5215.60


class TestFreightFlow(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		company = ensure_company()
		setup_catalog()
		setup_pricing()
		accounts = frappe.get_all("Account", filters={"company": company, "is_group": 0}, pluck="name", limit=2)
		if len(accounts) < 2:
			raise cls.skipTest(cls, "Test company has no Chart of Accounts to pick leaf accounts from.")
		frappe.db.set_single_value("DMS Sales Settings", "freight_account", accounts[0])
		cls.supplier = make_supplier("Freight Flow Supplier")
		cls.dealer = make_dealer("Freight Flow Dealer")
		cls.billing, cls.shipping = make_dealer_addresses(cls.dealer)
		cls.item = make_item("FREIGHT-FLOW-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=LIST_RATE, reason="Launch")
		dealer_catalog_api.set_product_visibility(cls.dealer, cls.item, True)
		# Stocked once for the whole class: a bay with stock in it cannot be made again by the next test.
		bay = make_bay("FREIGHT-FLOW-BAY", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=cls.item, batch_no="FREIGHT-FLOW-B1", total_qty=100, lines=[{"bay": bay["code"], "qty": 100}], supplier=cls.supplier
		)
		template = f"Freight Flow GST {GST_PCT}"
		if not frappe.db.exists("Sales Taxes and Charges Template", {"title": template, "company": company}):
			frappe.get_doc(
				{
					"doctype": "Sales Taxes and Charges Template",
					"title": template,
					"company": company,
					"taxes": [{"charge_type": "On Net Total", "account_head": accounts[1], "description": "GST", "rate": GST_PCT}],
				}
			).insert(ignore_permissions=True)
		cls.template = frappe.db.get_value("Sales Taxes and Charges Template", {"title": template, "company": company}, "name")

	def _dispatch(self, order_id):
		order_api.advance_order_stage(order_id, "Picking")
		task = picking_api.list_pick_tasks(order_id)["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		order_api.confirm_advance_payment(order_id)
		order_api.advance_order_stage(order_id, "Ready to Dispatch")
		return order_api.advance_order_stage(order_id, "Dispatched")

	def _quotation(self):
		return quotation_api.create_quotation(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": QTY, "discount_percentage": DISCOUNT_PCT}],
			markup_pct=0,
			customer_address=self.billing,
			shipping_address_name=self.shipping,
			freight=FREIGHT,
			taxes_and_charges=self.template,
		)

	def _assert_money(self, doc, goods=GOODS, freight_amount=FREIGHT, gst=GST):
		self.assertEqual(flt(doc.custom_freight), freight_amount, f"{doc.doctype} freight")
		self.assertEqual(flt(freight.charged(doc)), freight_amount, f"{doc.doctype} freight charge row")
		self.assertEqual(flt(doc.net_total), goods, f"{doc.doctype} goods")
		self.assertAlmostEqual(flt(doc.total_taxes_and_charges), freight_amount + gst, 2, f"{doc.doctype} charges + GST")
		self.assertAlmostEqual(flt(doc.grand_total), flt(goods + freight_amount + gst, 2), 2, f"{doc.doctype} grand total")

	def test_discount_freight_and_gst_follow_the_quotation_to_the_invoice(self):
		made = self._quotation()
		quotation = frappe.get_doc("Quotation", made["id"])
		self._assert_money(quotation)
		self.assertEqual((quotation.items[0].discount_percentage, flt(quotation.items[0].rate)), (DISCOUNT_PCT, RATE))

		converted = quotation_api.convert_to_order(made["id"], expected_dispatch=DISPATCH)
		order_id = converted["id"]
		order = frappe.get_doc("Sales Order", order_id)
		self._assert_money(order)
		self.assertEqual((order.items[0].discount_percentage, flt(order.items[0].rate)), (DISCOUNT_PCT, RATE))

		self._dispatch(order_id)
		note_name = frappe.db.get_value("Delivery Note Item", {"against_sales_order": order_id, "docstatus": 1}, "parent")
		note = frappe.get_doc("Delivery Note", note_name)
		self._assert_money(note)
		self.assertEqual((note.items[0].discount_percentage, flt(note.items[0].rate)), (DISCOUNT_PCT, RATE))

		invoice_id = order_api.create_sales_invoice(order_id, delivery_note=note_name)["id"]
		invoice = frappe.get_doc("Sales Invoice", invoice_id)
		self._assert_money(invoice)
		self.assertEqual((invoice.items[0].discount_percentage, flt(invoice.items[0].rate)), (DISCOUNT_PCT, RATE))

	def test_a_part_invoice_takes_its_share_of_the_freight(self):
		order_id = quotation_api.convert_to_order(self._quotation()["id"], expected_dispatch=DISPATCH)["id"]
		self._dispatch(order_id)
		note = frappe.db.get_value("Delivery Note Item", {"against_sales_order": order_id, "docstatus": 1}, "parent")
		line = order_api.preview_sales_invoice(order_id, delivery_note=note)["items"][0]["line"]

		first = frappe.get_doc("Sales Invoice", order_api.create_sales_invoice(order_id, qty_by_item={line: 4}, delivery_note=note)["id"])
		self._assert_money(first, goods=4 * RATE, freight_amount=400, gst=flt((4 * RATE + 400) * GST_PCT / 100, 2))
		first.submit()

		rest = frappe.get_doc("Sales Invoice", order_api.create_sales_invoice(order_id, delivery_note=note)["id"])
		self._assert_money(rest, goods=6 * RATE, freight_amount=600, gst=flt((6 * RATE + 600) * GST_PCT / 100, 2))

	@patch.object(dealer_roles, "can", return_value=True)
	def test_the_dealer_sees_freight_discount_and_gst_on_every_screen(self, _can):
		"""What the dealer portal and the shared screens read back, not the stored documents, for a
		dealer whose portal role may see prices (the role rule itself is dealer_roles' own tests)."""
		made = self._quotation()
		shown = dealer_portal_api._serialize_dealer_quotation(frappe.get_doc("Quotation", made["id"]))
		self.assertEqual(shown["freight"], FREIGHT)
		self.assertAlmostEqual(shown["totalPayable"], GRAND, 2)
		self.assertEqual(shown["lines"][0]["discountPercentage"], DISCOUNT_PCT)

		order_id = quotation_api.convert_to_order(made["id"], expected_dispatch=DISPATCH)["id"]
		order = dealer_portal_api._serialize_order(frappe.get_doc("Sales Order", order_id))
		self.assertEqual(order["freight"], FREIGHT)
		self.assertAlmostEqual(order["total"], GRAND, 2)

		self._dispatch(order_id)
		note_name = frappe.db.get_value("Delivery Note Item", {"against_sales_order": order_id, "docstatus": 1}, "parent")
		# The delivery note screen is a dispatch slip -- quantities, batch, warehouse -- with no money on it
		# at all, so freight has no place there. Its figures are on the document (checked above).
		self.assertNotIn("grandTotal", delivery_note_api.get_delivery_note(note_name))

		invoice_id = order_api.create_sales_invoice(order_id, delivery_note=note_name)["id"]
		detail = invoice_api._invoice_detail(frappe.get_doc("Sales Invoice", invoice_id))
		self.assertAlmostEqual(detail["grandTotal"], GRAND, 2)
		# The invoice lists freight as the first of its charges, with the GST that was charged on it after.
		self.assertEqual([(row["description"], row["amount"]) for row in detail["taxes"]], [("Freight", FREIGHT), ("GST", GST)])
		line = detail["items"][0]
		self.assertEqual((line["priceListRate"], line["discountPercentage"], line["rate"]), (LIST_RATE, DISCOUNT_PCT, RATE))
