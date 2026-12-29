import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import placement
from dms_erp.warehouse.bay_config import (
	RETIRED_SERIES_RULES,
	create_default_bay_configs,
	load_configs,
	series_required,
)
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_item
from dms_erp.warehouse.utils import suggest_bays, validate_allocation

H_7_8 = 2336.8  # 7 ft 8 in


class TestPlacementPlan(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()
		create_default_bay_configs()

	def _config(self, name):
		return next(c for c in load_configs() if c["name"] == name)

	def test_a_flat_lot_is_split_into_equal_stacks(self):
		self.assertEqual(placement.plan((600, 1200), 70)["stacks"], [35, 35])
		self.assertEqual(placement.plan((600, 1200), 120)["stacks"], [40, 40, 40])
		self.assertEqual(placement.split_stacks(71, 50), [36, 35])
		self.assertEqual(placement.split_stacks(50.5, 50), [25, 25.5])

	def test_short_tiles_are_interlocked_thirty_to_a_stack(self):
		how = placement.plan((300, 600), 60)
		self.assertEqual((how["method"], how["stacks"]), ("interlock", [30, 30]))

	def test_tiers_are_stated_only_for_a_size_that_has_been_counted(self):
		settings = placement.placement_settings()
		settings.update(interlock_per_tier={}, interlock_stack_boxes=200)
		self.assertEqual(placement.plan((300, 600), 120, settings=settings)["text"], "Interlocked, on edge: 1 stack of 120")
		settings["interlock_per_tier"] = {(300, 600): 20}
		self.assertEqual(placement.plan((300, 600), 120, settings=settings)["text"], "Interlocked, on edge: 1 stack of 120 (6 tiers of 20)")
		self.assertEqual(placement.plan((300, 600), 30, settings=settings)["text"], "Interlocked, on edge: 1 stack of 30 (1 tier of 20 + 10 on top)")

	def test_an_interlocked_pile_stays_under_the_height_limit(self):
		# 2134 mm is 7 tiers of a 300 mm tile on edge, so 140 boxes however high the box limit is set.
		settings = placement.placement_settings()
		settings.update(interlock_per_tier={(300, 600): 20}, interlock_stack_boxes=200)
		self.assertEqual(placement.plan((300, 600), 160, settings=settings)["stacks"], [80, 80])

	def test_the_narrow_tiles_have_their_own_limit(self):
		self.assertEqual(placement.plan((200, 1200), 75)["stacks"], [25, 25, 25])
		self.assertEqual(placement.plan((800, 398), 100)["stacks"], [50, 50])

	def test_a_stand_bay_listing_the_size_stands_it(self):
		self.assertEqual(placement.plan((600, 1200), 70, self._config("7 ft 8 in stand"))["method"], "stand")
		self.assertEqual(placement.plan((1200, 2400), 10)["method"], "stand")

	def test_heights_the_rules_do_not_cover_get_no_method(self):
		self.assertIsNone(placement.plan((800, 1600), 10))
		self.assertIsNone(placement.plan(None, 10))


class TestPlacementSuggestions(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()
		create_default_bay_configs()
		# No series rules are seeded any more; these are a client's own, to test that the feature still works.
		for name, tiles_under, lot_up_to, series in RETIRED_SERIES_RULES:
			if not frappe.db.exists("Bay Configuration", name):
				frappe.get_doc({"doctype": "Bay Configuration", "config_name": name, "applies_to": "series rule", "tiles_under_mm": tiles_under, "lot_up_to_boxes": lot_up_to, "series": series}).insert(ignore_permissions=True)

	def _item(self, code, width, height):
		item = make_item(code, "Vitrified")
		frappe.db.set_value("Item", item, {"custom_width_mm": width, "custom_height_mm": height})
		return item

	def _split_codes(self, item, qty):
		return [part["bay"]["code"] for part in suggest_bays("Vitrified", qty, item=item)["split"]]

	def test_a_small_lot_goes_to_c_and_d_only(self):
		make_bay("A91", parent_warehouse=None)
		make_bay("C91", parent_warehouse=None)
		codes = self._split_codes(self._item("PL-4FT", 600, 1200), 40)
		self.assertTrue(codes and all(c.startswith(("C", "D")) for c in codes), codes)

	def test_a_small_tile_goes_to_c_and_d_only_whatever_the_quantity(self):
		make_bay("A93", parent_warehouse=None)
		# A stand bay whose size list has no 300x300: the tile is flat there, so the list doesn't apply.
		make_bay("C93", parent_warehouse=None)
		frappe.db.set_value("Warehouse", {"custom_bay_code": "C93"}, "custom_height_mm", 2336.8)
		codes = self._split_codes(self._item("PL-SMALL", 300, 300), 400)
		self.assertTrue(codes and all(c.startswith(("C", "D")) for c in codes), codes)

	def test_a_flat_tile_not_on_any_stand_list_still_gets_a_bay(self):
		# 800x1000 is flat by height (PRD 10.1) and on no list; with every bay a stand bay it was unplaced.
		make_bay("A96", parent_warehouse=None)
		frappe.db.set_value("Warehouse", {"custom_bay_code": "A96"}, "custom_height_mm", 2336.8)
		item = self._item("PL-FLAT1000", 800, 1000)
		found = suggest_bays("Vitrified", 120, item=item)
		self.assertEqual(found["unplaced"], 0)
		self.assertTrue(all(p["placement"]["method"] == "flat" for p in found["split"]))
		self.assertFalse([i for i in validate_allocation("A96", 120, "Vitrified", item) if i["level"] == "error"])
		# Between 4 ft and 6 ft nothing says how to keep it, so the stand list still applies.
		self.assertNotIn("A96", self._split_codes(self._item("PL-GAP", 800, 1600), 120))

	def test_a_narrow_flat_tile_is_not_refused_by_a_stand_bays_list(self):
		# 200x1200 is on no stand list because it never stands. A lot of 50 or fewer must go to C or D, so
		# it was left unplaced there while 51 boxes were placed elsewhere.
		make_bay("C95", parent_warehouse=None)
		frappe.db.set_value("Warehouse", {"custom_bay_code": "C95"}, "custom_height_mm", 2336.8)
		item = self._item("PL-NARROW", 200, 1200)
		found = suggest_bays("Vitrified", 20, item=item)
		codes = [p["bay"]["code"] for p in found["split"]]
		self.assertTrue(codes and all(c.startswith(("C", "D")) for c in codes), codes)
		self.assertEqual(found["unplaced"], 0)
		self.assertTrue(all(p["placement"]["text"].startswith("Flat: ") for p in found["split"]))
		self.assertFalse([i for i in validate_allocation("C95", 20, "Vitrified", item) if i["level"] == "error"])

	def test_a_big_lot_of_a_big_tile_may_go_to_any_series(self):
		self.assertEqual(series_required(load_configs(), (600, 1200), 80), (set(), False))
		self.assertEqual(series_required(load_configs(), (600, 1200), 50), ({"C", "D"}, False))
		self.assertEqual(series_required(load_configs(), (600, 900), 80), ({"C", "D"}, True))

	def test_picking_another_series_by_hand_warns(self):
		make_bay("A94", parent_warehouse=None)
		issues = validate_allocation("A94", 10, "Vitrified", self._item("PL-HAND", 600, 1200))
		self.assertTrue(any("C or D" in i["message"] for i in issues if i["level"] == "warning"), issues)

	def test_a_tall_tile_is_offered_stand_bays_only(self):
		make_bay("A92", parent_warehouse=None)
		item = self._item("PL-TALL", 1200, 2400)
		found = suggest_bays("Vitrified", 100, item=item)
		codes = [part["bay"]["code"] for part in found["split"]]
		self.assertNotIn("A92", codes)
