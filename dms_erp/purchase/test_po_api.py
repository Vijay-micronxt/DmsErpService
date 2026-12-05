import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp import document_api
from dms_erp.catalog import series_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.sales import order_api
from dms_erp.warehouse.inward_api import add_truck
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)

# Relative to today: a fixed date rotted into the past, and ERPNext then refuses the PO
# ("Reqd by Date cannot be before Transaction Date").
READY_BY = str(add_days(today(), 30))


class TestPoApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_purchase()
		setup_pricing()
		cls.item = make_item("PO-TEST-ITEM", "Vitrified")
		cls.supplier = make_supplier("PO Test Supplier")
		cls.dealer = make_dealer("PO Test Dealer")
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)

	def tearDown(self):
		frappe.set_user("Administrator")

	def _submitted_sales_order(self):
		"""A real submitted Sales Order to drop-ship against -- create_purchase_order's
		drop_ship_sales_order validation has no item/qty cross-check (house convention,
		same as vendor_enquiry/reorder_plan), so any priced item works."""
		item = make_item("PO-DROPSHIP-SO-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		return order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": 5}],
			expected_dispatch=READY_BY,
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)

	def test_create_purchase_order_is_submitted_with_one_line(self):
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=1000, supplier=self.supplier, expected_ready_date=READY_BY, remarks="Launch batch"
		)
		self.assertEqual(len(po["lines"]), 1)
		self.assertEqual(po["lines"][0]["orderedQty"], 1000)
		self.assertEqual(po["lines"][0]["readyQty"], 0)
		self.assertEqual(frappe.db.get_value("Purchase Order", po["id"], "docstatus"), 1)

	def test_purchase_order_line_carries_the_items_weight(self):
		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 28)
		po = po_api.create_purchase_order(item=self.item, ordered_qty=1000, supplier=self.supplier, expected_ready_date=READY_BY)
		self.assertEqual(po["lines"][0]["weightPerBoxKg"], 28)
		self.assertEqual(po["lines"][0]["totalWeightKg"], 28000)

	def test_purchase_order_line_carries_the_items_pieces_and_sqft(self):
		frappe.db.set_value("Item", self.item, "custom_pieces_per_box", 4)
		frappe.db.set_value("Item", self.item, "custom_sqft_per_box", 15.5)
		po = po_api.create_purchase_order(item=self.item, ordered_qty=1000, supplier=self.supplier, expected_ready_date=READY_BY)
		self.assertEqual(po["lines"][0]["piecesPerBox"], 4)
		self.assertEqual(po["lines"][0]["totalPieces"], 4000)
		self.assertEqual(po["lines"][0]["sqftPerBox"], 15.5)
		self.assertEqual(po["lines"][0]["totalSqft"], 15500)
		self.assertAlmostEqual(po["lines"][0]["sqmPerBox"], 1.44, places=2)
		self.assertAlmostEqual(po["lines"][0]["totalSqm"], 1440, places=2)

	def test_set_line_ready_refuses_more_than_ordered(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=500, supplier=self.supplier, expected_ready_date=READY_BY)
		line_id = po["lines"][0]["id"]

		updated = po_api.set_line_ready(po["id"], line_id, 500)
		self.assertEqual(updated["readyQty"], 500)  # exactly the ordered qty is fine

		# a typo of 2000 for 200 used to be cut to the ordered qty with nothing said; now it is refused and the
		# saved number is left as it was
		with self.assertRaises(frappe.ValidationError):
			po_api.set_line_ready(po["id"], line_id, 9999)
		self.assertEqual(frappe.db.get_value("Purchase Order Item", line_id, "custom_ready_qty"), 500)

		updated = po_api.set_line_ready(po["id"], line_id, -10)
		self.assertEqual(updated["readyQty"], 0)

	def _user_with_role(self, email, role):
		frappe.set_user("Administrator")
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": role, "send_welcome_email": 0, "roles": [{"role": role}]}
		).insert(ignore_permissions=True)
		return email

	def _ready_alerts(self, user, po_name):
		return frappe.get_all(
			"Notification Log",
			filters={"for_user": user, "document_type": "Purchase Order", "document_name": po_name, "subject": ["like", "%boxes ready%"]},
			pluck="subject",
		)

	def test_saving_a_ready_qty_tells_purchase_and_warehouse_but_not_others(self):
		warehouse = self._user_with_role("ready-warehouse@example.com", "DMS Warehouse")
		purchase = self._user_with_role("ready-purchase@example.com", "DMS Purchase")
		sales = self._user_with_role("ready-sales@example.com", "DMS Sales")
		po = po_api.create_purchase_order(item=self.item, ordered_qty=500, supplier=self.supplier, expected_ready_date=READY_BY)
		line_id = po["lines"][0]["id"]

		po_api.set_line_ready(po["id"], line_id, 120)

		for user in (warehouse, purchase):
			alerts = self._ready_alerts(user, po["id"])
			self.assertEqual(len(alerts), 1, user)
			self.assertIn(po["id"], alerts[0])
			self.assertIn("120 boxes ready", alerts[0])
			self.assertIn(self.supplier, alerts[0])
		self.assertEqual(self._ready_alerts(sales, po["id"]), [])
		# whoever typed it does not tell themselves
		self.assertEqual(self._ready_alerts("Administrator", po["id"]), [])

	def test_a_ready_qty_save_that_changes_nothing_or_clears_it_tells_nobody(self):
		warehouse = self._user_with_role("ready-warehouse2@example.com", "DMS Warehouse")
		po = po_api.create_purchase_order(item=self.item, ordered_qty=500, supplier=self.supplier, expected_ready_date=READY_BY)
		line_id = po["lines"][0]["id"]

		po_api.set_line_ready(po["id"], line_id, 100)
		po_api.set_line_ready(po["id"], line_id, 100)  # same number again
		self.assertEqual(len(self._ready_alerts(warehouse, po["id"])), 1)
		po_api.set_line_ready(po["id"], line_id, 0)  # cleared: nothing is ready
		self.assertEqual(len(self._ready_alerts(warehouse, po["id"])), 1)
		po_api.set_line_ready(po["id"], line_id, 250)  # a new, different amount is news again
		self.assertEqual(len(self._ready_alerts(warehouse, po["id"])), 2)

	def test_line_progress_reflects_linked_trucks(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=1000, supplier=self.supplier, expected_ready_date=READY_BY)
		line_id = po["lines"][0]["id"]

		progress = po_api.line_progress(line_id)
		self.assertEqual(progress["status"], "Awaiting readiness")

		po_api.set_line_ready(po["id"], line_id, 600)
		progress = po_api.line_progress(line_id)
		self.assertEqual(progress["status"], "Ready to plan")

		add_truck(supplier=self.supplier, item=self.item, boxes=300, purchase_order=po["id"], purchase_order_item=line_id)
		progress = po_api.line_progress(line_id)
		self.assertEqual(progress["plannedQty"], 300)
		self.assertEqual(progress["status"], "Partially planned")
		self.assertEqual(progress["remainingToPlan"], 300)

	def test_create_purchase_order_falls_back_to_the_items_default_supplier(self):
		item = make_item("PO-DEFAULT-SUPPLIER-ITEM", "Vitrified")
		frappe.db.set_value("Item", item, "custom_default_supplier", self.supplier)

		po = po_api.create_purchase_order(item=item, ordered_qty=100, expected_ready_date=READY_BY)
		self.assertEqual(po["supplier"], self.supplier)

	def test_create_purchase_order_falls_back_to_the_series_supplier(self):
		item = make_item("PO-SERIES-SUPPLIER-ITEM", "Vitrified")
		series = series_api.create_series(series_name="PO Test Series", supplier=self.supplier)
		frappe.db.set_value("Item", item, "custom_series_ref", series["id"])

		po = po_api.create_purchase_order(item=item, ordered_qty=100, expected_ready_date=READY_BY)
		self.assertEqual(po["supplier"], self.supplier)

	def test_create_purchase_order_explicit_supplier_wins_over_the_default(self):
		item = make_item("PO-EXPLICIT-SUPPLIER-ITEM", "Vitrified")
		frappe.db.set_value("Item", item, "custom_default_supplier", self.supplier)
		other_supplier = make_supplier("PO Other Explicit Supplier")

		po = po_api.create_purchase_order(item=item, ordered_qty=100, supplier=other_supplier, expected_ready_date=READY_BY)
		self.assertEqual(po["supplier"], other_supplier)

	def test_create_purchase_order_requires_a_supplier_when_none_can_be_resolved(self):
		item = make_item("PO-NO-SUPPLIER-ITEM", "Vitrified")
		with self.assertRaises(frappe.ValidationError):
			po_api.create_purchase_order(item=item, ordered_qty=100, expected_ready_date=READY_BY)

	def test_write_requires_purchase_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			po_api.create_purchase_order(item=self.item, ordered_qty=100, supplier=self.supplier, expected_ready_date=READY_BY)

	def test_source_inquiry_is_optional_and_defaults_to_none(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=100, supplier=self.supplier, expected_ready_date=READY_BY)
		self.assertIsNone(po["sourceInquiry"])

	def test_list_purchase_orders_filters_by_supplier(self):
		other = make_supplier("PO Filter Other Supplier")
		po = po_api.create_purchase_order(item=self.item, ordered_qty=100, supplier=other, expected_ready_date=READY_BY)
		po_api.create_purchase_order(item=self.item, ordered_qty=100, supplier=self.supplier, expected_ready_date=READY_BY)

		res = po_api.list_purchase_orders(supplier=other, limit=100)
		self.assertIn(po["id"], [row["id"] for row in res["items"]])
		self.assertEqual({row["supplier"] for row in res["items"]}, {other})

	def test_list_purchase_orders_is_paginated(self):
		before = po_api.list_purchase_orders()
		baseline_total = before["total"]

		for _ in range(3):
			po_api.create_purchase_order(item=self.item, ordered_qty=100, supplier=self.supplier, expected_ready_date=READY_BY)

		page = po_api.list_purchase_orders(limit=2, offset=0)
		self.assertEqual(page["total"], baseline_total + 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)

	def test_po_sticker_data_has_no_bay_or_batch_yet(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=3, supplier=self.supplier, expected_ready_date=READY_BY)
		rows = po_api.get_po_sticker_data(po["id"])
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["itemCode"], self.item)
		self.assertEqual(rows[0]["qty"], 3)
		self.assertEqual(rows[0]["purchaseOrder"], po["id"])
		self.assertEqual(rows[0]["supplier"], self.supplier)
		self.assertIsNone(rows[0]["bayCode"])
		self.assertIsNone(rows[0]["batchNumber"])

	def test_print_po_stickers_yields_one_entry_per_physical_box(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=5, supplier=self.supplier, expected_ready_date=READY_BY)
		payload = po_api.print_po_stickers(po["id"], copies_per_box=2)
		self.assertEqual(payload["count"], 10)
		self.assertEqual(len(payload["stickers"]), 10)

	def test_print_po_stickers_rejects_zero_copies(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=5, supplier=self.supplier, expected_ready_date=READY_BY)
		with self.assertRaises(frappe.ValidationError):
			po_api.print_po_stickers(po["id"], copies_per_box=0)

	def test_render_po_stickers_html_shows_tbd_bay_and_pending_batch(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=1, supplier=self.supplier, expected_ready_date=READY_BY)
		html = po_api.render_po_stickers_html(po["id"])
		self.assertIn(self.item, html)
		self.assertIn("TBD", html)
		self.assertIn("Pending allocation", html)

	def test_render_po_stickers_html_escapes_item_name(self):
		item = make_item("PO-STICKER-XSS-ITEM", "Vitrified")
		frappe.db.set_value("Item", item, "item_name", "<script>alert(1)</script>")
		po = po_api.create_purchase_order(item=item, ordered_qty=1, supplier=self.supplier, expected_ready_date=READY_BY)
		html = po_api.render_po_stickers_html(po["id"])
		self.assertNotIn("<script>alert(1)</script>", html)
		self.assertIn("&lt;script&gt;", html)

	def test_po_stickers_require_purchase_or_warehouse_role(self):
		po = po_api.create_purchase_order(item=self.item, ordered_qty=1, supplier=self.supplier, expected_ready_date=READY_BY)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			po_api.get_po_sticker_data(po["id"])

	# -- BRD C.3.3: drop-ship --

	def test_drop_ship_purchase_order_snapshots_the_sales_orders_addresses(self):
		so = self._submitted_sales_order()
		po = po_api.create_purchase_order(
			item=self.item,
			ordered_qty=50,
			supplier=self.supplier,
			expected_ready_date=READY_BY,
			drop_ship_sales_order=so["id"],
		)
		self.assertEqual(po["dropShipSalesOrder"], so["id"])
		self.assertEqual(po["customerBillingAddress"], self.billing_address)
		self.assertEqual(po["customerShippingAddress"], self.shipping_address)

		# A later edit to the Sales Order's own address must not rewrite the PO's
		# already-taken snapshot (same "snapshot not live link" convention as Route
		# Plan Stop's Supplier GPS capture).
		other_shipping = make_dealer_addresses(make_dealer("PO Dropship Other Dealer"))[1]
		frappe.db.set_value("Sales Order", so["id"], "shipping_address_name", other_shipping)
		refreshed = po_api.get_purchase_order(po["id"])
		self.assertEqual(refreshed["customerShippingAddress"], self.shipping_address)

	def test_drop_ship_purchase_order_rejects_an_unsubmitted_sales_order(self):
		item = make_item("PO-DROPSHIP-DRAFT-ITEM", "Vitrified")
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")
		draft = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.dealer,
				"company": ensure_company(),
				"transaction_date": today(),
				"delivery_date": READY_BY,
				"customer_address": self.billing_address,
				"shipping_address_name": self.shipping_address,
				"items": [{"item_code": item, "qty": 5, "rate": 360}],
			}
		)
		draft.insert(ignore_permissions=True)  # deliberately not submitted

		with self.assertRaises(frappe.ValidationError):
			po_api.create_purchase_order(
				item=self.item,
				ordered_qty=50,
				supplier=self.supplier,
				expected_ready_date=READY_BY,
				drop_ship_sales_order=draft.name,
			)

	def test_drop_ship_purchase_order_rejects_a_sales_order_with_no_addresses(self):
		# Simulates a pre-C.3.3 Sales Order that predates mandatory addresses --
		# order_api.create_order itself can no longer produce one with no address.
		so = self._submitted_sales_order()
		frappe.db.set_value("Sales Order", so["id"], "customer_address", None)

		with self.assertRaises(frappe.ValidationError):
			po_api.create_purchase_order(
				item=self.item,
				ordered_qty=50,
				supplier=self.supplier,
				expected_ready_date=READY_BY,
				drop_ship_sales_order=so["id"],
			)

	def test_drop_ship_purchase_order_is_excluded_from_materials_ready_for_pickup(self):
		so = self._submitted_sales_order()
		po = po_api.create_purchase_order(
			item=self.item,
			ordered_qty=50,
			supplier=self.supplier,
			expected_ready_date=READY_BY,
			drop_ship_sales_order=so["id"],
		)
		line_id = po["lines"][0]["id"]
		po_api.set_line_ready(po["id"], line_id, 50)

		ready = po_api.list_materials_ready_for_pickup()
		self.assertNotIn(line_id, [row["line"] for row in ready])

	def test_drop_ship_purchase_order_still_appears_in_pending_po_lines_flagged(self):
		so = self._submitted_sales_order()
		po = po_api.create_purchase_order(
			item=self.item,
			ordered_qty=50,
			supplier=self.supplier,
			expected_ready_date=READY_BY,
			drop_ship_sales_order=so["id"],
		)
		line_id = po["lines"][0]["id"]

		pending = {row["line"]: row for row in po_api.list_pending_po_lines()}
		self.assertIn(line_id, pending)
		self.assertTrue(pending[line_id]["dropShip"])

	def _draft(self, qty=100):
		return po_api.create_purchase_order(
			item=self.item, ordered_qty=qty, supplier=self.supplier, expected_ready_date=READY_BY, submit=False
		)

	def test_a_draft_order_is_not_pending_until_it_is_submitted(self):
		po = self._draft()
		self.assertEqual(po["state"], "Draft")
		line_id = po["lines"][0]["id"]
		self.assertNotIn(line_id, [row["line"] for row in po_api.list_pending_po_lines()])

		submitted = po_api.submit_draft_purchase_order(po["id"])
		self.assertEqual(submitted["state"], "Submitted")
		self.assertIn(line_id, [row["line"] for row in po_api.list_pending_po_lines()])

	def test_editing_a_draft_keeps_the_rate_on_an_item_that_stays(self):
		po = self._draft()
		line_id = po["lines"][0]["id"]
		frappe.db.set_value("Purchase Order Item", line_id, "rate", 275)
		other = make_item("PO-DRAFT-SECOND-ITEM", "Vitrified")

		edited = po_api.update_draft_purchase_order(
			po["id"], lines=[{"item": self.item, "qty": 40}, {"item": other, "qty": 5}], expected_ready_date=READY_BY, supplier=self.supplier
		)
		self.assertEqual([row["orderedQty"] for row in edited["lines"]], [40, 5])
		self.assertEqual(edited["lines"][0]["id"], line_id)
		self.assertEqual(frappe.db.get_value("Purchase Order Item", line_id, "rate"), 275)

	def test_changing_a_drafts_supplier_drops_the_old_suppliers_rate(self):
		po = self._draft()
		frappe.db.set_value("Purchase Order Item", po["lines"][0]["id"], "rate", 275)
		other = make_supplier("PO Test Second Supplier")

		po_api.update_draft_purchase_order(po["id"], lines=[{"item": self.item, "qty": 100}], expected_ready_date=READY_BY, supplier=other)
		doc = frappe.get_doc("Purchase Order", po["id"])
		self.assertEqual(doc.supplier, other)
		self.assertEqual(doc.supplier_name, frappe.db.get_value("Supplier", other, "supplier_name"))
		self.assertNotEqual(doc.items[0].rate, 275)

	def test_a_draft_can_be_deleted_but_a_submitted_order_cannot_be_changed(self):
		draft = self._draft()
		po_api.delete_draft_purchase_order(draft["id"])
		self.assertFalse(frappe.db.exists("Purchase Order", draft["id"]))

		placed = po_api.create_purchase_order(item=self.item, ordered_qty=10, supplier=self.supplier, expected_ready_date=READY_BY)
		with self.assertRaises(frappe.ValidationError):
			po_api.delete_draft_purchase_order(placed["id"])
		with self.assertRaises(frappe.ValidationError):
			po_api.update_draft_purchase_order(placed["id"], lines=[{"item": self.item, "qty": 1}], expected_ready_date=READY_BY, supplier=self.supplier)

	def test_an_amendment_draft_cannot_be_submitted_past_its_approval(self):
		placed = po_api.create_purchase_order(item=self.item, ordered_qty=10, supplier=self.supplier, expected_ready_date=READY_BY)
		doc = frappe.get_doc("Purchase Order", placed["id"])
		doc.flags.ignore_permissions = True
		doc.cancel()
		amendment = document_api.amend_document("Purchase Order", placed["id"])
		name = frappe.db.get_value("Purchase Order", {"amended_from": placed["id"]})
		self.assertTrue(amendment and name)
		with self.assertRaises(frappe.ValidationError):
			po_api.submit_draft_purchase_order(name)

	def test_the_list_can_be_narrowed_to_drafts_or_submitted_orders(self):
		draft = self._draft()
		placed = po_api.create_purchase_order(item=self.item, ordered_qty=10, supplier=self.supplier, expected_ready_date=READY_BY)

		drafts = [row["id"] for row in po_api.list_purchase_orders(status="Draft", limit=100)["items"]]
		submitted = [row["id"] for row in po_api.list_purchase_orders(status="Submitted", limit=100)["items"]]
		self.assertIn(draft["id"], drafts)
		self.assertNotIn(placed["id"], drafts)
		self.assertIn(placed["id"], submitted)
		self.assertNotIn(draft["id"], submitted)
