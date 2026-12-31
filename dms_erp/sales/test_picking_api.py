import itertools

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.sales import inquiry_api, order_api, picking_api
from dms_erp.warehouse import allocation_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_bay,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)

# Relative to today: a fixed date rotted into the past, and ERPNext then refuses the order
# ("Expected Delivery Date should be after Sales Order Date").
DISPATCH = str(add_days(today(), 30))


_OWN_ITEMS = itertools.count(1)


class TestPickingApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		cls.supplier = make_supplier("Picking Test Supplier")
		cls.dealer = make_dealer("Picking Test Dealer")
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)
		cls.item = make_item("PICK-TEST-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=360, reason="Launch")
		cls.bay = make_bay("PICK-A-01", categories=["Vitrified"])

	def tearDown(self):
		frappe.set_user("Administrator")

	def _make_order_in_picking(self, qty, item=None):
		item = item or self.item
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=item, qty=qty, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": qty}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		order_api.advance_order_stage(order["id"], "Picking")
		return order

	def test_auto_allocate_reads_real_stock(self):
		# The order comes first: once an item has stock, an order for more than is free is refused
		# (6 Nov 2026 backorder rule), so 25 against 15 can only exist as a backorder stocked later.
		item = self._stocked_item()
		order = self._make_order_in_picking(qty=25, item=item)
		allocation_api.create_allocation(
			item=item, batch_no="PICK-BATCH-1", total_qty=15, lines=[{"bay": "PICK-A-01", "qty": 15}], supplier=self.supplier
		)
		task = picking_api.list_pick_tasks(order["id"])["items"][0]

		allocated = picking_api.auto_allocate(task["id"])
		self.assertEqual(allocated["allocated"], 15)  # only 15 in stock against a 25 qty task
		self.assertEqual(allocated["status"], "Allocated")

	def test_ensure_pick_tasks_routes_damaged_line_to_a_damage_bay(self):
		"""ISS-2026-00678 -- a Sales Order Item flagged custom_damaged_stock must get
		suggested a Damages Bay specifically (suggest_bays(..., kind="damage")), not
		whatever "main" bay picking would normally suggest."""
		damage_bay = make_bay("PICK-DMG-01", bay_type="damage", categories=["Vitrified"])

		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=5, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 5, "damaged_stock": True}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		order_api.advance_order_stage(order["id"], "Picking")

		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		self.assertTrue(task["damagedStock"])
		self.assertEqual(task["suggestedBayId"], damage_bay["id"])

	def test_ensure_pick_tasks_suggests_a_normal_bay_for_an_ordinary_line(self):
		# Same item/category as the damaged-line test above, but no flag -- must NOT
		# be routed to the damage bay just because one happens to exist for this category.
		make_bay("PICK-DMG-02", bay_type="damage", categories=["Vitrified"])
		order = self._make_order_in_picking(qty=5)

		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		self.assertFalse(task["damagedStock"])
		if task["suggestedBayId"]:
			bay_type = frappe.db.get_value("Warehouse", task["suggestedBayId"], "custom_bay_type")
			self.assertNotEqual(bay_type, "damage")

	def _stocked_item(self, stock=0):
		"""An item of this test's own, so what the other tests allocated or ordered on the shared
		one (they all run in one transaction) cannot decide whether the order below is accepted."""
		code = f"PICK-OWN-{next(_OWN_ITEMS)}"
		item = make_item(code, "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		if stock:
			allocation_api.create_allocation(
				item=item, batch_no=f"{code}-B", total_qty=stock, lines=[{"bay": "PICK-A-01", "qty": stock}], supplier=self.supplier
			)
		return item

	def test_patch_task_assigns_picker(self):
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=5))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])

		updated = picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		self.assertEqual(updated["picker"], "Administrator")
		self.assertEqual(updated["status"], "Picked")

	def test_a_task_cannot_be_picked_with_nothing_allocated(self):
		"""Dispatch only looks at "Picked", so a task ticked off with no stock behind it used to
		let the order through. The refusal is on the server, not just a disabled button."""
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=5))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		self.assertEqual(task["allocated"], 0)

		with self.assertRaises(frappe.ValidationError):
			picking_api.patch_task(task["id"], {"status": "Picked"})
		self.assertEqual(picking_api.list_pick_tasks(order["id"])["items"][0]["status"], "Pending")

	def test_a_task_cannot_be_picked_for_more_than_is_in_stock(self):
		"""The staff app sends the allocation together with the status, so "allocated something" alone was met by
		any number typed in: a line of an item with no boxes at all was ticked picked and only the delivery note
		finally refused it. The boxes have to exist when the task becomes Picked."""
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=0))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]

		with self.assertRaises(frappe.ValidationError):
			picking_api.patch_task(task["id"], {"status": "Picked", "allocated": 5})
		self.assertEqual(picking_api.list_pick_tasks(order["id"])["items"][0]["status"], "Pending")

	def test_the_suggested_bay_is_the_one_holding_the_stock(self):
		"""suggest_bays answers where new stock of a category would go, so an item sitting in one bay was
		suggested a different, empty one."""
		make_bay("PICK-A-00", categories=["Vitrified"])  # sorts first and is empty
		item = self._stocked_item(stock=5)  # lands in PICK-A-01
		order = self._make_order_in_picking(qty=3, item=item)

		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		self.assertEqual(task["suggestedBayId"], frappe.db.get_value("Warehouse", {"custom_bay_code": "PICK-A-01"}))

	def test_a_task_cannot_be_given_more_than_the_order_asked_for_or_less_than_nothing(self):
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=5))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]

		with self.assertRaises(frappe.ValidationError):
			picking_api.patch_task(task["id"], {"allocated": 6})
		with self.assertRaises(frappe.ValidationError):
			picking_api.patch_task(task["id"], {"allocated": -1})
		self.assertEqual(picking_api.patch_task(task["id"], {"allocated": 5})["allocated"], 5)

	def test_the_desk_form_is_held_to_the_same_rules(self):
		"""The Desk saves a Pick Task directly, not through patch_task, so the rule lives on the doctype."""
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=5))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]

		doc = frappe.get_doc("Pick Task", task["id"])
		doc.allocated_qty = 99
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc.allocated_qty = 0
		doc.status = "Picked"
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc = frappe.get_doc("Pick Task", task["id"])
		doc.allocated_qty = 5
		doc.status = "Picked"
		doc.save()  # allocated, so picking it is fine
		self.assertEqual(frappe.db.get_value("Pick Task", task["id"], "status"), "Picked")

	def test_a_picked_task_cannot_be_emptied_afterwards(self):
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=5))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		picking_api.patch_task(task["id"], {"status": "Picked"})

		with self.assertRaises(frappe.ValidationError):
			picking_api.patch_task(task["id"], {"allocated": 0})

	def test_a_pick_records_whether_the_box_was_scanned(self):
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=10))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		self.assertFalse(task["scanned"])

		by_hand = picking_api.patch_task(task["id"], {"status": "Picked"})
		self.assertFalse(by_hand["scanned"])
		scanned = picking_api.patch_task(task["id"], {"status": "Picked", "scanned": True})
		self.assertTrue(scanned["scanned"])
		self.assertTrue(picking_api.list_pick_tasks(order["id"], status="Picked")["items"][0]["scanned"])

	def test_asking_for_a_status_gives_only_that_status_newest_first_with_a_time(self):
		order = self._make_order_in_picking(qty=5, item=self._stocked_item(stock=5))
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
		picking_api.auto_allocate(task["id"])
		self.assertEqual(picking_api.list_pick_tasks(order["id"], status="Picked")["items"], [])

		picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		done = picking_api.list_pick_tasks(order["id"], status="Picked")
		self.assertEqual([t["id"] for t in done["items"]], [task["id"]])
		self.assertEqual(done["total"], 1)
		self.assertTrue(done["items"][0]["updatedAt"])  # when it was picked, for the Scan page's history
		# the plain list still gives every status, oldest first, as before
		self.assertEqual(len(picking_api.list_pick_tasks(order["id"])["items"]), 1)

	def test_write_requires_warehouse_or_management_role(self):
		order = self._make_order_in_picking(qty=5)
		task = picking_api.list_pick_tasks(order["id"])["items"][0]

		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			picking_api.auto_allocate(task["id"])

	def test_pending_first_lists_work_to_do_before_finished_picks_and_pages_across_both(self):
		item = self._stocked_item(stock=30)
		orders = [self._make_order_in_picking(qty=5, item=item) for _ in range(3)]
		first = picking_api.list_pick_tasks(orders[0]["id"])["items"][0]["id"]
		picking_api.auto_allocate(first)
		picking_api.patch_task(first, {"status": "Picked"})

		plain = [t["id"] for t in picking_api.list_pick_tasks(search=item, limit=10)["items"]]
		self.assertEqual(plain[0], first, "the default order is still oldest first")

		ordered = [t["id"] for t in picking_api.list_pick_tasks(search=item, limit=10, pending_first=True)["items"]]
		self.assertEqual(ordered[-1], first)
		self.assertEqual(sorted(ordered), sorted(plain))

		paged = []
		for offset in range(3):
			page = picking_api.list_pick_tasks(search=item, limit=1, offset=offset, pending_first=True)["items"]
			paged += [t["id"] for t in page]
		self.assertEqual(paged, ordered)

	def test_list_pick_tasks_is_paginated(self):
		items = []
		for i in range(3):
			item = make_item(f"PICK-PAGE-ITEM-{i}", "Vitrified")
			pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
			pricing_api.approve_price(item=item, final_price=360, reason="Launch")
			items.append(item)

		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=items[0], qty=5, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": 5} for item in items],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		order_api.advance_order_stage(order["id"], "Picking")

		page = picking_api.list_pick_tasks(order["id"], limit=2, offset=0)
		self.assertEqual(page["total"], 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)

		next_page = picking_api.list_pick_tasks(order["id"], limit=2, offset=2)
		self.assertEqual(len(next_page["items"]), 1)
