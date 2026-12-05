from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase import pickup_combos


def _vehicle(name, tonnes=0, boxes=0, registered=True):
	return {"name": name, "capacityTonnes": tonnes, "capacityBoxes": boxes, "registered": registered}


def _load(name, latitude, longitude, weight, days=3, mode="Truck", boxes=10):
	return {"supplier": name, "latitude": latitude, "longitude": longitude, "weightKg": weight, "boxes": boxes, "mode": mode, "daysLeft": days, "neededBy": str(days)}


def _suppliers(trips):
	return [[s["supplier"] for s in t["stops"]] for t in trips]


class TestBestVehicle(FrappeTestCase):
	def test_the_fullest_vehicle_that_carries_the_load_wins(self):
		options = [_vehicle("Big Truck", 20), _vehicle("Small Truck", 5), _vehicle("Tiny Truck", 1)]
		best = pickup_combos.best_vehicle(options, "Truck", 4000, 100)
		self.assertEqual((best["name"], best["fillPct"]), ("Small Truck", 80))

	def test_the_wanted_kind_comes_before_fullness(self):
		options = [_vehicle("Truck", 5), _vehicle("Container 28 T", 28)]
		self.assertEqual(pickup_combos.best_vehicle(options, "Container", 4000, 100)["name"], "Container 28 T")
		self.assertEqual(pickup_combos.best_vehicle(options, "Truck", 4000, 100)["name"], "Truck")

	def test_boxes_decide_when_that_is_all_a_vehicle_states(self):
		options = [_vehicle("Van", boxes=50)]
		self.assertEqual(pickup_combos.best_vehicle(options, None, None, 40)["fillPct"], 80)
		self.assertIsNone(pickup_combos.best_vehicle(options, None, None, 60))


class TestCombine(FrappeTestCase):
	trucks = (_vehicle("Truck", 10),)

	def test_close_suppliers_that_fit_one_truck_are_put_together(self):
		groups = [_load("A", 13.00, 77.60, 4000, days=1), _load("B", 13.10, 77.70, 3000), _load("Far", 22.80, 70.80, 1000)]
		trips = pickup_combos.combine(groups, self.trucks, 100, 12)
		self.assertEqual(_suppliers(trips), [["A", "B"]])
		self.assertEqual((trips[0]["weightKg"], trips[0]["vehicle"]["fillPct"], trips[0]["daysLeft"]), (7000, 70, 1))

	def test_a_load_that_would_overfill_stays_out(self):
		groups = [_load("A", 13.00, 77.60, 6000), _load("B", 13.01, 77.61, 6000), _load("C", 13.20, 77.80, 3000)]
		self.assertEqual(_suppliers(pickup_combos.combine(groups, self.trucks, 100, 12)), [["A", "C"]])

	def test_trucks_and_containers_are_not_mixed_and_containers_need_close_dates(self):
		groups = [
			_load("Soon", 13.0, 77.6, 1000),
			_load("Later", 13.0, 77.6, 1000, days=20, mode="Container"),
			_load("Much later", 13.0, 77.6, 1000, days=60, mode="Container"),
		]
		self.assertEqual(pickup_combos.combine(groups, self.trucks, 100, 12), [])

	def test_a_supplier_with_no_location_is_never_combined(self):
		groups = [_load("A", 13.0, 77.6, 1000), _load("Nowhere", None, None, 1000)]
		self.assertEqual(pickup_combos.combine(groups, self.trucks, 100, 12), [])
