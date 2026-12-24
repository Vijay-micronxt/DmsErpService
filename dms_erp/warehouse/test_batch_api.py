import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog.setup import setup_catalog
from dms_erp.warehouse import allocation_api, batch_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_bay,
	make_item,
	make_supplier,
)


class TestBatchApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_warehouse()
		cls.supplier = make_supplier("Batch Test Supplier")
		cls.item = make_item("BATCH-DETAIL-ITEM", "Vitrified")
		cls.other_item = make_item("BATCH-DETAIL-OTHER", "Vitrified")
		make_bay("BATCH-A-01", categories=["Vitrified"])
		make_bay("BATCH-A-02", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=cls.item, batch_no="BATCH-DETAIL-1", total_qty=30, supplier=cls.supplier,
			lines=[{"bay": "BATCH-A-01", "qty": 20}, {"bay": "BATCH-A-02", "qty": 10}],
		)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_one_batch_across_its_bays_with_weight_and_date(self):
		frappe.db.set_value("Batch", "BATCH-DETAIL-1", {"custom_batch_weight_kg": 22.5, "manufacturing_date": "2026-11-02"})
		details = batch_api.get_batch_details(self.item, "BATCH-DETAIL-1")

		self.assertEqual(details["totalBoxes"], 30)
		self.assertEqual(sorted((w["bayCode"], w["boxes"]) for w in details["where"]), [("BATCH-A-01", 20), ("BATCH-A-02", 10)])
		self.assertEqual(details["manufacturingDate"], "2026-11-02")
		self.assertEqual(details["weightPerBoxKg"], 22.5)
		self.assertEqual(details["weightSource"], "batch")
		self.assertEqual(details["totalWeightKg"], 675)

	def test_the_item_standard_weight_is_labelled_as_such(self):
		frappe.db.set_value("Batch", "BATCH-DETAIL-1", "custom_batch_weight_kg", 0)
		frappe.db.set_value("Item", self.item, "custom_weight_per_box_kg", 20)
		details = batch_api.get_batch_details(self.item, "BATCH-DETAIL-1")

		self.assertEqual(details["weightSource"], "item")
		self.assertEqual(details["weightPerBoxKg"], 20)

	def test_open_picks_naming_the_batch_are_listed(self):
		# A pick task that has fixed on this batch is a claim stock alone does not show.
		so = frappe.db.get_value("Sales Order", {"docstatus": 1}, "name")
		if not so:
			self.skipTest("needs any submitted Sales Order to hang a Pick Task on")
		task = frappe.get_doc(
			{"doctype": "Pick Task", "sales_order": so, "sales_order_item": "x", "item": self.item, "batch_no": "BATCH-DETAIL-1", "qty": 4, "status": "Pending"}
		).insert(ignore_permissions=True)
		details = batch_api.get_batch_details(self.item, "BATCH-DETAIL-1")
		self.assertEqual([p["id"] for p in details["openPicks"]], [task.name])

	def test_a_batch_of_another_item_or_a_missing_batch_is_refused(self):
		with self.assertRaises(frappe.ValidationError):
			batch_api.get_batch_details(self.other_item, "BATCH-DETAIL-1")
		with self.assertRaises(frappe.DoesNotExistError):
			batch_api.get_batch_details(self.item, "NO-SUCH-BATCH")

	def test_guest_cannot_read_batch_details(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			batch_api.get_batch_details(self.item, "BATCH-DETAIL-1")
