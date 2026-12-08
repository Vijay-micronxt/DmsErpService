"""Saving in ERP Desk goes straight to the document, past the API modules, so these check the rules
that live on the documents themselves."""

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import bay_api
from dms_erp.warehouse.utils import compute_bay_capacity


class TestDeskRules(FrappeTestCase):
	def test_allocation_without_stock_is_refused(self):
		doc = frappe.new_doc("Bay Allocation")
		self.assertRaises(frappe.ValidationError, doc.run_method, "before_insert")
		doc.flags.posts_stock = True
		doc.run_method("before_insert")

	def test_typed_capacity_is_replaced_by_the_computed_one(self):
		bay = frappe.new_doc("Warehouse")
		bay.update(
			{
				"warehouse_name": "Desk Rule Bay",
				"custom_bay_code": "DESK-RULE-01",
				"custom_bay_type": "main",
				"custom_length_mm": 10973,
				"custom_width_mm": 2438,
				"custom_height_mm": 2438,
				"custom_slot_gap_mm": 100,
				"custom_back_margin_boxes": 4,
				"custom_front_margin_boxes": 5,
				"custom_top_clearance_mm": 15,
				"custom_capacity_boxes": 1,
			}
		)
		bay_api.on_warehouse_validate(bay)
		self.assertEqual(bay.custom_capacity_boxes, compute_bay_capacity(10973, 2438, 100, 4, 5)["capacityBoxes"])

	def test_bay_without_sizes_keeps_its_capacity(self):
		bay = frappe.new_doc("Warehouse")
		bay.update({"warehouse_name": "Old Bay", "custom_bay_code": "DESK-RULE-02", "custom_capacity_boxes": 40})
		bay_api.on_warehouse_validate(bay)
		self.assertEqual(bay.custom_capacity_boxes, 40)
