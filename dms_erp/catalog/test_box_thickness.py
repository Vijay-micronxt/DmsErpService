import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog.box_thickness import (
	apply_box_thickness,
	compute_box_thickness_mm,
	parse_tile_thickness_mm,
)
from dms_erp.catalog.setup import setup_catalog


class TestBoxThicknessMaths(FrappeTestCase):
	def test_tile_thickness_reads_the_text_forms_in_the_item_master(self):
		self.assertEqual(parse_tile_thickness_mm("9mm"), 9)
		self.assertEqual(parse_tile_thickness_mm("8.5 mm"), 8.5)
		self.assertEqual(parse_tile_thickness_mm("9"), 9)
		self.assertEqual(parse_tile_thickness_mm(9), 9)
		self.assertEqual(parse_tile_thickness_mm("0.9 cm"), 9)

	def test_anything_that_is_not_a_thickness_is_unknown_not_guessed(self):
		for value in (None, "", "12x12 inch", "thick", 0, "0mm"):
			self.assertIsNone(parse_tile_thickness_mm(value))

	def test_the_prd_examples(self):
		"""4 tiles of 9 mm: 36 mm of tile, then the packing on top."""
		self.assertEqual(compute_box_thickness_mm(9, 4, 8), 44)
		self.assertEqual(compute_box_thickness_mm(9, 4, 10), 46)
		self.assertEqual(compute_box_thickness_mm(9, 4, 8, -4), 40)

	def test_missing_inputs_give_none(self):
		self.assertIsNone(compute_box_thickness_mm(None, 4, 8))
		self.assertIsNone(compute_box_thickness_mm(9, 0, 8))
		self.assertIsNone(compute_box_thickness_mm(9, 4, None))


class TestApplyBoxThickness(FrappeTestCase):
	def setUp(self):
		setup_catalog()
		for name, allowance, default in (("Test Cotton", 8, 1), ("Test Thermocol", 10, 0)):
			if not frappe.db.exists("Packing Type", name):
				frappe.get_doc(
					{"doctype": "Packing Type", "packing_type_name": name, "allowance_mm": allowance, "is_default": default}
				).insert(ignore_permissions=True)
		frappe.db.set_value("Packing Type", "Test Cotton", "is_default", 1)
		frappe.db.set_value("Packing Type", "Test Thermocol", "is_default", 0)

	def _item(self, **fields):
		return frappe._dict(
			{"custom_thickness": "9mm", "custom_pieces_per_box": 4, "custom_packing_type": "Test Cotton", **fields}
		)

	def test_it_uses_the_items_packing_type(self):
		item = self._item(custom_packing_type="Test Thermocol")
		apply_box_thickness(item)
		self.assertEqual(item.custom_box_thickness_mm, 46)

	def test_a_blank_packing_type_takes_the_default(self):
		item = self._item(custom_packing_type=None)
		apply_box_thickness(item)
		self.assertEqual(item.custom_packing_type, frappe.db.get_value("Packing Type", {"is_default": 1}, "name"))
		self.assertTrue(item.custom_box_thickness_mm)

	def test_an_adjustment_can_be_negative(self):
		item = self._item(custom_box_thickness_adjustment_mm=-4)
		apply_box_thickness(item)
		self.assertEqual(item.custom_box_thickness_mm, 40)

	def test_adjustment_below_minus_150_is_refused(self):
		item = self._item(custom_box_thickness_adjustment_mm=-151)
		self.assertRaises(frappe.ValidationError, apply_box_thickness, item)

	def test_a_result_of_zero_or_less_is_refused(self):
		item = self._item(custom_box_thickness_adjustment_mm=-150)  # 44 - 150
		self.assertRaises(frappe.ValidationError, apply_box_thickness, item)

	def test_unreadable_thickness_keeps_the_figure_already_saved(self):
		item = self._item(custom_thickness="12x12 inch", custom_box_thickness_mm=26)
		apply_box_thickness(item)
		self.assertEqual(item.custom_box_thickness_mm, 26)
