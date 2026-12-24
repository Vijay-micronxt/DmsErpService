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

	# Stacking (flat, interlocked) belongs to floor bays: a stand bay holds a tile standing, so it takes the sizes its
	# row lists and nothing else, however short the tile is.
	def test_a_short_tile_is_refused_in_a_stand_bay_that_does_not_list_it(self):
		# Client report: a 300x1200 tile was accepted into a 10 ft bay with no warning.
		item = self._item("BCF-FL-1", 300, 1200)
		for code, height in (("BCF-TALL-01", 3124.2), ("BCF-LOW-01", H_7_8)):
			self._bay(code, height)
			issues = validate_allocation(code, 5, "Vitrified", item)
			self.assertTrue(any(i["level"] == "error" and "300 x 1200" in i["message"] for i in issues), code)
		offered = {s["bay"]["code"] for s in suggest_bays("Vitrified", 5, "normal", item)["main"]}
		self.assertNotIn("BCF-TALL-01", offered)
		self.assertNotIn("BCF-LOW-01", offered)

	def test_a_size_the_tall_row_lists_is_still_taken(self):
		item = self._item("BCF-FL-5", 1200, 2400)
		self._bay("BCF-TALL-04", 3124.2)
		self.assertFalse(any(i["level"] == "error" for i in validate_allocation("BCF-TALL-04", 5, "Vitrified", item)))

	def test_a_stand_bay_gives_no_stacking_instruction(self):
		item = self._item("BCF-FL-6", 600, 1200)
		self._bay("BCF-STAND-IN", H_7_8)
		split = suggest_bays("Vitrified", 5, "normal", item)["split"]
		self.assertTrue(split)
		self.assertTrue(all(row["placement"] is None for row in split if row["bay"]["code"] == "BCF-STAND-IN"))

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

		item = self._item("BCF-SL-5", 600, 1200)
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

	def test_a_bay_with_ticked_categories_refuses_other_categories(self):
		item = self._item("BCF-CAT-1", 600, 600)
		make_bay("BCF-CAT-01", categories=["Marble"])
		make_bay("BCF-CAT-02")
		issues = validate_allocation("BCF-CAT-01", 1, "Vitrified", item)
		self.assertTrue(any(i["level"] == "error" and "reserved for Marble" in i["message"] for i in issues))
		self.assertFalse(any("reserved for" in i["message"] for i in validate_allocation("BCF-CAT-01", 1, "Marble", item)))
		# No categories ticked: any category.
		self.assertFalse(any("reserved for" in i["message"] for i in validate_allocation("BCF-CAT-02", 1, "Vitrified", item)))

	# A floor bay has no stand: no height, short tiles only, and its own pile height and boxes a stack.
	def _floor_bay(self, code, **kwargs):
		create_default_floor_config()
		sizes = {**bay_size_kwargs(), "height_mm": 0, "slot_gap_mm": None, "back_margin_boxes": None, "front_margin_boxes": None, "top_clearance_mm": None}
		return bay_api.create_bay(code=code, bay_type="main", parent_warehouse="", zone="Z", row="R1", bay_config="Floor bay: flat", **{**sizes, **kwargs})

	def test_a_floor_bay_uses_its_interlocked_or_flat_row_by_tile_size(self):
		from dms_erp.warehouse import placement

		self._floor_bay("C93")
		frappe.db.set_value("Bay Configuration", "Floor bay: interlocked", "floor_stack_boxes", 24)
		frappe.db.set_value("Bay Configuration", "Floor bay: flat", "floor_stack_boxes", 40)
		config = config_for_bay(frappe.get_doc("Warehouse", {"custom_bay_code": "C93"}))
		self.assertEqual({r["floor_method"] for r in config["floor_rows"]}, {"Interlocked", "Flat"})
		settings = placement.placement_settings()
		self.assertEqual(placement.stack_limit((400, 400), config, settings)[:2], (placement.INTERLOCK, 24))
		self.assertEqual(placement.stack_limit((600, 1200), config, settings)[:2], (placement.FLAT, 40))
		# A size in the Flat row's own list is flat with that limit, even though it is narrow.
		frappe.db.set_value("Bay Configuration", "Floor bay: flat", "floor_size_limits", "300x400=12")
		config = config_for_bay(frappe.get_doc("Warehouse", {"custom_bay_code": "C93"}))
		self.assertEqual(placement.stack_limit((300, 400), config, settings)[:2], (placement.FLAT, 12))

	def test_tiles_under_the_interlock_size_go_only_to_floor_bays(self):
		# 600x600 is a floor-bay tile (under 610 mm) whatever a stand row lists: no series letters are involved.
		item = self._item("BCF-HOME-1", 600, 600)
		self._bay("BCF-HOME-S1", H_6_4)
		self._floor_bay("C96")
		offered = {s["bay"]["code"] for s in suggest_bays("Vitrified", 10, "normal", item)["main"]}
		self.assertIn("C96", offered)
		self.assertNotIn("BCF-HOME-S1", offered)
		issues = validate_allocation("BCF-HOME-S1", 10, "Vitrified", item)
		self.assertTrue(any(i["level"] == "warning" and "floor bay" in i["message"] for i in issues))

	def test_a_size_a_stand_row_lists_goes_only_to_stand_bays(self):
		item = self._item("BCF-HOME-2", 600, 1200)
		self._bay("BCF-HOME-S2", H_7_8)
		self._floor_bay("C97")
		offered = {s["bay"]["code"] for s in suggest_bays("Vitrified", 10, "normal", item)["main"]}
		self.assertIn("BCF-HOME-S2", offered)
		self.assertNotIn("C97", offered)

	def test_a_short_size_no_stand_row_lists_goes_to_floor_bays(self):
		item = self._item("BCF-HOME-3", 200, 1200)
		self._bay("BCF-HOME-S3", H_7_8)
		self._floor_bay("C98")
		offered = {s["bay"]["code"] for s in suggest_bays("Vitrified", 10, "normal", item)["main"]}
		self.assertIn("C98", offered)
		self.assertNotIn("BCF-HOME-S3", offered)

	def test_a_buffer_bay_is_created_with_no_height(self):
		create_default_floor_config()
		sizes = {**bay_size_kwargs(), "height_mm": None, "slot_gap_mm": None, "back_margin_boxes": None, "front_margin_boxes": None, "top_clearance_mm": None}
		bay = bay_api.create_bay(code="C96A", bay_type="buffer", parent_warehouse="", zone="Z", row="R1", **sizes)
		self.assertEqual((bay["placement"], bay["heightMm"]), ("floor", 0))
		self.assertGreater(bay["capacityBoxes"], 0)

	def test_a_floor_bay_needs_no_height_or_margins(self):
		bay = self._floor_bay("C91")
		self.assertEqual(bay["heightMm"], 0)
		self.assertEqual(bay_api.get_bay_detail("C91")["bayConfigChosen"], "Floor bay: flat")

	def test_a_bay_without_a_floor_configuration_still_needs_its_height(self):
		with self.assertRaises(frappe.ValidationError):
			bay_api.create_bay(code="A92", bay_type="main", parent_warehouse="", zone="Z", row="R1", **{**bay_size_kwargs(), "height_mm": 0})

	def test_a_floor_bay_takes_a_short_tile_and_refuses_a_tall_one(self):
		short, tall = self._item("BCF-FB-1", 300, 600), self._item("BCF-FB-2", 1200, 2400)
		self._floor_bay("C93")
		self.assertFalse(any(i["level"] == "error" for i in validate_allocation("C93", 5, "Vitrified", short)))
		self.assertTrue(any(i["level"] == "error" for i in validate_allocation("C93", 5, "Vitrified", tall)))

	def test_a_floor_bay_is_never_picked_by_height(self):
		create_default_floor_config()
		self.assertNotEqual(config_for_bay(self._bay("BCF-FB-03", H_7_8))["name"], "Floor bay: flat")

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

	# C and D are floor bays by default: no height, no margins, sized by the configuration.
	def test_c_and_d_are_floor_bays_and_a_and_b_are_stand_bays(self):
		from dms_erp.warehouse.bay_config import bay_placement

		create_default_floor_config()
		configs = load_configs()
		for code, expected in (("C2", "floor"), ("D37", "floor"), ("A1", "stand"), ("B9", "stand")):
			bay = {"custom_bay_type": "main", "custom_bay_code": code}
			self.assertEqual(bay_placement(bay, configs), expected, code)
		# A buffer bay has no stand, whatever its code; a wall bay has no placement at all.
		self.assertEqual(bay_placement({"custom_bay_type": "buffer", "custom_bay_code": "A6A"}, configs), "floor")
		self.assertIsNone(bay_placement({"custom_bay_type": "wall", "custom_bay_code": "A1W"}, configs))

	def test_a_bay_can_say_stand_or_floor_whatever_its_series(self):
		from dms_erp.warehouse.bay_config import bay_placement

		create_default_floor_config()
		configs = load_configs()
		self.assertEqual(bay_placement({"custom_bay_type": "main", "custom_bay_code": "C2", "custom_bay_placement": "stand"}, configs), "stand")
		self.assertEqual(bay_placement({"custom_bay_type": "main", "custom_bay_code": "A1", "custom_bay_placement": "floor"}, configs), "floor")
		# A configuration picked on the bay wins over what the bay says.
		self.assertEqual(bay_placement({"custom_bay_type": "main", "custom_bay_code": "C2", "custom_bay_placement": "floor", "custom_bay_config": "7 ft 8 in stand"}, configs), "stand")

	def test_a_c_bay_is_made_with_no_height_and_a_stand_c_bay_still_needs_one(self):
		bay = bay_api.create_bay(code="C94", bay_type="main", parent_warehouse="", zone="Z", row="R1", **{**bay_size_kwargs(), "height_mm": 0})
		self.assertEqual((bay["placement"], bay["heightMm"]), ("floor", 0))
		with self.assertRaises(frappe.ValidationError):
			bay_api.create_bay(code="C95", bay_type="main", parent_warehouse="", zone="Z", row="R1", placement="stand", **{**bay_size_kwargs(), "height_mm": 0})

	def test_a_floor_bay_holds_stacks_of_the_tiles_footprint_from_its_configuration(self):
		from dms_erp.warehouse.utils import floor_capacity

		settings = {**__import__("dms_erp.warehouse.placement", fromlist=["x"]).DEFAULTS, "flat_exceptions": {}, "interlock_per_tier": {}}
		bay = {"custom_length_mm": 12192, "custom_width_mm": 1676.4}
		floor = {"applies_to": "floor", "floor_stack_boxes": 20, "floor_max_pile_mm": None, "sizes": []}
		# 400x400 interlocks: a 400 x 400 footprint is 30 x 4 stacks, 20 boxes each.
		got = floor_capacity(bay, (400, 400), floor, settings)
		self.assertEqual((got["slots"], got["boxesPerSlot"], got["capacityBoxes"]), (120, 20, 2400))
		# 600x1200 is flat: stacks across the bay both ways round, the better one counts.
		self.assertEqual(floor_capacity(bay, (600, 1200), floor, settings)["slots"], max(20 * 1, 10 * 2))
		# A tier the warehouse counted wins: 10 boxes x 53 mm = 530 mm is wider than the 400 mm tile, so a stack
		# (tiers turned a right angle) takes a 530 mm square: 23 x 3 stacks, 50 boxes each (5 tiers of 10).
		plain = {"applies_to": "floor", "floor_stack_boxes": None, "floor_max_pile_mm": None, "sizes": []}
		tiered = {**settings, "interlock_stack_boxes": 50, "interlock_per_tier": {(400, 400): 10}}
		packed = floor_capacity(bay, (400, 400), plain, tiered, box_thickness_mm=53)
		self.assertEqual((packed["slots"], packed["boxesPerSlot"], packed["capacityBoxes"]), (23 * 3, 50, 23 * 3 * 50))
		# Counted nothing: a tier is a full layer, 400 / 53 = 7 boxes (371 mm wide), so the stack stays 400 mm square
		# (30 x 4 stacks) and 5 tiers of 7 = 35 boxes.
		full = floor_capacity(bay, (400, 400), plain, {**settings, "interlock_stack_boxes": 50}, box_thickness_mm=53)
		self.assertEqual((full["slots"], full["boxesPerSlot"], full["capacityBoxes"]), (120, 35, 120 * 35))
		# A tile that only stands has no floor capacity.
		self.assertEqual(floor_capacity(bay, (1200, 2400), floor, settings)["capacityBoxes"], 0)

	def test_a_floor_bays_height_and_margins_play_no_part_in_what_it_holds(self):
		item = self._item("BCF-FB-9", 400, 400)
		self._floor_bay("C96", height_mm=1000)
		self._floor_bay("C97", height_mm=3000)
		self.assertEqual(bay_capacity_for_item(get_bay("C96"), item), bay_capacity_for_item(get_bay("C97"), item))

	def test_placement_and_a_picked_configuration_cannot_disagree(self):
		create_default_floor_config()
		with self.assertRaises(frappe.ValidationError):
			bay_api.create_bay(code="C98", bay_type="main", parent_warehouse="", zone="Z", row="R1", placement="floor", bay_config="7 ft 8 in stand", **bay_size_kwargs())
		self._floor_bay("C99")
		# Moving a floor bay to Stand drops its floor pick, and it then needs (and has) a height.
		bay_api.update_bay("C99", {"placement": "stand", "heightMm": 2336.8})
		saved = get_bay("C99")
		self.assertEqual((saved.custom_bay_placement, saved.custom_bay_config), ("stand", None))
		self.assertEqual(config_for_bay(saved)["name"], "7 ft 8 in stand")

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
