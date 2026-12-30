import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse import allocation_api, stock_api, transfer_api
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_item, make_supplier
from dms_erp.warehouse.setup import setup_warehouse


class TestTransfer(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		cls.item = make_item("XFER-TEST-ITEM", "Vitrified")
		cls.supplier = make_supplier("Transfer Test Supplier")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 400, 25, "2026-08-01")
		cls.main_bay = make_bay("XFER-MAIN-01", bay_type="main", categories=["Vitrified"])
		cls.buffer_bay = make_bay("XFER-BUF-01", bay_type="buffer", categories=["Vitrified"])

		allocation_api.create_allocation(
			item=cls.item,
			batch_no="XFER-BATCH-1",
			total_qty=100,
			lines=[{"bay": "XFER-MAIN-01", "qty": 100}],
			supplier=cls.supplier,
		)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_transfer_moves_qty_between_bays(self):
		transfer_api.transfer_stock(
			from_bay="XFER-MAIN-01",
			to_bay="XFER-BUF-01",
			item=self.item,
			batch_no="XFER-BATCH-1",
			qty=30,
			transfer_type="Main→Buffer",
			reason="Consolidation",
		)

		stock = stock_api.list_stock(item=self.item)
		by_bay = {row["bayId"]: row["boxes"] for row in stock if row["batchNumber"] == "XFER-BATCH-1"}
		main_name = frappe.db.get_value("Warehouse", {"custom_bay_code": "XFER-MAIN-01"}, "name")
		buf_name = frappe.db.get_value("Warehouse", {"custom_bay_code": "XFER-BUF-01"}, "name")
		self.assertEqual(by_bay[main_name], 70)
		self.assertEqual(by_bay[buf_name], 30)

	def test_transfer_carries_the_items_uom_conversions(self):
		# XFER-BATCH-1 already exists (created in setUpClass, before any weight was
		# set on the item) -- set its own weight directly rather than the item's,
		# same as the batch-overrides-item-standard fallback transfer_api reads.
		frappe.db.set_value("Batch", "XFER-BATCH-1", "custom_batch_weight_kg", 28)
		frappe.db.set_value("Item", self.item, "custom_pieces_per_box", 4)
		frappe.db.set_value("Item", self.item, "custom_sqft_per_box", 15.5)
		result = transfer_api.transfer_stock(
			from_bay="XFER-MAIN-01",
			to_bay="XFER-BUF-01",
			item=self.item,
			batch_no="XFER-BATCH-1",
			qty=10,
			transfer_type="Main→Buffer",
			reason="Consolidation",
		)
		self.assertEqual(result["weightPerBoxKg"], 28)
		self.assertEqual(result["totalWeightKg"], 280)
		self.assertEqual(result["piecesPerBox"], 4)
		self.assertEqual(result["totalPieces"], 40)
		self.assertEqual(result["sqftPerBox"], 15.5)
		self.assertEqual(result["totalSqft"], 155)
		self.assertAlmostEqual(result["sqmPerBox"], 1.44, places=2)
		self.assertAlmostEqual(result["totalSqm"], 14.4, places=2)

	def test_transfer_rejects_insufficient_source_stock(self):
		with self.assertRaises(frappe.ValidationError):
			transfer_api.transfer_stock(
				from_bay="XFER-MAIN-01",
				to_bay="XFER-BUF-01",
				item=self.item,
				batch_no="XFER-BATCH-1",
				qty=99999,
				transfer_type="Main→Buffer",
				reason="Consolidation",
			)

	def test_transfer_into_the_same_bay_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			transfer_api.transfer_stock(
				from_bay="XFER-MAIN-01",
				to_bay="XFER-MAIN-01",
				item=self.item,
				batch_no="XFER-BATCH-1",
				qty=1,
				transfer_type="Main→Buffer",
				reason="Consolidation",
			)

	def test_transfer_refuses_a_bay_reserved_for_another_category(self):
		make_bay("XFER-MAIN-02", bay_type="main", categories=["Marble"])
		with self.assertRaises(frappe.ValidationError) as ctx:
			transfer_api.transfer_stock(
				from_bay="XFER-MAIN-01",
				to_bay="XFER-MAIN-02",
				item=self.item,
				batch_no="XFER-BATCH-1",
				qty=1,
				transfer_type="Main→Buffer",
				reason="Consolidation",
			)
		self.assertIn("reserved for Marble", str(ctx.exception))

	def test_transfer_returns_damage_type_and_claim_ref(self):
		damage_bay = make_bay("XFER-DMG-01", bay_type="damage", categories=["Vitrified"])
		result = transfer_api.transfer_stock(
			from_bay="XFER-MAIN-01",
			to_bay="XFER-DMG-01",
			item=self.item,
			batch_no="XFER-BATCH-1",
			qty=10,
			transfer_type="Damage→Insurance Claim",
			reason="Insurance Claim",
			damage_type="Broken",
		)
		self.assertEqual(result["damageType"], "Broken")
		self.assertIsNone(result["claimRef"])

	def test_transfer_requires_warehouse_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			transfer_api.transfer_stock(
				from_bay="XFER-MAIN-01",
				to_bay="XFER-BUF-01",
				item=self.item,
				batch_no="XFER-BATCH-1",
				qty=1,
				transfer_type="Main→Buffer",
				reason="Consolidation",
			)

	def test_list_transfers_is_paginated(self):
		before = transfer_api.list_transfers()
		baseline_total = before["total"]

		for _ in range(3):
			transfer_api.transfer_stock(
				from_bay="XFER-MAIN-01",
				to_bay="XFER-BUF-01",
				item=self.item,
				batch_no="XFER-BATCH-1",
				qty=1,
				transfer_type="Main→Buffer",
				reason="Consolidation",
			)

		page = transfer_api.list_transfers(limit=2, offset=0)
		self.assertEqual(page["total"], baseline_total + 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)

		all_transfers = transfer_api.list_all_transfers()
		self.assertEqual(len(all_transfers), baseline_total + 3)

	def test_list_transfers_filters_by_type_reason_mover_and_bays(self):
		made = transfer_api.transfer_stock(
			from_bay="XFER-MAIN-01",
			to_bay="XFER-BUF-01",
			item=self.item,
			batch_no="XFER-BATCH-1",
			qty=1,
			transfer_type="Main→Buffer",
			reason="Consolidation",
		)

		def ids(**kwargs):
			return [row["id"] for row in transfer_api.list_transfers(limit=100, **kwargs)["items"]]

		self.assertIn(made["id"], ids(transfer_type="Main→Buffer", reason="Consolidation"))
		self.assertIn(made["id"], ids(from_bay="XFER-MAIN-01", to_bay="XFER-BUF-01"))
		self.assertIn(made["id"], ids(moved_by=frappe.session.user))
		# Each filter narrows on its own, and the bays are not interchangeable.
		self.assertNotIn(made["id"], ids(transfer_type="Buffer→Main"))
		self.assertNotIn(made["id"], ids(reason="Damage Identified"))
		self.assertNotIn(made["id"], ids(from_bay="XFER-BUF-01"))
		self.assertNotIn(made["id"], ids(to_bay="XFER-MAIN-01"))
		# A bay and a search together must both hold.
		self.assertIn(made["id"], ids(from_bay="XFER-MAIN-01", search=self.item))
		self.assertNotIn(made["id"], ids(from_bay="XFER-BUF-01", search=self.item))

	def test_list_transfers_searches_by_item_and_filters_by_date(self):
		made = transfer_api.transfer_stock(
			from_bay="XFER-MAIN-01",
			to_bay="XFER-BUF-01",
			item=self.item,
			batch_no="XFER-BATCH-1",
			qty=1,
			transfer_type="Main→Buffer",
			reason="Consolidation",
		)

		by_item = transfer_api.list_transfers(search=self.item, limit=100)
		self.assertIn(made["id"], [row["id"] for row in by_item["items"]])
		self.assertEqual(transfer_api.list_transfers(search="no-such-text-zzq")["total"], 0)
		self.assertEqual(transfer_api.list_transfers(from_date=add_days(today(), 1))["total"], 0)

		allocations = allocation_api.list_allocations(search=self.item, limit=100)
		self.assertGreaterEqual(allocations["total"], 1)
		self.assertEqual({row["itemCode"] for row in allocations["items"]}, {self.item})

