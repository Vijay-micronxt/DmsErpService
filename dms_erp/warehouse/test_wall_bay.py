import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import bay_api
from dms_erp.warehouse.bay_config import (
	config_for_bay,
	create_default_bay_configs,
	create_default_wall_config,
	load_configs,
)
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay
from dms_erp.warehouse.utils import (
	bay_capacity_for_item,
	get_bay,
	serialize_bay,
	suggest_bays,
	validate_allocation,
)


class TestWallBay(FrappeTestCase):
	"""The strip between two A or B bays, where a small lot is stacked starting at the wall."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()
		create_default_bay_configs()

	def setUp(self):
		# Per test, not per class: tearDown rolls back, which would take a row made once for the class with it.
		create_default_wall_config()

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _item(self, code, width=300, height=600):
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

	def _wall(self, code="A901W", main="A901"):
		# Made for the item's category so it ranks first among whatever other bays the site has.
		make_bay(main, categories=["Vitrified"])
		make_bay(code, bay_type="wall", categories=["Vitrified"], wall_of=get_bay(main).name)
		return get_bay(code)

	def _wall_config(self):
		return next(c for c in load_configs() if c["applies_to"] == "wall")

	def test_the_wall_configuration_is_seeded_with_the_clients_eight_boxes(self):
		config = self._wall_config()
		self.assertEqual(config["wall_max_boxes"], 8)
		self.assertEqual(config["series"], "A, B")

	def test_a_wall_bay_holds_the_box_limit_without_any_size(self):
		bay = self._wall()
		self.assertEqual(bay.custom_capacity_boxes, 8)
		self.assertEqual(bay_capacity_for_item(bay)["capacityBoxes"], 8)
		self.assertEqual(config_for_bay(bay)["applies_to"], "wall")

	def test_the_limit_is_read_from_the_configuration_so_the_client_can_change_it(self):
		frappe.db.set_value("Bay Configuration", self._wall_config()["name"], "wall_max_boxes", 12)
		self.assertEqual(bay_capacity_for_item(self._wall())["capacityBoxes"], 12)

	def test_a_wall_bay_is_refused_outside_the_series_that_have_one(self):
		make_bay("C901")
		with self.assertRaises(frappe.ValidationError):
			make_bay("C901W", bay_type="wall", wall_of=get_bay("C901").name)

	def test_a_wall_bay_must_belong_to_a_main_bay_and_each_bay_has_only_one(self):
		bay = self._wall()
		with self.assertRaises(frappe.ValidationError):
			make_bay("A902W", bay_type="wall")
		with self.assertRaises(frappe.ValidationError):
			make_bay("A902W", bay_type="wall", wall_of=bay.name)

	def test_the_main_bay_shows_what_is_on_its_wall_space(self):
		wall = self._wall()
		self.assertEqual(serialize_bay(get_bay("A901"))["wallBay"]["capacityBoxes"], 8)
		self.assertEqual(serialize_bay(wall)["wallOf"], "A901")
		self.assertEqual(serialize_bay(get_bay("A901"))["wallBay"]["occupiedBoxes"], 0)
		self.assertIsNone(serialize_bay(wall)["wallBay"])

	def test_wall_bays_are_made_for_every_a_and_b_bay_without_one(self):
		make_bay("A904", categories=["Vitrified"])
		make_bay("B904", categories=["Vitrified"])
		make_bay("C904", categories=["Vitrified"])
		first = bay_api.create_wall_bays()
		self.assertTrue({"A904W", "B904W"} <= set(first["created"]))
		self.assertNotIn("C904W", first["created"])
		self.assertEqual(bay_api.create_wall_bays()["count"], 0)
		self.assertEqual(get_bay("A904W").custom_wall_of, get_bay("A904").name)

	def test_a_wall_configuration_needs_a_box_limit(self):
		with self.assertRaises(frappe.ValidationError):
			frappe.get_doc({"doctype": "Bay Configuration", "config_name": "Wall no limit", "applies_to": "wall", "series": "A"}).insert()

	def test_a_small_lot_is_offered_the_wall_bay_first(self):
		item = self._item("WALL-IT-1")
		self._wall()
		result = suggest_bays("Vitrified", 5, "normal", item)
		self.assertEqual(result["split"][0]["bay"]["code"], "A901W")
		self.assertEqual(result["split"][0]["qty"], 5)
		self.assertIn("wall bay of a901", result["split"][0]["reason"].lower())

	def test_a_lot_bigger_than_the_wall_bay_holds_never_goes_to_it(self):
		item = self._item("WALL-IT-2")
		self._wall()
		result = suggest_bays("Vitrified", 9, "normal", item)
		self.assertNotIn("A901W", [part["bay"]["code"] for part in result["split"]])
		self.assertEqual(result["wall"], [])

	def test_only_the_sizes_listed_on_the_wall_row_are_offered_the_wall_bay(self):
		item = self._item("WALL-IT-3", 300, 600)
		self._wall()
		config = frappe.get_doc("Bay Configuration", self._wall_config()["name"])
		config.append("sizes", {"width_mm": 600, "height_mm": 600})
		config.save()
		result = suggest_bays("Vitrified", 5, "normal", item)
		self.assertEqual(result["wall"], [])
		self.assertTrue(any(i["level"] == "error" for i in validate_allocation("A901W", 5, "Vitrified", item)))

	def test_putting_more_than_the_limit_in_a_wall_bay_is_an_error(self):
		item = self._item("WALL-IT-4")
		self._wall()
		issues = validate_allocation("A901W", 9, "Vitrified", item)
		self.assertTrue(any(i["level"] == "error" and "capacity" in i["message"] for i in issues))
