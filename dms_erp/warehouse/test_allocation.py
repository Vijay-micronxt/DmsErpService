import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api
from dms_erp.warehouse import allocation_api, inward_api, stock_api
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_item, make_supplier
from dms_erp.warehouse.setup import setup_warehouse


class TestAllocation(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		cls.item = make_item("ALLOC-TEST-ITEM", "Vitrified")
		cls.supplier = make_supplier("Allocation Test Supplier")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 400, 25, "2026-08-01")
		cls.bay_a = make_bay("ALLOC-A-01", categories=["Vitrified"])
		cls.bay_b = make_bay("ALLOC-A-02", categories=["Vitrified"])

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_receiving_needs_a_weight_per_box_only_when_the_setting_is_on(self):
		item = make_item("ALLOC-WEIGHT-ITEM", "Vitrified")  # no standard weight on the item
		pricing_api.ensure_price_record(item, self.supplier, 300, 25, "2026-08-01")
		# A damage bay, so it never turns up in the main-bay suggestions the other tests in this class read.
		make_bay("ALLOC-W-01", bay_type="damage", categories=["Vitrified"])
		lines = [{"bay": "ALLOC-W-01", "qty": 4}]

		def receive(batch, **extra):
			return allocation_api.create_allocation(
				item=item, batch_no=batch, total_qty=4, lines=lines, supplier=self.supplier, **extra
			)

		frappe.db.set_single_value("DMS Warehouse Settings", "require_batch_weight", 1)
		with self.assertRaises(frappe.ValidationError) as ctx:
			receive("ALLOC-WEIGHT-1")
		self.assertIn(item, str(ctx.exception))
		# A weight typed at receiving satisfies it.
		self.assertTrue(receive("ALLOC-WEIGHT-2", weight_per_box_kg=21.5)["id"])

		frappe.db.set_single_value("DMS Warehouse Settings", "require_batch_weight", 0)
		self.assertTrue(receive("ALLOC-WEIGHT-3")["id"])

	def test_one_truck_with_several_items_is_received_on_one_slip(self):
		second = make_item("ALLOC-MULTI-ITEM", "Vitrified")
		pricing_api.ensure_price_record(second, self.supplier, 300, 25, "2026-08-01")
		truck = inward_api.add_truck(
			supplier=self.supplier, items=[{"item": self.item, "boxes": 10}, {"item": second, "boxes": 6}]
		)
		self.assertEqual((truck["boxes"], len(truck["items"]), truck["item"]), (16, 2, None))

		# Leaving an item off would silently lose it, so it has to be listed, even if only as short.
		first = {"item": self.item, "batch_no": "ALLOC-MULTI-1", "lines": [{"bay": "ALLOC-A-01", "qty": 10}]}
		with self.assertRaises(frappe.ValidationError):
			allocation_api.create_allocation(inward_truck=truck["id"], items=[first])

		slip = allocation_api.create_allocation(
			inward_truck=truck["id"],
			items=[
				first,
				{
					"item": second,
					"batch_no": "ALLOC-MULTI-2",
					"shortage_qty": 2,
					"lines": [{"bay": "ALLOC-A-02", "qty": 4}],
				},
			],
			responsibility="Factory",
		)

		self.assertEqual(
			{row["itemCode"]: (row["qty"], row["shortageQty"]) for row in slip["items"]},
			{self.item: (10, 0), second: (4, 2)},
		)
		self.assertIsNone(slip["itemCode"])
		self.assertTrue(slip["claim"])
		self.assertEqual(frappe.db.count("Purchase Receipt Item", {"parent": slip["purchaseReceipt"]}), 2)
		self.assertEqual(len(allocation_api.get_box_sticker_data(slip["id"])), 2)

	def test_inward_truck_refuses_another_suppliers_order(self):
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=5, supplier=self.supplier, expected_ready_date=add_days(today(), 10)
		)
		with self.assertRaises(frappe.ValidationError):
			inward_api.add_truck(
				supplier=make_supplier("Allocation Other Supplier"),
				items=[{"item": self.item, "boxes": 5, "purchase_order": po["id"]}],
			)

	def test_create_allocation_splits_across_bays_and_posts_receipt(self):
		result = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-1",
			total_qty=100,
			lines=[{"bay": "ALLOC-A-01", "qty": 60}, {"bay": "ALLOC-A-02", "qty": 40}],
			supplier=self.supplier,
		)

		self.assertEqual(result["status"], "Confirmed")
		self.assertTrue(result["purchaseReceipt"])
		self.assertTrue(frappe.db.get_value("Purchase Receipt", result["purchaseReceipt"], "docstatus") == 1)

		stock = stock_api.list_stock(item=self.item)
		by_bay = {row["bayId"]: row["boxes"] for row in stock if row["batchNumber"] == "ALLOC-BATCH-1"}
		bay_a_name = frappe.db.get_value("Warehouse", {"custom_bay_code": "ALLOC-A-01"}, "name")
		bay_b_name = frappe.db.get_value("Warehouse", {"custom_bay_code": "ALLOC-A-02"}, "name")
		self.assertEqual(by_bay[bay_a_name], 60)
		self.assertEqual(by_bay[bay_b_name], 40)

	def test_create_allocation_defaults_batch_weight_to_the_items_standard_weight(self):
		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 28)

		result = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-WEIGHT-DEFAULT",
			total_qty=50,
			lines=[{"bay": "ALLOC-A-01", "qty": 50}],
			supplier=self.supplier,
		)

		self.assertEqual(result["weightPerBoxKg"], 28)
		self.assertEqual(result["totalWeightKg"], 1400)
		self.assertEqual(frappe.db.get_value("Batch", "ALLOC-BATCH-WEIGHT-DEFAULT", "custom_batch_weight_kg"), 28)

	def test_create_allocation_carries_the_items_pieces_sqft_and_sqm(self):
		frappe.db.set_value("Item", self.item, "custom_pieces_per_box", 4)
		frappe.db.set_value("Item", self.item, "custom_sqft_per_box", 15.5)

		result = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-PIECES-SQFT",
			total_qty=50,
			lines=[{"bay": "ALLOC-A-01", "qty": 50}],
			supplier=self.supplier,
		)

		self.assertEqual(result["piecesPerBox"], 4)
		self.assertEqual(result["totalPieces"], 200)
		self.assertEqual(result["sqftPerBox"], 15.5)
		self.assertEqual(result["totalSqft"], 775)
		self.assertAlmostEqual(result["sqmPerBox"], 1.44, places=2)
		self.assertAlmostEqual(result["totalSqm"], 72, places=2)

		stock = stock_api.list_stock(item=self.item)
		lot = next(row for row in stock if row["batchNumber"] == "ALLOC-BATCH-PIECES-SQFT")
		self.assertEqual(lot["piecesPerBox"], 4)
		self.assertEqual(lot["totalPieces"], 200)
		self.assertEqual(lot["sqftPerBox"], 15.5)
		self.assertEqual(lot["totalSqft"], 775)
		self.assertAlmostEqual(lot["sqmPerBox"], 1.44, places=2)
		self.assertAlmostEqual(lot["totalSqm"], 72, places=2)

	def test_create_allocation_accepts_an_explicit_batch_weight_override(self):
		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 28)

		result = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-WEIGHT-OVERRIDE",
			total_qty=50,
			lines=[{"bay": "ALLOC-A-01", "qty": 50}],
			supplier=self.supplier,
			weight_per_box_kg=31.5,
		)

		self.assertEqual(result["weightPerBoxKg"], 31.5)

	def test_get_box_sticker_data_includes_the_brd_c64_fields(self):
		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 28)
		frappe.db.set_value("Item", self.item, "custom_size", "600x600mm")
		allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-STICKER",
			total_qty=50,
			lines=[{"bay": "ALLOC-A-01", "qty": 50}],
			supplier=self.supplier,
		)

		rows = allocation_api.get_box_sticker_data(
			frappe.get_all("Bay Allocation Line", filters={"batch_no": "ALLOC-BATCH-STICKER"}, pluck="parent")[0]
		)
		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual(row["itemCode"], self.item)
		self.assertEqual(row["size"], "600x600mm")
		self.assertEqual(row["batchNumber"], "ALLOC-BATCH-STICKER")
		self.assertEqual(row["weightPerBoxKg"], 28)
		self.assertIn("qrCode", row)

	def test_print_box_stickers_yields_one_entry_per_physical_box(self):
		allocation = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-STICKER-PRINT",
			total_qty=10,
			lines=[{"bay": "ALLOC-A-01", "qty": 10}],
			supplier=self.supplier,
		)

		result = allocation_api.print_box_stickers(allocation["id"], copies_per_box=2)
		self.assertEqual(result["count"], 20)  # 10 boxes x 2 copies
		self.assertEqual(len(result["stickers"]), 20)

	def test_print_box_stickers_rejects_zero_copies(self):
		allocation = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-STICKER-ZERO",
			total_qty=5,
			lines=[{"bay": "ALLOC-A-01", "qty": 5}],
			supplier=self.supplier,
		)
		with self.assertRaises(frappe.ValidationError):
			allocation_api.print_box_stickers(allocation["id"], copies_per_box=0)

	def test_render_box_stickers_html_yields_one_card_per_physical_box(self):
		allocation = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-STICKER-HTML",
			total_qty=3,
			lines=[{"bay": "ALLOC-A-01", "qty": 3}],
			supplier=self.supplier,
		)

		html = allocation_api.render_box_stickers_html(allocation["id"], copies_per_box=2)
		self.assertEqual(html.count('class="sticker"'), 6)  # 3 boxes x 2 copies
		self.assertIn(self.item, html)
		self.assertIn("ALLOC-BATCH-STICKER-HTML", html)
		self.assertIn("data:image/png;base64,", html)

	def test_render_box_stickers_html_escapes_item_name(self):
		frappe.db.set_value("Item", self.item, "item_name", "Statuario <script>alert(1)</script>")
		allocation = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-STICKER-ESCAPE",
			total_qty=1,
			lines=[{"bay": "ALLOC-A-01", "qty": 1}],
			supplier=self.supplier,
		)

		html = allocation_api.render_box_stickers_html(allocation["id"])
		self.assertNotIn("<script>", html)
		self.assertIn("&lt;script&gt;", html)

	def test_render_box_stickers_html_requires_allocate_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			allocation_api.render_box_stickers_html("ALLOC-BATCH-STICKER-HTML")

	def test_create_allocation_rejects_mismatched_line_total(self):
		with self.assertRaises(frappe.ValidationError):
			allocation_api.create_allocation(
				item=self.item,
				batch_no="ALLOC-BATCH-2",
				total_qty=100,
				lines=[{"bay": "ALLOC-A-01", "qty": 60}],
				supplier=self.supplier,
			)

	def test_create_allocation_rejects_over_capacity_line(self):
		with self.assertRaises(frappe.ValidationError):
			allocation_api.create_allocation(
				item=self.item,
				batch_no="ALLOC-BATCH-3",
				total_qty=5000,
				lines=[{"bay": "ALLOC-A-01", "qty": 5000}],
				supplier=self.supplier,
			)

	def test_suggest_bays_prefers_matching_category_and_free_capacity(self):
		suggestions = stock_api.suggest_bays(category="Vitrified", qty=50)
		codes = [s["bay"]["code"] for s in suggestions["main"]]
		self.assertIn("ALLOC-A-01", codes)

	def test_top_batches_ranks_by_total_qty_across_bays(self):
		item = make_item("ALLOC-TOP-BATCH-ITEM", "Vitrified")
		allocation_api.create_allocation(
			item=item, batch_no="TOP-BATCH-SMALL", total_qty=10, lines=[{"bay": "ALLOC-A-01", "qty": 10}], supplier=self.supplier
		)
		allocation_api.create_allocation(
			item=item,
			batch_no="TOP-BATCH-BIG",
			total_qty=90,
			lines=[{"bay": "ALLOC-A-01", "qty": 60}, {"bay": "ALLOC-A-02", "qty": 30}],
			supplier=self.supplier,
		)

		top = stock_api.top_batches(item, n=3)
		self.assertEqual([b["batchNumber"] for b in top], ["TOP-BATCH-BIG", "TOP-BATCH-SMALL"])
		self.assertEqual(top[0]["boxes"], 90)  # summed across both bays it's split over

	def test_top_batches_respects_n(self):
		item = make_item("ALLOC-TOP-BATCH-N-ITEM", "Vitrified")
		for i, qty in enumerate((10, 20, 30, 40)):
			allocation_api.create_allocation(
				item=item, batch_no=f"TOP-BATCH-N-{i}", total_qty=qty, lines=[{"bay": "ALLOC-A-01", "qty": qty}], supplier=self.supplier
			)

		top = stock_api.top_batches(item, n=2)
		self.assertEqual(len(top), 2)
		self.assertEqual([b["boxes"] for b in top], [40, 30])

	def test_suggest_batch_combination_returns_a_single_batch_when_it_suffices(self):
		item = make_item("ALLOC-COMBO-SINGLE-ITEM", "Vitrified")
		allocation_api.create_allocation(
			item=item, batch_no="COMBO-BIG", total_qty=100, lines=[{"bay": "ALLOC-A-01", "qty": 100}], supplier=self.supplier
		)
		allocation_api.create_allocation(
			item=item, batch_no="COMBO-SMALL", total_qty=10, lines=[{"bay": "ALLOC-A-02", "qty": 10}], supplier=self.supplier
		)

		result = stock_api.suggest_batch_combination(item, required_qty=80)
		self.assertTrue(result["sufficient"])
		self.assertEqual(len(result["batches"]), 1)
		self.assertEqual(result["batches"][0]["batchNumber"], "COMBO-BIG")
		self.assertEqual(result["totalBoxes"], 100)

	def test_suggest_batch_combination_combines_largest_batches_first(self):
		item = make_item("ALLOC-COMBO-MULTI-ITEM", "Vitrified")
		for name, qty in [("COMBO-A", 40), ("COMBO-B", 30), ("COMBO-C", 20), ("COMBO-D", 5)]:
			allocation_api.create_allocation(
				item=item, batch_no=name, total_qty=qty, lines=[{"bay": "ALLOC-A-01", "qty": qty}], supplier=self.supplier
			)

		# No single batch covers 60; the two largest (40 + 30) do.
		result = stock_api.suggest_batch_combination(item, required_qty=60)
		self.assertTrue(result["sufficient"])
		self.assertEqual([b["batchNumber"] for b in result["batches"]], ["COMBO-A", "COMBO-B"])
		self.assertEqual(result["totalBoxes"], 70)

	def test_suggest_batch_combination_flags_insufficient_when_even_top_3_fall_short(self):
		item = make_item("ALLOC-COMBO-SHORT-ITEM", "Vitrified")
		for name, qty in [("SHORT-A", 10), ("SHORT-B", 8), ("SHORT-C", 5), ("SHORT-D", 3)]:
			allocation_api.create_allocation(
				item=item, batch_no=name, total_qty=qty, lines=[{"bay": "ALLOC-A-01", "qty": qty}], supplier=self.supplier
			)

		result = stock_api.suggest_batch_combination(item, required_qty=100)
		self.assertFalse(result["sufficient"])
		self.assertEqual(len(result["batches"]), 3)  # capped at 3 even though a 4th batch exists
		self.assertEqual(result["totalBoxes"], 23)  # 10 + 8 + 5, the top 3 only

	def test_allocation_lifecycle_with_inward_truck(self):
		truck = inward_api.add_truck(supplier=self.supplier, item=self.item, boxes=20, lr_number="LR-ALLOC-1")
		self.assertEqual(truck["status"], "Scheduled")

		inward_api.advance_truck(truck["id"], "Unloading")

		alloc = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-4",
			total_qty=20,
			lines=[{"bay": "ALLOC-A-01", "qty": 20}],
			inward_truck=truck["id"],
		)
		self.assertEqual(alloc["inwardTruck"], truck["id"])

		printed = allocation_api.mark_allocation_printed(alloc["id"])
		self.assertEqual(printed["status"], "Printed")

		placed = allocation_api.confirm_putaway(alloc["id"])
		self.assertEqual(placed["status"], "Placed")

		trucks = {t["id"]: t for t in inward_api.list_all_trucks()}
		self.assertEqual(trucks[truck["id"]]["status"], "Put-away")

	def test_resolve_scan_bay_code(self):
		result = allocation_api.resolve_scan("ALLOC-A-01")
		self.assertTrue(result["ok"])
		self.assertEqual(result["kind"], "bay")

	def test_list_allocations_and_get_allocation(self):
		created = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-5",
			total_qty=15,
			lines=[{"bay": "ALLOC-A-01", "qty": 15}],
			supplier=self.supplier,
		)

		fetched = allocation_api.get_allocation(created["id"])
		# Compared as sent over the wire: one side holds datetimes, the other their text.
		self.assertEqual(frappe.as_json(fetched), frappe.as_json(created))

		listed = allocation_api.list_allocations(item=self.item)
		self.assertIn(created["id"], [a["id"] for a in listed["items"]])

		by_status = allocation_api.list_allocations(status="Confirmed")
		self.assertIn(created["id"], [a["id"] for a in by_status["items"]])

	def test_list_allocations_is_paginated(self):
		item = make_item("ALLOC-PAGE-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 400, 25, "2026-08-01")
		for batch in ("ALLOC-PAGE-BATCH-1", "ALLOC-PAGE-BATCH-2", "ALLOC-PAGE-BATCH-3"):
			allocation_api.create_allocation(
				item=item, batch_no=batch, total_qty=10, lines=[{"bay": "ALLOC-A-01", "qty": 10}], supplier=self.supplier
			)

		page = allocation_api.list_allocations(item=item, limit=2, offset=0)
		self.assertEqual(page["total"], 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)

		next_page = allocation_api.list_allocations(item=item, limit=2, offset=2)
		self.assertEqual(len(next_page["items"]), 1)

	def test_lot_qr_rows_one_per_bay_split_and_resolves_via_scan(self):
		alloc = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BATCH-6",
			total_qty=100,
			lines=[{"bay": "ALLOC-A-01", "qty": 60}, {"bay": "ALLOC-A-02", "qty": 40}],
			supplier=self.supplier,
		)

		codes = allocation_api._lot_qr_rows(alloc["id"])
		self.assertEqual(len(codes), 2)
		by_bay_code = {c["bayCode"]: c for c in codes}
		self.assertIn("ALLOC-A-01", by_bay_code)
		self.assertIn("ALLOC-A-02", by_bay_code)

		for entry in codes:
			self.assertTrue(entry["qrCode"].startswith("data:image/png;base64,"))
			self.assertEqual(entry["payload"], f"PI-ITEM|{self.item}|ALLOC-BATCH-6|{entry['bayCode']}")

			scanned = allocation_api.resolve_scan(entry["payload"])
			self.assertTrue(scanned["ok"])
			self.assertEqual(scanned["kind"], "item")
			self.assertEqual(scanned["lot"]["itemCode"], self.item)
			self.assertEqual(scanned["lot"]["batchNumber"], "ALLOC-BATCH-6")

	def test_create_allocation_records_the_supplier_invoice_on_the_receipt(self):
		# BRD C.4.4 -- "supplier invoice reference" captured at receipt, on the Purchase
		# Receipt itself (where Shortage claims also read it from).
		result = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-INV-B1",
			total_qty=10,
			lines=[{"bay": "ALLOC-A-02", "qty": 10}],
			supplier=self.supplier,
			supplier_invoice_no=" INV-7781 ",
			supplier_invoice_date="2026-10-20",
		)
		self.assertEqual(result["supplierInvoiceNo"], "INV-7781")
		self.assertEqual(str(result["supplierInvoiceDate"]), "2026-10-20")
		self.assertEqual(
			frappe.db.get_value("Purchase Receipt", result["purchaseReceipt"], "custom_supplier_invoice_no"), "INV-7781"
		)

		without = allocation_api.create_allocation(
			item=self.item, batch_no="ALLOC-INV-B2", total_qty=5, lines=[{"bay": "ALLOC-A-02", "qty": 5}], supplier=self.supplier
		)
		self.assertIsNone(without["supplierInvoiceNo"])
		self.assertIsNone(without["supplierInvoiceDate"])

	def test_weight_entered_at_receipt_updates_a_batch_created_earlier_at_inward(self):
		# BRD C.6.1 -- inward creates the batch at the item's standard weight; the actual
		# weight entered at receipt must still land on it.
		from dms_erp.warehouse.utils import ensure_batch

		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 28)
		ensure_batch(self.item, "ALLOC-BW-EXISTING")
		self.assertEqual(frappe.db.get_value("Batch", "ALLOC-BW-EXISTING", "custom_batch_weight_kg"), 28)

		result = allocation_api.create_allocation(
			item=self.item,
			batch_no="ALLOC-BW-EXISTING",
			total_qty=4,
			lines=[{"bay": "ALLOC-A-02", "qty": 4}],
			supplier=self.supplier,
			weight_per_box_kg=30.5,
		)
		self.assertEqual(frappe.db.get_value("Batch", "ALLOC-BW-EXISTING", "custom_batch_weight_kg"), 30.5)
		self.assertEqual(result["weightPerBoxKg"], 30.5)

	def test_suggest_batch_weight_offers_the_last_received_batch(self):
		item = make_item("ALLOC-BW-SUGGEST", "Vitrified")
		frappe.db.set_value("Item", item, "custom_weight_per_box_kg", 20)

		fresh = allocation_api.suggest_batch_weight(item)
		self.assertIsNone(fresh["lastBatch"])
		self.assertEqual(fresh["standardWeightPerBoxKg"], 20)

		for batch, weight in (("ALLOC-BW-S1", 21), ("ALLOC-BW-S2", 22.5)):
			allocation_api.create_allocation(
				item=item, batch_no=batch, total_qty=2, lines=[{"bay": "ALLOC-A-02", "qty": 2}],
				supplier=self.supplier, weight_per_box_kg=weight,
			)
		latest = allocation_api.suggest_batch_weight(item)
		self.assertEqual((latest["lastBatch"], latest["lastBatchWeightPerBoxKg"]), ("ALLOC-BW-S2", 22.5))
		# The batch being received now is skipped, so its own placeholder isn't "suggested" back.
		self.assertEqual(allocation_api.suggest_batch_weight(item, exclude_batch="ALLOC-BW-S2")["lastBatch"], "ALLOC-BW-S1")
