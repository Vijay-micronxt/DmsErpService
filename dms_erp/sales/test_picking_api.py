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

	def _make_order_in_picking(self, qty):
		inquiry = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=qty, source="Phone")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": qty}],
			expected_dispatch=DISPATCH,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			inquiry=inquiry["id"],
		)
		order_api.advance_order_stage(order["id"], "Picking")
		return order

	def test_auto_allocate_reads_real_stock(self):
		allocation_api.create_allocation(
			item=self.item, batch_no="PICK-BATCH-1", total_qty=15, lines=[{"bay": "PICK-A-01", "qty": 15}], supplier=self.supplier
		)
		order = self._make_order_in_picking(qty=25)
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

	def test_patch_task_assigns_picker(self):
		order = self._make_order_in_picking(qty=5)
		task = picking_api.list_pick_tasks(order["id"])["items"][0]

		updated = picking_api.patch_task(task["id"], {"picker": "Administrator", "status": "Picked"})
		self.assertEqual(updated["picker"], "Administrator")
		self.assertEqual(updated["status"], "Picked")

	def test_asking_for_a_status_gives_only_that_status_newest_first_with_a_time(self):
		order = self._make_order_in_picking(qty=5)
		task = picking_api.list_pick_tasks(order["id"])["items"][0]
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
