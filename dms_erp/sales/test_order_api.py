from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog import series_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.loaded import Loaded
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.dealer_classification import DEALER_CLASSIFICATION_MASTER
from dms_erp.pricing.setup import setup_pricing
from dms_erp.sales import dealer_api, inquiry_api, invoice_api, order_api, picking_api
from dms_erp.warehouse import allocation_api
from dms_erp.sales import utils as sales_utils
from dms_erp.sales.dealer_address_api import create_dealer_address
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_bay,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)


# Relative to today: fixed dates rot into the past, and ERPNext then refuses the order
# ("Expected Delivery Date should be after Sales Order Date").
DISPATCH = str(add_days(today(), 30))
LINE_DELIVERY = str(add_days(today(), 44))


class TestOrderApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		cls.supplier = make_supplier("Order Test Supplier")
		cls.dealer = make_dealer("Order Test Dealer")
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)
		# BRD C.3.4: the dispatch gate only applies to dealers whose payment terms ask for an advance.
		cls.advance_terms = dealer_api.create_payment_terms_template("Order Test 30 Advance", advance_pct=30, credit_days=15)["id"]
		frappe.db.set_value("Customer", cls.dealer, "payment_terms", cls.advance_terms)
		cls.item = make_item("ORDER-TEST-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=360, reason="Launch")

	def tearDown(self):
		frappe.set_user("Administrator")
		if frappe.db.exists("Product Series", "Order Test Series"):
			frappe.delete_doc("Product Series", "Order Test Series", force=True, ignore_permissions=True)

	def _stock(self, item, qty, bay=None):
		"""Real on-hand stock so a Delivery Note can actually post against it (negative
		stock is refused site-wide, same as a real warehouse). Returns the Warehouse
		doc's own name -- what Pick Task.suggested_bay / Delivery Note.warehouse hold --
		not the human bay code create_allocation's own `lines[].bay` takes."""
		bay = bay or make_bay(f"{item}-DN-BAY", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=item, batch_no=f"{item}-DN-B1", total_qty=qty, lines=[{"bay": bay["code"], "qty": qty}], supplier=self.supplier
		)
		return bay["id"]

	def _dispatch(self, order_id):
		"""Walks an order from Picking through to Dispatched, actually marking its one
		Pick Task Picked -- the real readiness gate _assert_lines_ready_for_delivery
		checks (stock must already exist via self._stock first, or the Delivery Note
		this posts will be refused for insufficient stock, same as production)."""
		order_api.advance_order_stage(order_id, "Picking")
		task = picking_api.list_pick_tasks(order_id)["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		order_api.confirm_advance_payment(order_id)
		order_api.advance_order_stage(order_id, "Ready to Dispatch")
		return order_api.advance_order_stage(order_id, "Dispatched")

	def _make_order(self, qty=10):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=qty, source="Phone")
		return order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": qty}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)

	def test_create_order_exposes_created_at_timestamp(self):
		# Sales Order.transaction_date is a plain Date field (no time-of-day) --
		# createdAt is the actual creation Datetime, for tables that need to show
		# time alongside date.
		order = self._make_order()
		self.assertIsNotNone(order["createdAt"])

	def test_create_order_from_inquiry_uses_approved_price_directly(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=40, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 40}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)

		self.assertEqual(order["lines"][0]["rate"], 360)
		self.assertEqual(order["sourceType"], "Inquiry")
		self.assertEqual(order["sourceRef"], inquiry["id"])
		self.assertEqual(order["stage"], "Confirmed")
		self.assertEqual(order["channel"], "Retail")
		converted = inquiry_api.get_inquiry(inquiry["id"])
		self.assertEqual(converted["status"], "Converted to Order")
		self.assertEqual(converted["linkedSalesOrder"], order["id"])

	def test_cancelling_the_order_puts_its_inquiry_back_to_open(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=40, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 40}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		self.assertEqual(inquiry_api.get_inquiry(inquiry["id"])["status"], "Converted to Order")

		order_api.advance_order_stage(order["id"], "Cancelled")

		reopened = inquiry_api.get_inquiry(inquiry["id"])
		self.assertEqual(reopened["status"], "Open")
		# The cancelled order stays named on it, as the record of what happened.
		self.assertEqual(reopened["linkedSalesOrder"], order["id"])

	def test_create_order_uses_the_dealers_tiered_price_not_the_flat_dealer_list(self):
		series_api.create_series(
			series_name="Order Test Series",
			price_list_rates=[{"price_list": DEALER_CLASSIFICATION_MASTER, "rate": 700}],
		)
		item = make_item("ORDER-TIER-ITEM", "Vitrified")
		frappe.db.set_value("Item", item, "custom_series_ref", "Order Test Series")
		master_dealer = make_dealer("Order Tier Master Dealer")
		frappe.db.set_value("Customer", master_dealer, "custom_dealer_classification", DEALER_CLASSIFICATION_MASTER)
		master_billing, master_shipping = make_dealer_addresses(master_dealer)
		pricing_api.ensure_price_record(item, self.supplier, 400, 25, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=500, reason="Launch")

		inquiry = inquiry_api.create_inquiry(dealer=master_dealer, item=item, qty=10, source="Phone")
		order = order_api.create_order(
			dealer=master_dealer,
			lines=[{"item": item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=master_billing,
			shipping_address_name=master_shipping,
			inquiry=inquiry["id"],
		)

		# Flat "Dealer" list price is 500; this dealer's Master Dealer tier rate is
		# 700 -- the order must be priced from the tier, not the flat list.
		self.assertEqual(order["lines"][0]["rate"], 700)

	def test_order_line_carries_the_items_weight(self):
		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 28)
		order = self._make_order(qty=10)
		self.assertEqual(order["lines"][0]["weightPerBoxKg"], 28)
		self.assertEqual(order["lines"][0]["totalWeightKg"], 280)

	def test_order_line_carries_the_items_pieces_and_sqft(self):
		frappe.db.set_value("Item", self.item, "custom_pieces_per_box", 4)
		frappe.db.set_value("Item", self.item, "custom_sqft_per_box", 15.5)
		order = self._make_order(qty=10)
		self.assertEqual(order["lines"][0]["piecesPerBox"], 4)
		self.assertEqual(order["lines"][0]["totalPieces"], 40)
		self.assertEqual(order["lines"][0]["sqftPerBox"], 15.5)
		self.assertEqual(order["lines"][0]["totalSqft"], 155)
		self.assertAlmostEqual(order["lines"][0]["sqmPerBox"], 1.44, places=2)
		self.assertAlmostEqual(order["lines"][0]["totalSqm"], 14.4, places=2)

	def test_create_order_accepts_bulk_channel(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=500, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 500}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
			channel="Bulk",
		)
		self.assertEqual(order["channel"], "Bulk")

	def test_create_order_rejects_invalid_channel(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		with self.assertRaises(frappe.ValidationError):
			order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": self.item, "qty": 10}],
				expected_dispatch=DISPATCH,
				customer_address=self.billing_address,
				shipping_address_name=self.shipping_address,
				inquiry=inquiry["id"],
				channel="Wholesale",
			)

	def test_create_order_channel_override_by_an_unauthorized_user_is_queued_not_applied(self):
		email = "order.sales.only@pacific.test"
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": "Sales",
				"send_welcome_email": 0,
				"roles": [{"role": "DMS Sales"}],
			}
		).insert(ignore_permissions=True)

		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		before = frappe.db.count("Sales Order")

		frappe.set_user(email)
		result = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
			channel="Bulk",
		)

		self.assertTrue(result["approvalRequired"])
		self.assertEqual(result["approval"]["triggerType"], "Channel Override")
		self.assertEqual(frappe.db.count("Sales Order"), before)

	def test_create_order_auto_classifies_bulk_from_the_dealers_type(self):
		bulk_dealer = make_dealer("Order Bulk-Type Dealer")
		frappe.db.set_value("Customer", bulk_dealer, "custom_dealer_type", "Project")
		bulk_billing, bulk_shipping = make_dealer_addresses(bulk_dealer)
		inquiry = inquiry_api.create_inquiry(dealer=bulk_dealer, item=self.item, qty=10, source="Phone")

		order = order_api.create_order(
			dealer=bulk_dealer,
			lines=[{"item": self.item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=bulk_billing,
			shipping_address_name=bulk_shipping,
			inquiry=inquiry["id"],
		)
		self.assertEqual(order["channel"], "Project")

	def test_advance_order_stage_follows_forward_flow(self):
		order = self._make_order()

		updated = order_api.advance_order_stage(order["id"], "Picking")
		self.assertEqual(updated["stage"], "Picking")
		self.assertEqual(len(updated["history"]), 3)  # Created, Confirmed, Picking

		order_api.confirm_advance_payment(order["id"])
		updated = order_api.advance_order_stage(order["id"], "Ready to Dispatch")
		self.assertEqual(updated["stage"], "Ready to Dispatch")

	def test_advance_order_stage_refuses_ready_to_dispatch_without_advance_confirmed(self):
		order = self._make_order()
		order_api.advance_order_stage(order["id"], "Picking")
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order["id"], "Ready to Dispatch")

	def test_confirm_advance_payment_unblocks_ready_to_dispatch(self):
		order = self._make_order()
		order_api.advance_order_stage(order["id"], "Picking")

		confirmed = order_api.confirm_advance_payment(order["id"])
		self.assertTrue(confirmed["advanceConfirmed"])

		updated = order_api.advance_order_stage(order["id"], "Ready to Dispatch")
		self.assertEqual(updated["stage"], "Ready to Dispatch")

	def test_confirm_advance_payment_requires_management_role(self):
		order = self._make_order()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			order_api.confirm_advance_payment(order["id"])

	def test_confirm_advance_payment_can_be_reversed(self):
		order = self._make_order()
		order_api.confirm_advance_payment(order["id"])
		reversed_order = order_api.confirm_advance_payment(order["id"], confirmed=False)
		self.assertFalse(reversed_order["advanceConfirmed"])

		order_api.advance_order_stage(order["id"], "Picking")
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order["id"], "Ready to Dispatch")

	def test_order_reports_required_and_received_advance(self):
		order = self._make_order()
		advance = order["advance"]
		self.assertTrue(advance["applies"])
		self.assertEqual(advance["percent"], 30)
		self.assertAlmostEqual(advance["required"], round(order["total"] * 0.30, 2), places=2)
		self.assertEqual(advance["received"], 0)
		self.assertFalse(advance["satisfied"])

	def test_dealer_without_advance_terms_is_not_gated(self):
		order = self._make_order()
		frappe.db.set_value("Sales Order", order["id"], "payment_terms_template", None)
		frappe.db.set_value("Customer", self.dealer, "payment_terms", None)
		try:
			order_api.advance_order_stage(order["id"], "Picking")
			updated = order_api.advance_order_stage(order["id"], "Ready to Dispatch")
			self.assertEqual(updated["stage"], "Ready to Dispatch")
			self.assertFalse(updated["advance"]["applies"])
		finally:
			frappe.db.set_value("Customer", self.dealer, "payment_terms", self.advance_terms)

	def test_received_advance_opens_gate_without_manual_confirmation(self):
		order = self._make_order()
		order_api.advance_order_stage(order["id"], "Picking")
		required = order["advance"]["required"]
		frappe.db.set_value("Sales Order", order["id"], "advance_paid", required)
		updated = order_api.advance_order_stage(order["id"], "Ready to Dispatch")
		self.assertEqual(updated["stage"], "Ready to Dispatch")
		self.assertFalse(updated["advanceConfirmed"])

	def test_part_paid_advance_still_blocks_dispatch(self):
		order = self._make_order()
		order_api.advance_order_stage(order["id"], "Picking")
		frappe.db.set_value("Sales Order", order["id"], "advance_paid", order["advance"]["required"] - 1)
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order["id"], "Ready to Dispatch")

	def test_advance_order_stage_rejects_skipping_ahead(self):
		order = self._make_order()
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order["id"], "Dispatched")

	def test_advance_order_stage_allows_cancel_but_not_after_delivered(self):
		order = self._make_order()
		cancelled = order_api.advance_order_stage(order["id"], "Cancelled")
		self.assertEqual(cancelled["stage"], "Cancelled")

		order2 = self._make_order()
		self._stock(self.item, 10)
		self._dispatch(order2["id"])
		order_api.advance_order_stage(order2["id"], "Delivered")
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order2["id"], "Cancelled")

	def test_entering_picking_stage_creates_pick_tasks(self):
		order = self._make_order(qty=25)
		order_api.advance_order_stage(order["id"], "Picking")

		tasks = picking_api.list_pick_tasks(order["id"])["items"]
		self.assertEqual(len(tasks), 1)
		self.assertEqual(tasks[0]["itemCode"], self.item)
		self.assertEqual(tasks[0]["qty"], 25)
		self.assertEqual(tasks[0]["status"], "Pending")

	def test_warehouse_alone_can_confirm_the_dispatch_but_not_move_or_cancel_an_order(self):
		"""Warehouse loads the lorry, so they confirm the dispatch from the Scan page. They are not given the
		rest of the order: the earlier stages and cancelling stay with Sales and Management. The user holds no
		ERPNext stock or sales role, so the Delivery Note the dispatch posts also has to work for DMS Warehouse alone."""
		# Its own item: the shared one is already spoken for by other tests' open orders in this transaction.
		code = f"WH-ONLY-ITEM-{frappe.generate_hash(length=5)}"
		item = make_item(code, "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		self._stock(item, 40, bay=make_bay(f"WH-ONLY-{frappe.generate_hash(length=5)}", categories=["Vitrified"]))
		email = "warehouse.only@test.example"
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "Warehouse", "send_welcome_email": 0, "roles": [{"role": "DMS Warehouse"}]}
		).insert(ignore_permissions=True)

		def make_order():
			inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=item, qty=5, source="Phone")
			return order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": item, "qty": 5}],
				expected_dispatch=DISPATCH,
				customer_address=self.billing_address,
				shipping_address_name=self.shipping_address,
				inquiry=inquiry["id"],
			)

		early = make_order()
		ready = make_order()
		order_api.advance_order_stage(ready["id"], "Picking")
		task = picking_api.list_pick_tasks(ready["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"status": "Picked"})
		order_api.confirm_advance_payment(ready["id"])
		order_api.advance_order_stage(ready["id"], "Ready to Dispatch")

		frappe.set_user(email)
		for order, stage in ((early["id"], "Picking"), (ready["id"], "Delivered"), (ready["id"], "Cancelled")):
			with self.subTest(stage=stage):
				with self.assertRaises(frappe.PermissionError):
					order_api.advance_order_stage(order, stage)
		dispatched = order_api.advance_order_stage(ready["id"], "Dispatched")
		self.assertEqual(dispatched["stage"], "Dispatched")
		note = frappe.db.get_value("Delivery Note Item", {"against_sales_order": ready["id"]}, "parent")
		self.assertTrue(note)
		# Posted under the system user so it could be read and submitted, but the note is theirs.
		self.assertEqual(frappe.db.get_value("Delivery Note", note, "owner"), email)

	def test_dispatch_is_refused_until_every_line_is_marked_picked(self):
		item = make_item("ORDER-DISPATCH-UNPICKED", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		self._stock(item, 10)

		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		order_api.confirm_advance_payment(order["id"])
		order_api.advance_order_stage(order["id"], "Picking")
		order_api.advance_order_stage(order["id"], "Ready to Dispatch")

		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order["id"], "Dispatched")
		# The stage must not have half-advanced.
		self.assertEqual(order_api.get_order(order["id"])["stage"], "Ready to Dispatch")

		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		dispatched = order_api.advance_order_stage(order["id"], "Dispatched")
		self.assertEqual(dispatched["stage"], "Dispatched")

	def test_a_delivery_note_made_with_erpnexts_own_button_is_refused_until_the_order_is_dispatched(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

		order = self._make_order(qty=2)
		bay = make_bay("ORDER-TEST-GUARD-BAY", categories=["Vitrified"])["id"]
		native = make_delivery_note(order["id"])
		for row in native.items:
			row.warehouse = bay
		native.insert(ignore_permissions=True)

		with self.assertRaises(frappe.ValidationError) as refused:
			native.submit()

		self.assertIn("Dispatch", str(refused.exception))
		self.assertEqual(order_api.get_order(order["id"])["stage"], "Confirmed")
		self.assertEqual(frappe.db.get_value("Delivery Note", native.name, "docstatus"), 0)

	def test_the_delivery_note_guard_lets_a_second_note_after_dispatch_and_a_return_through(self):
		order = self._make_order(qty=2)

		def note(is_return=0, prevalidated=False):
			doc = frappe.new_doc("Delivery Note")  # unsaved: the guard only reads it
			doc.is_return = is_return
			doc.append("items", {"against_sales_order": order["id"]})
			doc.flags.dms_prevalidated = prevalidated
			return doc

		with self.assertRaises(frappe.ValidationError):
			order_api.guard_native_delivery_note(note())  # Confirmed: use Dispatch
		order_api.guard_native_delivery_note(note(is_return=1))
		order_api.guard_native_delivery_note(note(prevalidated=True))  # the app's own dispatch
		frappe.db.set_value("Sales Order", order["id"], "custom_fulfillment_stage", "Dispatched")
		order_api.guard_native_delivery_note(note())  # a further note on a dispatched order is a plain ERPNext one

	def test_dispatch_posts_a_real_delivery_note_against_the_picked_bay_and_batch(self):
		item = make_item("ORDER-DN-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		bay = self._stock(item, 10)
		from dms_erp.warehouse.utils import total_stock_for_item

		self.assertEqual(total_stock_for_item(item), 10)

		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		order_api.advance_order_stage(order["id"], "Picking")
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		order_api.confirm_advance_payment(order["id"])
		order_api.advance_order_stage(order["id"], "Ready to Dispatch")

		dispatched = order_api.advance_order_stage(order["id"], "Dispatched")
		self.assertEqual(len(dispatched["deliveryNotes"]), 1)
		dn = dispatched["deliveryNotes"][0]
		self.assertEqual(dn["lines"], [{"itemCode": item, "qty": 10, "warehouse": bay, "batchNo": f"{item}-DN-B1"}])
		self.assertTrue(frappe.db.get_value("Delivery Note", dn["id"], "docstatus") == 1)

		# The real stock effect: on-hand drops by what was actually dispatched.
		self.assertEqual(total_stock_for_item(item), 0)

		# Dispatching the same order a second time (e.g. a retry) must never double-post.
		with self.assertRaises(frappe.ValidationError):
			order_api.advance_order_stage(order["id"], "Dispatched")

	def _dispatch_from_pickers_lot(self, item, qty, picked_bay, picked_batch):
		"""An order for `qty` of `item`, dispatched with its one Pick Task pointed at `picked_bay` /
		`picked_batch` the way a picker changing them on the task would leave it."""
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": qty}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		order_api.advance_order_stage(order["id"], "Picking")
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(
			task["id"],
			{"picker": "Administrator", "suggestedBayId": picked_bay, "batchNumber": picked_batch, "status": "Picked"},
		)
		order_api.confirm_advance_payment(order["id"])
		order_api.advance_order_stage(order["id"], "Ready to Dispatch")
		return order_api.advance_order_stage(order["id"], "Dispatched")["deliveryNotes"][0]["lines"]

	def _two_lots(self, item, big, small):
		"""`big` boxes in one bay/batch and `small` in another: largest-first would always pick the first."""
		bays = []
		for suffix, qty in (("BIG", big), ("SMALL", small)):
			bay = make_bay(f"{item}-{suffix}-BAY", categories=["Vitrified"])
			allocation_api.create_allocation(
				item=item,
				batch_no=f"{item}-{suffix}",
				total_qty=qty,
				lines=[{"bay": bay["code"], "qty": qty}],
				supplier=self.supplier,
			)
			bays.append(bay["id"])
		return bays

	def test_the_delivery_note_draws_from_the_bay_and_batch_the_picker_recorded(self):
		item = make_item("ORDER-PICKED-LOT-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		_big_bay, small_bay = self._two_lots(item, big=10, small=6)

		lines = self._dispatch_from_pickers_lot(item, 4, small_bay, f"{item}-SMALL")

		# Largest-first would have taken these 4 from the 10-box lot.
		self.assertEqual(lines, [{"itemCode": item, "qty": 4, "warehouse": small_bay, "batchNo": f"{item}-SMALL"}])

	def test_what_the_pickers_lot_cannot_cover_spills_to_the_largest_other_lot(self):
		item = make_item("ORDER-PICKED-SPILL-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		big_bay, small_bay = self._two_lots(item, big=10, small=3)

		lines = self._dispatch_from_pickers_lot(item, 5, small_bay, f"{item}-SMALL")

		# Not refused for a short lot: the picker's 3 first, the other 2 from the rest.
		self.assertEqual(
			lines,
			[
				{"itemCode": item, "qty": 3, "warehouse": small_bay, "batchNo": f"{item}-SMALL"},
				{"itemCode": item, "qty": 2, "warehouse": big_bay, "batchNo": f"{item}-BIG"},
			],
		)

	def test_the_previews_save_nothing_and_match_what_is_then_created(self):
		self._stock(self.item, 10)
		order = self._make_order(qty=10)
		blocked = order_api.preview_delivery_note(order["id"])
		self.assertTrue(blocked["reason"])

		self._dispatch(order["id"])
		before = frappe.db.count("Sales Invoice")
		line = order_api.preview_sales_invoice(order["id"])["items"][0]["line"]
		shown = order_api.preview_sales_invoice(order["id"], qty_by_item={line: 4})
		self.assertEqual((shown["items"][0]["qty"], frappe.db.count("Sales Invoice")), (4, before))
		# A line at 0 stays off the invoice; with only one line that leaves nothing to bill.
		with self.assertRaises(frappe.ValidationError):
			order_api.preview_sales_invoice(order["id"], qty_by_item={line: 0})
		made = order_api.create_sales_invoice(order["id"], qty_by_item={line: 4})
		self.assertAlmostEqual(made["grandTotal"], shown["roundedTotal"], delta=1)

	def test_an_invoice_made_from_a_delivery_note_names_it_and_bills_only_what_is_left(self):
		self._stock(self.item, 10)
		order = self._make_order(qty=10)
		self._dispatch(order["id"])
		note = frappe.db.get_value("Delivery Note Item", {"against_sales_order": order["id"], "docstatus": 1}, "parent")

		line = order_api.preview_sales_invoice(order["id"], delivery_note=note)["items"][0]["line"]
		made = order_api.create_sales_invoice(order["id"], qty_by_item={line: 4}, delivery_note=note)
		invoice = made["id"]
		self.assertEqual(
			frappe.db.get_value("Sales Invoice Item", {"parent": invoice}, ["delivery_note", "qty", "docstatus"]),
			(note, 4, 0),
		)

		frappe.get_doc("Sales Invoice", invoice).submit()
		self.assertEqual(order_api.preview_sales_invoice(order["id"], delivery_note=note)["items"][0]["qty"], 6)

	def test_an_advance_on_the_order_leaves_only_the_balance_on_the_invoice(self):
		from dms_erp.finance import payment_entry_api
		from dms_erp.sales import invoice_api

		self._stock(self.item, 10)
		order = self._make_order(qty=10)
		company = frappe.db.get_value("Sales Order", order["id"], "company")
		account = payment_entry_api._bank_accounts(company)[0]["id"]
		advance = payment_entry_api.create_payment("Sales Order", order["id"], 1000, account, reference_no="ADV-1")
		payment_entry_api.submit_payment(advance["id"])
		self._dispatch(order["id"])

		self.assertEqual(order_api.preview_sales_invoice(order["id"])["advance"], 1000)
		invoice = order_api.create_sales_invoice(order["id"])["id"]
		invoice_api.submit_sales_invoice(invoice)

		total, outstanding = frappe.db.get_value("Sales Invoice", invoice, ["grand_total", "outstanding_amount"])
		self.assertAlmostEqual(outstanding, total - 1000, delta=1)
		self.assertEqual(payment_entry_api.get_payment_options("Sales Invoice", invoice)["suggested"], outstanding)
		# The order's advance gate still sees the money.
		self.assertEqual(frappe.db.get_value("Sales Order", order["id"], "advance_paid"), 1000)

	def test_the_dealer_of_a_draft_order_can_be_changed_but_not_when_it_answers_an_enquiry(self):
		other = make_dealer("Order Other Dealer")
		billing, shipping = make_dealer_addresses(other)
		kwargs = {"expected_dispatch": DISPATCH, "lines": [{"item": self.item, "qty": 5}]}
		draft = order_api.create_order(
			dealer=self.dealer,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			save_as_draft=True,
			**kwargs,
		)
		order_api.update_draft_order(
			draft["id"], customer_address=billing, shipping_address_name=shipping, dealer=other, **kwargs
		)
		self.assertEqual(
			frappe.db.get_value("Sales Order", draft["id"], ["customer", "customer_address"]), (other, billing)
		)

		frappe.db.set_value("Sales Order", draft["id"], {"custom_source_type": "Inquiry", "custom_source_ref": "X"})
		with self.assertRaises(frappe.ValidationError):
			order_api.update_draft_order(
				draft["id"],
				customer_address=self.billing_address,
				shipping_address_name=self.shipping_address,
				dealer=self.dealer,
				**kwargs,
			)

	def test_create_sales_invoice_carries_the_orders_channel(self):
		# BRD C.4.3 -- the retail/bulk tag follows the order onto its invoice.
		bulk_order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 3}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			channel="Bulk",
		)
		frappe.db.set_value("Sales Order", bulk_order["id"], "custom_fulfillment_stage", "Dispatched")
		invoice = order_api.create_sales_invoice(bulk_order["id"])
		self.assertEqual(invoice["channel"], "Bulk")
		# What the frontend actually re-fetches (createSalesInvoice follows with get_order).
		self.assertEqual(order_api.get_order(bulk_order["id"])["invoices"][0]["channel"], "Bulk")

		retail_order = self._make_order()
		frappe.db.set_value("Sales Order", retail_order["id"], "custom_fulfillment_stage", "Dispatched")
		invoice = order_api.create_sales_invoice(retail_order["id"])
		self.assertEqual(invoice["channel"], "Retail")

	def test_invoice_is_a_draft_until_submitted(self):
		order = self._make_order()
		frappe.db.set_value("Sales Order", order["id"], "custom_fulfillment_stage", "Dispatched")
		invoice = order_api.create_sales_invoice(order["id"])
		self.assertTrue(invoice["draft"])
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice["id"], "docstatus"), 0)
		# ERPNext doesn't count a draft as billed, so only our own check stops a second one.
		with self.assertRaises(frappe.ValidationError):
			order_api.create_sales_invoice(order["id"])
		self.assertEqual(invoice_api.submit_sales_invoice(invoice["id"])["state"], "submitted")

	def test_a_deleted_draft_invoice_frees_the_order(self):
		order = self._make_order()
		frappe.db.set_value("Sales Order", order["id"], "custom_fulfillment_stage", "Dispatched")
		invoice = order_api.create_sales_invoice(order["id"])
		invoice_api.delete_draft_sales_invoice(invoice["id"])
		self.assertTrue(order_api.create_sales_invoice(order["id"])["draft"])

	def test_write_requires_sales_or_management_role(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=1, source="Phone")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": self.item, "qty": 1}],
				expected_dispatch=DISPATCH,
				customer_address=self.billing_address,
				shipping_address_name=self.shipping_address,
				inquiry=inquiry["id"],
			)

	def test_list_orders_is_paginated_and_searchable(self):
		dealer = make_dealer("Order Pagination Dealer")
		billing, shipping = make_dealer_addresses(dealer)
		item = make_item("ORDER-PAGINATION-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")

		created = []
		for _ in range(3):
			inquiry = inquiry_api.create_inquiry(dealer=dealer, item=item, qty=10, source="Phone")
			created.append(
				order_api.create_order(
					dealer=dealer,
					lines=[{"item": item, "qty": 10}],
					expected_dispatch=DISPATCH,
					customer_address=billing,
					shipping_address_name=shipping,
					inquiry=inquiry["id"],
				)
			)

		page = order_api.list_orders(dealer=dealer, limit=2, offset=0)
		self.assertEqual(page["total"], 3)
		self.assertEqual(len(page["items"]), 2)

		next_page = order_api.list_orders(dealer=dealer, limit=2, offset=2)
		self.assertEqual(len(next_page["items"]), 1)

		found = order_api.list_orders(dealer=dealer, search=created[0]["id"])
		self.assertEqual(found["total"], 1)
		self.assertEqual(found["items"][0]["id"], created[0]["id"])

	def test_create_order_with_no_discount_passes_the_approved_rate_through_unrounded(self):
		# Regression guard: discount support must not introduce new rounding for
		# the (still overwhelmingly common) zero-discount line.
		order = self._make_order()
		self.assertEqual(order["lines"][0]["priceListRate"], 360)
		self.assertEqual(order["lines"][0]["discountPercentage"], 0)
		self.assertEqual(order["lines"][0]["rate"], 360)

	def test_create_order_applies_line_level_discount(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 10, "discount_percentage": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		line = order["lines"][0]
		self.assertEqual(line["priceListRate"], 360)
		self.assertEqual(line["discountPercentage"], 10)
		self.assertEqual(line["rate"], 324)  # 360 * 0.9

	def test_create_order_rejects_an_out_of_range_discount(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		with self.assertRaises(frappe.ValidationError):
			order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": self.item, "qty": 10, "discount_percentage": 150}],
				expected_dispatch=DISPATCH,
				customer_address=self.billing_address,
				shipping_address_name=self.shipping_address,
				inquiry=inquiry["id"],
			)

	def test_an_unpriced_item_is_ordered_at_a_typed_rate_like_a_quotation_but_not_without_one(self):
		"""The order form has a Rate box, but an item with no approved dealer price was refused whatever was
		typed in it, while the same item could be quoted at a typed rate. Orders now follow the quotation rule;
		with no rate typed it is still refused."""
		from dms_erp.catalog import dealer_catalog_api

		unpriced = make_item("ORDER-UNPRICED-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(self.dealer, unpriced, True)
		common = dict(
			dealer=self.dealer,
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)

		with self.assertRaises(frappe.ValidationError):
			order_api.create_order(lines=[{"item": unpriced, "qty": 2}], **common)

		order = order_api.create_order(lines=[{"item": unpriced, "qty": 2, "rate": 450}], **common)
		line = order["lines"][0]
		self.assertEqual(line["rate"], 450)
		self.assertEqual(line["priceListRate"], 450)  # the typed rate is the base, so a reload shows the same line

	def test_create_order_respects_a_per_line_delivery_date_override(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 10, "delivery_date": LINE_DELIVERY}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		self.assertEqual(order["lines"][0]["deliveryDate"], LINE_DELIVERY)
		# ERPNext's own SalesOrder.validate moves the header delivery date to the latest
		# line's date, so a later per-line date becomes the order's expected dispatch.
		self.assertEqual(order["expectedDispatch"], LINE_DELIVERY)

	def test_create_order_falls_back_to_the_order_level_delivery_date(self):
		order = self._make_order()
		self.assertEqual(order["lines"][0]["deliveryDate"], DISPATCH)

	def _make_tax_template(self, name_suffix: str, rate: float = 18, is_default: bool = False) -> str:
		company = ensure_company()
		account = frappe.get_all("Account", filters={"company": company, "is_group": 0}, limit=1, pluck="name")
		if not account:
			self.skipTest("Test company has no Chart of Accounts to pick a leaf account from.")
		template_name = f"Order Test GST {name_suffix}"
		if frappe.db.exists("Sales Taxes and Charges Template", {"title": template_name, "company": company}):
			existing = frappe.db.get_value("Sales Taxes and Charges Template", {"title": template_name, "company": company}, "name")
			if is_default:
				existing_doc = frappe.get_doc("Sales Taxes and Charges Template", existing)
				existing_doc.is_default = 1
				existing_doc.save(ignore_permissions=True)
			return existing
		template = frappe.get_doc(
			{
				"doctype": "Sales Taxes and Charges Template",
				"title": template_name,
				"company": company,
				"is_default": 1 if is_default else 0,
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": account[0],
						"description": template_name,
						"rate": rate,
					}
				],
			}
		)
		template.insert(ignore_permissions=True)
		return template.name

	def test_create_order_applies_a_tax_template_and_lets_erpnext_compute_the_total(self):
		template_name = self._make_tax_template("A", rate=18)
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
			taxes_and_charges=template_name,
		)
		self.assertEqual(order["taxesAndCharges"], template_name)
		self.assertEqual(len(order["taxes"]), 1)
		self.assertEqual(order["taxes"][0]["rate"], 18)
		# 10 boxes * 360/box = 3600 net; 18% of that is exactly what ERPNext's own
		# calculate_taxes_and_totals should have computed, not anything this app derived.
		self.assertEqual(order["netTotal"], 3600)
		self.assertEqual(order["totalTaxesAndCharges"], 648)
		self.assertEqual(order["total"], 4248)

	def test_create_order_without_a_tax_template_stays_untaxed(self):
		order = self._make_order()
		self.assertFalse(order["taxesAndCharges"])
		self.assertEqual(order["taxes"], [])
		self.assertEqual(order["total"], order["netTotal"])

	def test_create_order_without_a_tax_template_ignores_the_companys_default_template(self):
		"""Regression for the "hardcoded 18% for all customers" QA report: on a site
		with a default Sales Taxes and Charges Template configured, ERPNext's own
		validate()-time logic (Accounts Settings > "Add taxes from Taxes and Charges/
		Item Tax Template") would otherwise silently apply it to any new order whose
		taxes table is still empty -- regardless of what the caller asked for. An
		order created with no taxes_and_charges must stay genuinely untaxed even when
		a default exists, not just when the test company happens to have none."""
		self._make_tax_template("Default", rate=18, is_default=True)
		order = self._make_order()
		self.assertFalse(order["taxesAndCharges"])
		self.assertEqual(order["taxes"], [])
		self.assertEqual(order["totalTaxesAndCharges"], 0)
		self.assertEqual(order["total"], order["netTotal"])

	def test_list_tax_templates_surfaces_the_sites_own_configured_templates(self):
		template_name = self._make_tax_template("B", rate=12)
		templates = sales_utils.list_tax_templates()
		self.assertIn(template_name, [t["id"] for t in templates])

	def test_same_items_and_quantities_again_are_flagged_as_a_possible_duplicate(self):
		# BRD C.2.4: same dealer, same material and quantity, different PO number.
		from dms_erp.warehouse.test_fixtures import make_dealer, make_dealer_addresses

		dealer = make_dealer("Duplicate PO Test Dealer")
		billing, shipping = make_dealer_addresses(dealer)
		lines = [{"item": self.item, "qty": 7}]
		first = order_api.create_order(
			dealer=dealer, lines=lines, expected_dispatch=DISPATCH, customer_address=billing, shipping_address_name=shipping, customer_po="PO-A"
		)
		self.assertEqual(first["possibleDuplicates"], [])

		second = order_api.create_order(
			dealer=dealer, lines=lines, expected_dispatch=DISPATCH, customer_address=billing, shipping_address_name=shipping, customer_po="PO-B"
		)
		self.assertEqual(second["possibleDuplicates"], [first["id"]])
		self.assertTrue(any("Possible duplicate" in (e.get("note") or "") for e in second["history"]))

		# A different quantity is a different order, not a duplicate.
		third = order_api.create_order(
			dealer=dealer, lines=[{"item": self.item, "qty": 8}], expected_dispatch=DISPATCH, customer_address=billing, shipping_address_name=shipping
		)
		self.assertEqual(third["possibleDuplicates"], [])

		# A cancelled order no longer counts.
		order_api.advance_order_stage(first["id"], "Cancelled")
		order_api.advance_order_stage(second["id"], "Cancelled")
		fourth = order_api.create_order(
			dealer=dealer, lines=lines, expected_dispatch=DISPATCH, customer_address=billing, shipping_address_name=shipping
		)
		self.assertEqual(fourth["possibleDuplicates"], [])

	def _make_uom_item(self):
		item = make_item("ORDER-UOM-TEST-ITEM", "Vitrified")
		frappe.db.set_value(
			"Item",
			item,
			{"custom_pieces_per_box": 4, "custom_sqft_per_box": 15.5, "custom_weight_per_box_kg": 28},
		)
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		return item

	def test_order_line_entered_in_sqft_is_converted_to_boxes(self):
		item = self._make_uom_item()
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": 50, "uom": "Sqft"}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		line = order["lines"][0]
		self.assertEqual(line["qty"], 4)  # ceil(50 / 15.5) = 4 boxes
		self.assertEqual(line["enteredQty"], 50)
		self.assertEqual(line["enteredUom"], "Sqft")
		self.assertEqual(line["amount"], 4 * 360)

	def test_order_line_left_in_box_carries_no_entered_fields(self):
		order = self._make_order(qty=6)
		line = order["lines"][0]
		self.assertEqual(line["qty"], 6)
		self.assertIsNone(line["enteredQty"])
		self.assertIsNone(line["enteredUom"])

	def test_order_line_uom_without_a_conversion_factor_is_refused(self):
		item = make_item("ORDER-UOM-NO-FACTOR-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		with self.assertRaises(frappe.ValidationError):
			order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": item, "qty": 10, "uom": "Pcs"}],
				expected_dispatch=DISPATCH,
				customer_address=self.billing_address,
				shipping_address_name=self.shipping_address,
			)

	def test_uom_conversion_happens_before_channel_classification(self):
		"""A line entered in Sqft must be converted to boxes before auto_classify_channel
		ever compares qty against the item's bulk_qty_threshold: 2000 (raw sqft) would
		wrongly trip a 500-box Bulk threshold, but the real box-equivalent (130) does not."""
		item = self._make_uom_item()
		frappe.db.set_value("Item", item, "custom_bulk_qty_threshold", 500)
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": 2000, "uom": "Sqft"}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		self.assertEqual(order["lines"][0]["qty"], 130)  # ceil(2000 / 15.5)
		self.assertEqual(order["channel"], "Retail")  # 130 boxes stays under the 500-box threshold

	# -- BRD C.3.3: bill-to/ship-to mandatory addresses, interstate/e-Way Bill signals --

	def _make_company_address(self, state: str) -> str:
		"""Only the interstate/ewayBillLikely tests below need a real Company Address
		on file -- without one, sales.utils.company_gst_state returns None and
		is_interstate_delivery stays unknown (its own tri-state contract), which is
		exactly what every other test in this suite relies on by not setting one up."""
		company = ensure_company()
		existing = frappe.db.get_value(
			"Dynamic Link", {"link_doctype": "Company", "link_name": company, "parenttype": "Address"}, "parent"
		)
		if existing:
			frappe.db.set_value("Address", existing, "state", state)
			return existing
		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_type": "Billing",
				"address_line1": "1 Company Address",
				"city": "Company City",
				"state": state,
				"pincode": "360001",
				"country": "India",
				"links": [{"link_doctype": "Company", "link_name": company}],
			}
		)
		address.insert(ignore_permissions=True)
		return address.name

	def test_create_order_rejects_an_address_not_on_file_for_the_dealer(self):
		other_dealer = make_dealer("Order Foreign Address Dealer")
		other_billing, _ = make_dealer_addresses(other_dealer)
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		with self.assertRaises(frappe.ValidationError):
			order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": self.item, "qty": 10}],
				expected_dispatch=DISPATCH,
				customer_address=other_billing,
				shipping_address_name=self.shipping_address,
				inquiry=inquiry["id"],
			)

	def test_create_order_rejects_a_missing_address(self):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		with self.assertRaises(frappe.ValidationError):
			order_api.create_order(
				dealer=self.dealer,
				lines=[{"item": self.item, "qty": 10}],
				expected_dispatch=DISPATCH,
				customer_address="",
				shipping_address_name=self.shipping_address,
				inquiry=inquiry["id"],
			)

	def test_order_is_not_interstate_when_shipping_and_company_share_the_same_state(self):
		self._make_company_address("Gujarat")  # make_dealer_addresses' own dealer addresses are also Gujarat
		order = self._make_order()
		self.assertFalse(order["isInterstate"])

	def test_order_is_interstate_when_shipping_state_differs_from_the_companys(self):
		self._make_company_address("Gujarat")
		far_shipping = create_dealer_address(
			dealer=self.dealer,
			address_type="Shipping",
			address_line1="2 Far Shipping St",
			city="Mumbai",
			state="Maharashtra",
			pincode="400001",
		)["id"]
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=far_shipping,
			inquiry=inquiry["id"],
		)
		self.assertTrue(order["isInterstate"])
		self.assertTrue(order["isSiteDelivery"])
		# Under the default 50000 threshold (this order's total is well below it), so
		# ewayBillLikely falls through to the now-True interstate signal.
		self.assertTrue(order["ewayBillLikely"])

	def test_order_is_site_delivery_when_shipping_differs_from_billing_even_same_state(self):
		other_shipping = create_dealer_address(
			dealer=self.dealer,
			address_type="Shipping",
			address_line1="3 Other Shipping St",
			city="Test City",
			state="Gujarat",
			pincode="360002",
		)["id"]
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 10}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=other_shipping,
			inquiry=inquiry["id"],
		)
		self.assertTrue(order["isSiteDelivery"])

	def test_eway_bill_likely_true_when_total_crosses_the_threshold_regardless_of_state(self):
		# No Company Address set up in this test -- isInterstate stays None (unknown),
		# proving the threshold crossing is its own independent trigger, not routed
		# through interstate-ness.
		frappe.db.set_single_value("DMS Sales Settings", "eway_bill_threshold_amount", 1000)
		try:
			order = self._make_order(qty=10)  # 10 * 360 = 3600, well over the lowered threshold
		finally:
			frappe.db.set_single_value("DMS Sales Settings", "eway_bill_threshold_amount", 50000)
		self.assertIsNone(order["isInterstate"])
		self.assertTrue(order["ewayBillLikely"])

	def test_create_sales_invoice_carries_the_orders_addresses(self):
		self._stock(self.item, 10)
		order = self._make_order()
		self._dispatch(order["id"])

		invoice = order_api.create_sales_invoice(order["id"])
		invoice_doc = frappe.get_doc("Sales Invoice", invoice["id"])
		self.assertEqual(invoice_doc.customer_address, self.billing_address)
		self.assertEqual(invoice_doc.shipping_address_name, self.shipping_address)


