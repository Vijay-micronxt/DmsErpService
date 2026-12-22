import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import bay_api
from dms_erp.warehouse.bay_config import (
	DEFAULT_CONFIGS,
	config_allows,
	config_for_bay,
	create_default_bay_configs,
	create_default_floor_config,
	create_default_wall_config,
	load_configs,
)
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import bay_size_kwargs, ensure_company, make_bay
from dms_erp.warehouse.utils import (
	bay_capacity_for_item,
	default_parent_warehouse,
	free_in_new_slots,
	get_bay,
	suggest_bays,
	validate_allocation,
)

H_7_8 = 2336.8  # 7 ft 8 in
H_6_4 = 1930.4  # 6 ft 4 in


def _config(name):
	return next(c for c in load_configs() if c["name"] == name)


class TestConfigAllows(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()
		create_default_bay_configs()

	def test_the_client_table_is_seeded(self):
		names = {c["name"] for c in load_configs()}
		self.assertTrue({row[0] for row in DEFAULT_CONFIGS} <= names)

	def test_a_listed_size_goes_in_either_way_round(self):
		cfg = _config("7 ft 8 in stand")
		self.assertTrue(config_allows(cfg, (1200, 2400))[0])
		self.assertTrue(config_allows(cfg, (2400, 1200))[0])

	def test_a_size_not_on_the_list_is_refused_with_the_reason(self):
		allowed, why = config_allows(_config("7 ft 8 in stand"), (800, 1600))
		self.assertFalse(allowed)
		self.assertIn("800 x 1600", why)

	def test_a_tile_taller_than_the_highest_tile_is_refused(self):
		allowed, why = config_allows(_config("6 ft 4 in stand"), (1200, 2400))
		self.assertFalse(allowed)
		self.assertIn("1900", why)

	def test_a_tile_with_no_sizes_cannot_be_checked_so_is_refused(self):
		self.assertFalse(config_allows(_config("7 ft 8 in stand"), None)[0])

	def test_no_configuration_means_no_rule(self):
		self.assertEqual(config_allows(None, (800, 1600)), (True, None))

	def test_the_extra_support_bays_take_their_own_sizes(self):
		cfg = _config("6 ft stand, extra support")
		self.assertTrue(config_allows(cfg, (800, 1600))[0])
		self.assertFalse(config_allows(cfg, (1200, 2400))[0])


class TestBayConfigInAllocation(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()
		create_default_bay_configs()

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _bay(self, code, height_mm, bay_type="main", **patch):
		# Made for the item's category so it ranks first among whatever other bays the site has.
		make_bay(code, bay_type=bay_type, categories=["Vitrified"])
		bay_api.update_bay(code, {"heightMm": height_mm, **patch})
		return get_bay(code)

	def _item(self, code, width, height):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": code,
				"item_name": code,
				"item_group": "Vitrified",
				"stock_uom": "Box",
				"is_stock_item": 1,
				"gst_hsn_code": "69072100",
				"custom_width_mm": width,
				"custom_height_mm": height,
			}
		).insert(ignore_permissions=True)
		return code

	def test_a_tile_a_little_taller_than_the_bay_still_gets_a_stack_within_the_highest_tile(self):
		item = self._item("BCF-IT-4", 1200, 2400)
		bay = self._bay("BCF-A-07", H_7_8)
		self.assertEqual(bay_capacity_for_item(bay, item)["stacks"], 1)

	def test_a_main_bay_takes_its_configuration_from_its_height(self):
		self.assertEqual(config_for_bay(self._bay("BCF-A-01", H_7_8))["name"], "7 ft 8 in stand")
		self.assertEqual(config_for_bay(self._bay("BCF-A-02", H_6_4 + 20))["name"], "6 ft 4 in stand")

	def test_a_bay_of_another_height_has_no_configuration(self):
		self.assertIsNone(config_for_bay(self._bay("BCF-A-03", 2438.4)))

	def test_a_configuration_chosen_by_hand_wins_over_the_height(self):
		bay = self._bay("BCF-A-04", H_7_8, bayConfig="10 ft 3 in stand")
		self.assertEqual(config_for_bay(bay)["name"], "10 ft 3 in stand")
		self.assertEqual(bay_api.get_bay_detail("BCF-A-04")["bayConfigChosen"], "10 ft 3 in stand")

	def test_the_extra_support_configuration_is_never_picked_by_height(self):
		self.assertIsNone(config_for_bay(self._bay("BCF-A-05", 1828.8)))
		self.assertEqual(config_for_bay(self._bay("BCF-A-06", 1828.8, bayConfig="6 ft stand, extra support"))["name"], "6 ft stand, extra support")

	def test_a_buffer_bay_uses_the_buffer_configuration(self):
		self.assertEqual(config_for_bay(self._bay("BCF1A", H_7_8, bay_type="buffer"))["name"], "Buffer bay")

	def test_only_a_bay_that_lists_the_size_is_offered(self):
		item = self._item("BCF-IT-1", 1200, 2400)
		self._bay("BCF-OK-01", H_7_8)
		self._bay("BCF-NO-01", H_6_4)
		offered = {s["bay"]["code"] for s in suggest_bays("Vitrified", 300, "normal", item)["main"]}
		self.assertIn("BCF-OK-01", offered)
		self.assertNotIn("BCF-NO-01", offered)

	def test_putting_a_tile_in_a_bay_that_does_not_take_it_is_an_error(self):
		item = self._item("BCF-IT-2", 1200, 2400)
		self._bay("BCF-NO-02", H_6_4)
		issues = validate_allocation("BCF-NO-02", 10, "Vitrified", item)
		self.assertTrue(any(i["level"] == "error" for i in issues))

	def test_a_size_added_to_the_list_is_then_accepted(self):
		item = self._item("BCF-IT-3", 800, 1600)
		self._bay("BCF-NO-03", H_7_8)
		self.assertTrue(any(i["level"] == "error" for i in validate_allocation("BCF-NO-03", 10, "Vitrified", item)))
		doc = frappe.get_doc("Bay Configuration", "7 ft 8 in stand")
		doc.append("sizes", {"width_mm": 800, "height_mm": 1600})
		doc.save(ignore_permissions=True)
		self.assertFalse(any(i["level"] == "error" and "tile" in i["message"] for i in validate_allocation("BCF-NO-03", 10, "Vitrified", item)))

	def _refuse_flat(self, config, on=1):
		frappe.db.set_value("Bay Configuration", config, "refuse_flat_tiles", on)

	def test_a_short_tile_in_a_tall_bay_is_refused(self):
		# Client report: a 300x1200 tile was accepted into a 10 ft bay with no warning.
		item = self._item("BCF-FL-1", 300, 1200)
		self._bay("BCF-TALL-01", 3124.2)
		self._refuse_flat("10 ft 3 in stand")
		issues = validate_allocation("BCF-TALL-01", 5, "Vitrified", item)
		self.assertTrue(any(i["level"] == "error" and "300 x 1200" in i["message"] for i in issues))

	def test_the_tall_bay_is_not_offered_for_a_short_tile(self):
		item = self._item("BCF-FL-2", 300, 1200)
		self._bay("BCF-TALL-02", 3124.2)
		self._refuse_flat("10 ft 3 in stand")
		offered = {s["bay"]["code"] for s in suggest_bays("Vitrified", 5, "normal", item)["main"]}
		self.assertNotIn("BCF-TALL-02", offered)

	def test_unticking_refuse_flat_tiles_lets_the_tall_bay_take_it_again(self):
		item = self._item("BCF-FL-3", 300, 1200)
		self._bay("BCF-TALL-03", 3124.2)
		self._refuse_flat("10 ft 3 in stand", 0)
		self.assertFalse(any(i["level"] == "error" for i in validate_allocation("BCF-TALL-03", 5, "Vitrified", item)))

	def test_a_shorter_stand_bay_still_takes_a_flat_tile(self):
		# Only the rows that tick the box refuse; with every bay a stand bay, refusing everywhere would leave small tiles homeless.
		item = self._item("BCF-FL-4", 300, 1200)
		self._bay("BCF-LOW-01", H_7_8)
		self._refuse_flat("10 ft 3 in stand")
		self.assertFalse(any(i["level"] == "error" for i in validate_allocation("BCF-LOW-01", 5, "Vitrified", item)))

	def test_a_size_the_tall_row_lists_is_still_taken(self):
		item = self._item("BCF-FL-5", 1200, 2400)
		self._bay("BCF-TALL-04", 3124.2)
		self._refuse_flat("10 ft 3 in stand")
		self.assertFalse(any(i["level"] == "error" for i in validate_allocation("BCF-TALL-04", 5, "Vitrified", item)))

	def test_the_patch_ticks_only_the_tall_stand_rows(self):
		from dms_erp.patches.refuse_flat_tiles_on_tall_bays import execute

		for name in ("7 ft 8 in stand", "6 ft 4 in stand", "10 ft 3 in stand"):
			self._refuse_flat(name, 0)
		execute()
		ticked = {c["name"] for c in load_configs() if c.get("refuse_flat_tiles")}
		self.assertIn("10 ft 3 in stand", ticked)
		self.assertNotIn("7 ft 8 in stand", ticked)
		self.assertNotIn("6 ft 4 in stand", ticked)

	# Different batches and categories never share a slot: a new lot takes empty slots only.
	def _slots(self, bay, item):
		cap = bay_capacity_for_item(bay, item)
		return cap["slots"], cap["boxesPerSlot"], cap["capacityBoxes"]

	def test_an_empty_bay_is_all_free(self):
		item = self._item("BCF-SL-1", 600, 600)
		bay = self._bay("BCF-SL-01", H_7_8)
		_, _, capacity = self._slots(bay, item)
		self.assertEqual(free_in_new_slots(bay, item, {}), capacity)

	def test_another_batch_cannot_use_the_loose_end_of_a_slot(self):
		item = self._item("BCF-SL-2", 600, 600)
		bay = self._bay("BCF-SL-02", H_7_8)
		slots, per, _ = self._slots(bay, item)
		held = {(item, "B1"): per // 2}  # one slot half full
		self.assertEqual(free_in_new_slots(bay, item, held, batch="B2"), (slots - 1) * per)
		# The same lot may finish its own slot.
		self.assertEqual(free_in_new_slots(bay, item, held, batch="B1"), (slots - 1) * per + (per - per // 2))

	def test_another_category_takes_only_empty_slots(self):
		item = self._item("BCF-SL-3", 600, 600)
		other = self._item("BCF-SL-3B", 600, 600)
		bay = self._bay("BCF-SL-03", H_7_8)
		slots, per, _ = self._slots(bay, item)
		self.assertEqual(free_in_new_slots(bay, item, {(other, "X"): 1}), (slots - 1) * per)

	def test_a_wall_strip_holds_one_stack(self):
		item = self._item("BCF-SL-4", 300, 600)
		other = self._item("BCF-SL-4B", 300, 600)
		create_default_wall_config()
		make_bay("BCF-SL-05", bay_type="main")
		wall = frappe.get_doc("Warehouse", {"custom_bay_code": "BCF-SL-05"})
		wall.custom_bay_type, wall.custom_capacity_boxes = "wall", 8
		self.assertEqual(free_in_new_slots(wall, item, {(other, "X"): 2}), 0)
		self.assertEqual(free_in_new_slots(wall, item, {(item, "X"): 2}), 6)

	def test_putting_another_lot_into_a_partly_filled_slot_is_refused_but_mixing_categories_alone_is_not(self):
		from unittest import mock

		item = self._item("BCF-SL-5", 600, 600)
		bay = self._bay("BCF-SL-04", H_7_8)
		slots, per, _ = self._slots(bay, item)
		lots = [{"itemCode": "BCF-OTHER", "batchNumber": "X", "boxes": per * slots - per // 2, "category": "Marble"}]
		with mock.patch("dms_erp.warehouse.utils.list_stock_lots", return_value=lots):
			issues = validate_allocation("BCF-SL-04", per, "Vitrified", item)
		errors = [i for i in issues if i["level"] == "error"]
		self.assertTrue(errors and "empty slots" in errors[0]["message"])
		self.assertFalse(any("Mixing categories" in i["message"] for i in issues))
		with mock.patch("dms_erp.warehouse.utils.list_stock_lots", return_value=[]):
			self.assertFalse(any(i["level"] == "error" for i in validate_allocation("BCF-SL-04", per, "Vitrified", item)))

	# A floor bay has no stand: no height, short tiles only, and its own pile height and boxes a stack.
	def _floor_bay(self, code, **kwargs):
		create_default_floor_config()
		sizes = {**bay_size_kwargs(), "height_mm": 0, "slot_gap_mm": None, "back_margin_boxes": None, "front_margin_boxes": None, "top_clearance_mm": None}
		return bay_api.create_bay(code=code, bay_type="main", parent_warehouse="", zone="Z", row="R1", bay_config="Floor bay", **{**sizes, **kwargs})

	def test_a_floor_bay_needs_no_height_or_margins(self):
		bay = self._floor_bay("C91")
		self.assertEqual(bay["heightMm"], 0)
		self.assertEqual(bay_api.get_bay_detail("C91")["bayConfigChosen"], "Floor bay")

	def test_a_bay_without_a_floor_configuration_still_needs_its_height(self):
		with self.assertRaises(frappe.ValidationError):
			bay_api.create_bay(code="C92", bay_type="main", parent_warehouse="", zone="Z", row="R1", **{**bay_size_kwargs(), "height_mm": 0})

	def test_a_floor_bay_takes_a_short_tile_and_refuses_a_tall_one(self):
		short, tall = self._item("BCF-FB-1", 300, 600), self._item("BCF-FB-2", 1200, 2400)
		self._floor_bay("C93")
		self.assertFalse(any(i["level"] == "error" for i in validate_allocation("C93", 5, "Vitrified", short)))
		self.assertTrue(any(i["level"] == "error" for i in validate_allocation("C93", 5, "Vitrified", tall)))

	def test_a_floor_bay_is_never_picked_by_height(self):
		create_default_floor_config()
		self.assertNotEqual(config_for_bay(self._bay("BCF-FB-03", H_7_8))["name"], "Floor bay")

	def test_a_floor_rows_boxes_a_stack_replace_the_site_figures(self):
		from dms_erp.warehouse import placement

		settings = {**placement.DEFAULTS, "flat_exceptions": {}, "interlock_per_tier": {}}
		floor = {"applies_to": "floor", "floor_stack_boxes": 20, "floor_max_pile_mm": None, "sizes": []}
		self.assertEqual(placement.plan((300, 600), 100, floor, settings)["stacks"], [20] * 5)
		self.assertEqual(placement.plan((300, 600), 100, None, settings)["stacks"], [25] * 4)

	def test_a_floor_rows_pile_height_limits_the_tiers(self):
		from dms_erp.warehouse import placement

		settings = {**placement.DEFAULTS, "flat_exceptions": {}, "interlock_stack_boxes": 50, "interlock_per_tier": {(300, 600): 8}}
		# 300 mm tiers: 1500 mm is 5 tiers of 8 boxes.
		floor = {"applies_to": "floor", "floor_stack_boxes": None, "floor_max_pile_mm": 1500, "sizes": []}
		self.assertEqual(placement.plan((300, 600), 40, floor, settings)["stacks"], [40])
		self.assertEqual(placement.plan((300, 600), 80, floor, settings)["stacks"], [40, 40])

	def test_a_size_listed_twice_is_refused(self):
		doc = frappe.get_doc("Bay Configuration", "7 ft 8 in stand")
		doc.append("sizes", {"width_mm": 2400, "height_mm": 1200})
		with self.assertRaises(frappe.ValidationError):
			doc.save(ignore_permissions=True)


class TestSeriesWarehouse(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _parent_name(self, code):
		return frappe.db.get_value("Warehouse", default_parent_warehouse(code), "warehouse_name")

	def test_a_and_b_bays_are_in_256_6_and_c_and_d_in_256_7(self):
		for code, warehouse in (("A12", "Godown No 256/6 Kalkere"), ("B6A", "Godown No 256/6 Kalkere"), ("b 10", "Godown No 256/6 Kalkere"), ("C4", "Godown No 256/7 Kalkere"), ("D30 A", "Godown No 256/7 Kalkere")):
			self.assertEqual(self._parent_name(code), warehouse, code)

	def test_other_series_have_no_default(self):
		for code in ("E4", "CP", "ZZ-01"):
			self.assertIsNone(default_parent_warehouse(code), code)

	def test_a_bay_made_without_a_warehouse_goes_to_its_series_building(self):
		kwargs = bay_size_kwargs()
		bay = bay_api.create_bay(code="C77", bay_type="main", parent_warehouse="", zone="Z", row="R1", **kwargs)
		self.assertEqual(bay["warehouse"], "Godown No 256/7 Kalkere")

	def test_a_series_with_no_building_must_be_given_one(self):
		kwargs = bay_size_kwargs()
		with self.assertRaises(frappe.ValidationError):
			bay_api.create_bay(code="E77", bay_type="main", parent_warehouse="", zone="Z", row="R1", **kwargs)
