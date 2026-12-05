import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.sales import drop_ship, invoice_api, order_api, picking_api, reservation
from dms_erp.sales.setup import setup_sales
from dms_erp.warehouse import allocation_api
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_bay,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)
from dms_erp.warehouse.utils import reserved_qty_for_items

DISPATCH = str(add_days(today(), 30))


class TestDropShip(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_purchase()
		setup_sales()
		cls.supplier = make_supplier("Drop Ship Test Supplier")
		cls.other_supplier = make_supplier("Drop Ship Test Supplier Two")
		cls.dealer = make_dealer("Drop Ship Test Dealer")
		cls.billing, cls.shipping = make_dealer_addresses(cls.dealer)

	def _item(self, code):
		item = make_item(code, "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		return item

	def _order(self, *items, qty=10):
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": qty} for item in items],
			expected_dispatch=DISPATCH,
			customer_address=self.billing,
			shipping_address_name=self.shipping,
		)
		return order["id"]

	def _lines(self, order):
		return {row.item_code: row for row in frappe.get_doc("Sales Order", order).items}

	def _send(self, order, picks):
		"""picks is {item: supplier}."""
		rows = self._lines(order)
		return drop_ship.create_drop_ship_orders(
			order, [{"line": rows[item].name, "supplier": supplier} for item, supplier in picks.items()], add_days(today(), 10)
		)["purchaseOrders"]

	def _reserved(self, item):
		return reserved_qty_for_items([item]).get(item, 0)

	def _stage(self, order):
		return frappe.db.get_value("Sales Order", order, "custom_fulfillment_stage")

	def test_a_whole_order_goes_to_the_supplier_and_is_delivered_without_our_stock(self):
		item = self._item("DS-WHOLE")
		order = self._order(item)
		self.assertEqual(self._reserved(item), 10)

		(po,) = self._send(order, {item: self.supplier})
		draft = frappe.get_doc("Purchase Order", po)
		self.assertEqual((draft.docstatus, draft.custom_drop_ship_sales_order, draft.shipping_address), (0, order, self.shipping))
		self.assertEqual(draft.items[0].sales_order_item, self._lines(order)[item].name)
		self.assertEqual(self._reserved(item), 0)
		self.assertEqual(order_api.get_order(order)["supplyMode"], "supplier")

		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order, "Picking")
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order, "Cancelled")
		with self.assertRaises(frappe.ValidationError):
			drop_ship.mark_delivered_to_dealer(po)  # still a draft

		po_api.submit_draft_purchase_order(po)
		with self.assertRaises(frappe.ValidationError):
			order_api.create_sales_invoice(order)
		pending = [row for row in po_api.list_pending_po_lines() if row["po"] == po]
		self.assertEqual([(row["receivedQty"], row["pendingQty"]) for row in pending], [(0, 10)])

		result = drop_ship.mark_delivered_to_dealer(po)
		self.assertTrue(result["deliveredToDealerOn"])
		self.assertEqual(result["lines"][0]["receivedQty"], 10)
		self.assertEqual(self._stage(order), "Delivered")
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"item_code": item}))
		invoiced = order_api.create_sales_invoice(order)
		self.assertTrue(invoiced)
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc("Purchase Order", po).cancel()

	def test_some_items_go_to_the_supplier_and_the_rest_through_the_warehouse(self):
		ours, theirs = self._item("DS-MIX-OURS"), self._item("DS-MIX-THEIRS")
		bay = make_bay("DS-MIX-BAY", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=ours, batch_no="DS-MIX-B1", total_qty=10, lines=[{"bay": bay["code"], "qty": 10}], supplier=self.supplier
		)
		order = self._order(ours, theirs)
		(po,) = self._send(order, {theirs: self.supplier})
		po_api.submit_draft_purchase_order(po)
		self.assertEqual((self._reserved(ours), self._reserved(theirs)), (10, 0))

		order_api.advance_order_stage(order, "Picking")
		tasks = picking_api.list_pick_tasks(order)["items"]
		self.assertEqual(len(tasks), 1)
		picking_api.auto_allocate(tasks[0]["id"])
		picking_api.patch_task(tasks[0]["id"], {"picker": "Administrator", "status": "Picked"})
		order_api.advance_order_stage(order, "Ready to Dispatch")
		order_api.advance_order_stage(order, "Dispatched")

		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order, "Delivered")
		first_invoice = order_api.create_sales_invoice(order)["id"]
		billed = frappe.get_all("Sales Invoice Item", filters={"sales_order": order}, pluck="item_code")
		self.assertEqual(billed, [ours])
		invoice_api.submit_sales_invoice(first_invoice)

		drop_ship.mark_delivered_to_dealer(po)
		self.assertEqual(self._stage(order), "Dispatched")
		order_api.create_sales_invoice(order)
		billed = frappe.get_all("Sales Invoice Item", filters={"sales_order": order}, pluck="item_code")
		self.assertEqual(sorted(billed), sorted([ours, theirs]))
		order_api.advance_order_stage(order, "Delivered")

	def test_each_supplier_gets_its_own_purchase_order(self):
		first, second = self._item("DS-TWO-A"), self._item("DS-TWO-B")
		order = self._order(first, second)
		created = self._send(order, {first: self.supplier, second: self.other_supplier})
		self.assertEqual(
			sorted(frappe.db.get_value("Purchase Order", po, "supplier") for po in created),
			sorted([self.supplier, self.other_supplier]),
		)
		with self.assertRaises(frappe.ValidationError):
			self._send(order, {first: self.supplier})

	def test_removing_the_purchase_order_gives_the_line_back_to_the_warehouse(self):
		item = self._item("DS-BACK")
		order = self._order(item)
		order_api.advance_order_stage(order, "Picking")

		(po,) = self._send(order, {item: self.supplier})
		self.assertEqual(picking_api.list_pick_tasks(order)["items"], [])
		po_api.delete_draft_purchase_order(po)
		self.assertEqual(self._lines(order)[item].delivered_by_supplier, 0)
		self.assertEqual(self._reserved(item), 10)
		self.assertEqual(len(picking_api.list_pick_tasks(order)["items"]), 1)

		(po,) = self._send(order, {item: self.supplier})
		po_api.submit_draft_purchase_order(po)
		frappe.get_doc("Purchase Order", po).cancel()
		self.assertEqual(self._lines(order)[item].delivered_by_supplier, 0)
		self.assertEqual(self._reserved(item), 10)

	def test_a_picked_line_cannot_go_to_the_supplier(self):
		item = self._item("DS-PICKED")
		bay = make_bay("DS-PICKED-BAY", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=item, batch_no="DS-PICKED-B1", total_qty=10, lines=[{"bay": bay["code"], "qty": 10}], supplier=self.supplier
		)
		order = self._order(item)
		order_api.advance_order_stage(order, "Picking")
		task = picking_api.list_pick_tasks(order)["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		self.assertTrue(drop_ship.get_drop_ship_options(order)["lines"][0]["blockedReason"])
		with self.assertRaises(frappe.ValidationError):
			self._send(order, {item: self.supplier})

	def test_a_supplier_delivery_draft_keeps_the_dealers_quantities(self):
		item = self._item("DS-DRAFT")
		order = self._order(item)
		(po,) = self._send(order, {item: self.supplier})
		later = add_days(today(), 20)
		with self.assertRaises(frappe.ValidationError):
			po_api.update_draft_purchase_order(po, [{"item": item, "ordered_qty": 4}], later, self.supplier)
		po_api.update_draft_purchase_order(po, [{"item": item, "ordered_qty": 10}], later, self.supplier, remarks="Call first")
		doc = frappe.get_doc("Purchase Order", po)
		self.assertEqual((str(doc.schedule_date), doc.items[0].delivered_by_supplier), (str(later), 1))

	def test_an_order_with_a_supplier_delivery_is_not_auto_cancelled(self):
		item = self._item("DS-RESERVE")
		order = self._order(item)
		self._send(order, {item: self.supplier})
		reservation.review_reservations(as_of=add_days(today(), 60))
		self.assertEqual(self._stage(order), "Confirmed")
