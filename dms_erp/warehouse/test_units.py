import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse.units import (
	DEFAULT_UNITS,
	MM_PER_UNIT,
	UNIT_NAMES,
	clean_units,
	from_mm,
	size_label,
	size_text,
	to_mm,
	unit_field_values,
	units_of,
)


class TestBayUnits(FrappeTestCase):
	"""A bay is stored in millimetres whatever it was typed in, so these conversions are the whole contract."""

	def test_the_five_units_and_their_exact_factors(self):
		self.assertEqual(UNIT_NAMES, ("mm", "cm", "m", "inch", "ft"))
		self.assertEqual(MM_PER_UNIT, {"mm": 1.0, "cm": 10.0, "m": 1000.0, "inch": 25.4, "ft": 304.8})

	def test_known_sizes_convert_exactly(self):
		self.assertAlmostEqual(to_mm(36, "ft"), 10972.8)
		self.assertAlmostEqual(to_mm(8, "ft"), 2438.4)
		self.assertAlmostEqual(to_mm(1, "inch"), 25.4)
		self.assertAlmostEqual(to_mm(10.973, "m"), 10973)
		self.assertAlmostEqual(to_mm(3.5, "cm"), 35)
		self.assertAlmostEqual(to_mm(100, "mm"), 100)

	def test_one_physical_size_is_the_same_millimetres_in_every_unit(self):
		# a 40 ft bay, however it is written
		for value, unit in ((40, "ft"), (480, "inch"), (12.192, "m"), (1219.2, "cm"), (12192, "mm")):
			self.assertAlmostEqual(to_mm(value, unit), 12192, places=6, msg=unit)

	def test_converting_there_and_back_gives_the_number_that_was_typed(self):
		for unit in UNIT_NAMES:
			for typed in (0.5, 1, 8, 36, 123.456):
				self.assertAlmostEqual(from_mm(to_mm(typed, unit), unit), typed, places=9, msg=(unit, typed))

	def test_labels_show_what_was_entered_without_floating_point_noise(self):
		self.assertEqual(size_text(10972.8, "ft"), "36 ft")  # 10972.8 / 304.8 is 36.00000000000001
		self.assertEqual(size_text(10973, "m"), "10.973 m")
		self.assertEqual(size_text(2438.4, "mm"), "2438.4 mm")
		self.assertEqual(size_text(10972.8, "inch"), "432 in")

	def test_the_size_label_joins_length_and_width_in_their_own_units(self):
		same = {**DEFAULT_UNITS}
		self.assertEqual(size_label(10972.8, 2438.4, same), "36x8 ft")
		self.assertEqual(size_label(10972.8, 2438.4, {**same, "length": "inch", "width": "inch"}), "432x96 in")
		self.assertEqual(size_label(10973, 2438.4, {**same, "length": "m"}), "10.973 m x 8 ft")

	def test_a_missing_unit_takes_its_default_and_a_given_one_overrides(self):
		self.assertEqual(clean_units(None), DEFAULT_UNITS)
		self.assertEqual(DEFAULT_UNITS, {"length": "ft", "width": "ft", "height": "ft", "slotGap": "mm", "topClearance": "mm"})
		self.assertEqual(clean_units({"length": "m"})["length"], "m")
		self.assertEqual(clean_units({"length": "m"})["width"], "ft")
		# on top of what a bay already has: only the named unit changes
		self.assertEqual(clean_units({"width": "inch"}, {"length": "m", "width": "ft"})["length"], "m")

	def test_an_unknown_unit_or_size_is_refused_not_stored(self):
		with self.assertRaises(frappe.ValidationError):
			clean_units({"length": "yard"})
		with self.assertRaises(frappe.ValidationError):
			clean_units({"depth": "ft"})
		with self.assertRaises(frappe.ValidationError):
			clean_units({"length": ""})

	def test_a_bay_with_no_units_stored_reads_the_defaults(self):
		self.assertEqual(units_of(frappe._dict()), DEFAULT_UNITS)
		self.assertEqual(units_of(frappe._dict(custom_length_unit="m"))["length"], "m")
		self.assertEqual(units_of(frappe._dict(custom_length_unit="m"))["width"], "ft")

	def test_units_are_saved_on_the_warehouse_fields_they_belong_to(self):
		self.assertEqual(
			unit_field_values({"length": "m", "slotGap": "cm"}),
			{"custom_length_unit": "m", "custom_slot_gap_unit": "cm"},
		)
