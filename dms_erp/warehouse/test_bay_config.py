import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import bay_api
from dms_erp.warehouse.bay_config import (
	DEFAULT_CONFIGS,
	config_allows,
	config_for_bay,
	create_default_bay_configs,
	load_configs,
)
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import bay_size_kwargs, ensure_company, make_bay
from dms_erp.warehouse.utils import (
	bay_capacity_for_item,
	default_parent_warehouse,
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
