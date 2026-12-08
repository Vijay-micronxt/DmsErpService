from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase.coordinates import coordinate_problem


class TestCoordinates(FrappeTestCase):
	def test_good_and_empty_pairs_pass(self):
		self.assertIsNone(coordinate_problem(13.042044, 77.673029, "India"))
		self.assertIsNone(coordinate_problem(None, None, "India"))

	def test_out_of_range_is_refused(self):
		self.assertIn("Latitude", coordinate_problem(97.6, 13.0, "India"))
		self.assertIn("Longitude", coordinate_problem(13.0, 200, "India"))

	def test_swapped_pair_is_refused_only_in_india(self):
		self.assertIn("swapped", coordinate_problem(77.673029, 13.042044, "India"))
		self.assertIsNone(coordinate_problem(69.6, 18.9, "Norway"))
