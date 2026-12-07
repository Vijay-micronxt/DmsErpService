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


def _order(po, supplier, weight, latitude=19.07, longitude=72.87, days=3, mode="Truck"):
	return {"po": po, "supplier": supplier, "latitude": latitude, "longitude": longitude, "weightKg": weight, "daysLeft": days, "mode": mode}


def _fleet(name, tonnes, registered=True):
	return {"name": name, "capacityTonnes": tonnes, "capacityBoxes": 0, "registered": registered}


class TestFillRegistered(FrappeTestCase):
	def _pos(self, loads):
		return [sorted(o["po"] for o in load["orders"]) for load in loads]

	def test_two_orders_that_fill_a_small_truck_are_offered_for_it(self):
		orders = [_order("P1", "Mumbai A", 250), _order("P2", "Mumbai B", 250, latitude=19.10), _order("P3", "Chennai", 250, latitude=13.08, longitude=80.27)]
		loads = pickup_combos.fill_registered(orders, [_fleet("Truck", 0.5)], 100, 70)
		self.assertEqual(self._pos(loads), [["P1", "P2"]])
		self.assertEqual((loads[0]["weightKg"], loads[0]["vehicle"]["fillPct"]), (500, 100))

	def test_the_part_of_a_bigger_backlog_that_fills_the_truck_is_picked(self):
		orders = [_order("P1", "A", 400), _order("P2", "A", 300), _order("P3", "A", 200)]
		self.assertEqual(self._pos(pickup_combos.fill_registered(orders, [_fleet("Truck", 0.5)], 100, 70)), [["P2", "P3"]])

	def test_thin_loads_single_orders_and_unregistered_vehicles_are_left_alone(self):
		orders = [_order("P1", "A", 100), _order("P2", "A", 100)]
		self.assertEqual(pickup_combos.fill_registered(orders, [_fleet("Truck", 25)], 100, 70), [])
		self.assertEqual(pickup_combos.fill_registered(orders, [_fleet("Type", 0.2, registered=False)], 100, 70), [])
		self.assertEqual(pickup_combos.fill_registered(orders[:1], [_fleet("Truck", 0.1)], 100, 70), [])

	def test_urgent_orders_never_ride_a_container_and_nothing_is_used_twice(self):
		orders = [_order("P1", "A", 250), _order("P2", "A", 250)]
		self.assertEqual(pickup_combos.fill_registered(orders, [_fleet("Container", 0.5)], 100, 70), [])
		loads = pickup_combos.fill_registered(orders, [_fleet("Truck 1", 0.5), _fleet("Truck 2", 0.5)], 100, 70)
		self.assertEqual(self._pos(loads), [["P1", "P2"]])


class TestHomewardOrder(FrappeTestCase):
	depot = (13.04, 77.67)
	near_and_far = ((12.97, 77.59), (13.13, 78.13))

	def test_the_truck_goes_to_the_far_stop_empty_and_collects_coming_back(self):
		self.assertEqual(pickup_combos.homeward_order(self.depot, self.near_and_far, None, [0, 1]), [1, 0])
		self.assertEqual(pickup_combos.homeward_order(self.depot, self.near_and_far, None, [1, 0]), [1, 0])

	def test_weight_decides_between_stops_equally_far(self):
		points = ((13.04, 78.00), (13.30, 77.90))
		self.assertEqual(pickup_combos.homeward_order(self.depot, points, [10000, 100], [0, 1]), [1, 0])
		self.assertEqual(pickup_combos.homeward_order(self.depot, points, [100, 10000], [1, 0]), [0, 1])