class TestOrderSearchQueries(FrappeTestCase):
	"""The Orders search box is one leading-wildcard LIKE per field, none of which an index can serve, so
	each is a full pass over the order table. It was seven queries; it must stay two (the order's own six
	fields in one OR, and the invoice number)."""

	def test_a_search_runs_two_like_queries_not_seven(self):
		seen = []
		real = frappe.db.sql

		def spy(query, *args, **kwargs):
			if isinstance(query, str) and " like " in query.lower():
				seen.append(query)
			return real(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", spy):
			order_api.list_orders(search="zz-no-such-order", limit=20)
		self.assertEqual(len(seen), 2, seen)


class TestOrderPageContext(FrappeTestCase):
	"""One page of orders looks up its invoices, delivery notes, drop-ship POs and item images in a fixed
	number of queries, however many orders the page holds. Each used to be looked up per order (about 36
	queries an order, 700 for a page of twenty)."""

	@staticmethod
	def _orders(n):
		return [Loaded(name=f"SO-NONE-{i}", items=[frappe._dict(item_code=f"NO-ITEM-{i}")]) for i in range(n)]

	def _count_queries(self, fn):
		seen = []
		real = frappe.db.sql

		def spy(query, *args, **kwargs):
			seen.append(query)
			return real(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", spy):
			fn()
		return len(seen)

	def test_the_page_lookups_run_and_find_nothing_for_orders_that_do_not_exist(self):
		context = order_api._order_context(self._orders(3))
		self.assertEqual(context, {"invoiced": {}, "invoices": {}, "notes": {}, "drop_ship": {}, "images": {}})

	def test_an_empty_page_asks_nothing(self):
		self.assertEqual(self._count_queries(lambda: order_api._order_context([])), 0)

	def test_the_query_count_does_not_grow_with_the_number_of_orders(self):
		one = self._count_queries(lambda: order_api._order_context(self._orders(1)))
		many = self._count_queries(lambda: order_api._order_context(self._orders(25)))
		self.assertEqual(one, many)

	def test_the_one_at_a_time_path_still_answers_without_a_context(self):
		# get_order and the dealer portal serialize a single order with no page context.
		self.assertEqual(order_api._invoiced_qty_by_line("SO-NONE-0"), {})
		self.assertEqual(order_api._order_invoices("SO-NONE-0"), [])
		self.assertEqual(order_api._order_delivery_notes("SO-NONE-0"), [])
