import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import bay_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay
from dms_erp.warehouse.utils import (
	_large_lot_order,
	is_buffer_code,
	item_fits_buffer,
	normalize_bay_code,
	suggest_bays,
)


def _without_series_rules():
	"""These tests are about buffer bays, with made-up bay codes; the series rules (C and D only) are tested
	in test_placement."""
	frappe.db.delete("Bay Configuration", {"applies_to": "series rule"})


class TestBufferCodes(FrappeTestCase):
	def test_a_code_ending_in_a_after_its_number_is_a_buffer_code(self):
		for code in ("B6A", "C10A", "d5a", "B6 A", " B14 A "):
			self.assertTrue(is_buffer_code(code), code)

	def test_other_codes_are_not(self):
		for code in ("A12", "B6", "A-12", "CP", "A", "TEST-BAY-A", "B6AB"):
			self.assertFalse(is_buffer_code(code), code)

	def test_spaces_are_removed_from_a_code(self):
		self.assertEqual(normalize_bay_code(" B6 A "), "B6A")


class TestBufferBays(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()

	def setUp(self):
		_without_series_rules()

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def test_a_bay_made_as_main_with_an_a_code_becomes_buffer_and_loses_its_space(self):
		bay = make_bay("BUF1 A", bay_type="main")
		self.assertEqual((bay["code"], bay["type"]), ("BUF1A", "buffer"))

	def test_a_type_edited_after_creation_sticks_on_an_a_code(self):
		make_bay("BUF2A", bay_type="main")
		bay = bay_api.update_bay("BUF2A", {"type": "main", "notes": "x"})
		self.assertEqual(bay["type"], "main")

	def test_a_door_bay_becomes_buffer(self):
		make_bay("BUF-DOOR-01", bay_type="main")
		bay = bay_api.update_bay("BUF-DOOR-01", {"isDoorBay": True})
		self.assertEqual((bay["isDoorBay"], bay["type"]), (True, "buffer"))

	def test_a_damage_bay_keeps_its_type_even_at_a_door(self):
		make_bay("BUF-DMG-01", bay_type="damage")
		bay = bay_api.update_bay("BUF-DMG-01", {"isDoorBay": True})
		self.assertEqual(bay["type"], "damage")

	def test_one_buffer_bay_serves_several_mains_and_each_knows_its_nearest_buffer(self):
		main_a = make_bay("BUF-MAIN-A", bay_type="main")
		main_b = make_bay("BUF-MAIN-B", bay_type="main")
		buffer = make_bay("BUF9A", bay_type="buffer")
		bay = bay_api.update_bay("BUF9A", {"linkedMainBays": [main_a["id"], "BUF-MAIN-B"]})
		self.assertEqual(bay["linkedMainBays"], [main_a["id"], main_b["id"]])
		self.assertEqual(bay["linkedMainBay"], main_a["id"])  # the older single-link field: the first
		self.assertEqual(bay_api.get_bay_detail("BUF-MAIN-A")["nearestBuffers"], ["BUF9A"])
		self.assertEqual(bay_api.get_bay_detail("BUF-MAIN-B")["nearestBuffers"], ["BUF9A"])
		self.assertEqual(buffer["linkedMainBays"], [])

	def test_updating_the_list_replaces_it(self):
		main_a = make_bay("BUF-RPL-A", bay_type="main")
		main_b = make_bay("BUF-RPL-B", bay_type="main")
		make_bay("BUF10A", bay_type="buffer")
		bay_api.update_bay("BUF10A", {"linkedMainBays": [main_a["id"]]})
		bay = bay_api.update_bay("BUF10A", {"linkedMainBays": [main_b["id"]]})
		self.assertEqual(bay["linkedMainBays"], [main_b["id"]])
		self.assertEqual(bay_api.get_bay_detail("BUF-RPL-A")["nearestBuffers"], [])

	def test_only_a_buffer_bay_can_serve_main_bays_and_only_main_bays_can_be_served(self):
		main = make_bay("BUF-ONLY-M", bay_type="main")
		other = make_bay("BUF-ONLY-N", bay_type="main")
		buffer = make_bay("BUF11A", bay_type="buffer")
		with self.assertRaises(frappe.ValidationError):
			bay_api.update_bay("BUF-ONLY-N", {"linkedMainBays": [main["id"]]})
		with self.assertRaises(frappe.ValidationError):
			bay_api.update_bay("BUF11A", {"linkedMainBays": [buffer["id"]]})
		self.assertEqual(other["linkedMainBays"], [])

	def test_a_small_lot_goes_to_a_small_lot_bay_then_a_buffer_bay(self):
		make_bay("BUF-SMALL-1", bay_type="main")
		bay_api.update_bay("BUF-SMALL-1", {"takesSmallLots": True})
		result = suggest_bays("Vitrified", 30)
		self.assertEqual(result["smallLotLimit"], 50)
		self.assertEqual(result["split"][0]["bay"]["code"], "BUF-SMALL-1")
		self.assertEqual(result["split"][0]["qty"], 30)
		self.assertEqual(result["unplaced"], 0)

	def test_a_small_lot_with_no_small_lot_or_buffer_room_still_gets_a_main_bay(self):
		make_bay("BUF-FALLBACK-M", bay_type="main")
		result = suggest_bays("Vitrified", 30)
		self.assertEqual(result["unplaced"], 0)
		self.assertTrue(result["split"])

	def test_a_lot_over_the_limit_is_not_treated_as_small(self):
		make_bay("BUF-SMALL-2", bay_type="main")
		bay_api.update_bay("BUF-SMALL-2", {"takesSmallLots": True})
		result = suggest_bays("Vitrified", 51)
		self.assertEqual(result["smallLot"], [])

	def test_the_limit_is_a_setting(self):
		settings = frappe.get_single("DMS Warehouse Settings")
		settings.small_lot_boxes = 80
		settings.save(ignore_permissions=True)
		self.assertEqual(suggest_bays("Vitrified", 60)["smallLotLimit"], 80)


def _entry(bay_id, free, reason="fit"):
	return {"bay": {"id": bay_id}, "free": free, "reason": reason}


class TestLargeLotOrder(FrappeTestCase):
	"""The order a lot over the small-lot limit is put away in, from already-scored suggestions."""

	def test_the_main_bay_that_holds_it_all_comes_first(self):
		main = [_entry("M1", 40), _entry("M2", 500)]
		self.assertEqual([e["bay"]["id"] for e, _r in _large_lot_order(main, 200)], ["M2", "M1"])

	def test_with_none_holding_it_all_the_roomiest_comes_first(self):
		main = [_entry("M1", 60), _entry("M2", 90)]
		self.assertEqual([e["bay"]["id"] for e, _r in _large_lot_order(main, 200)], ["M2", "M1"])

	def test_no_main_bay_means_nothing_to_offer(self):
		self.assertEqual(_large_lot_order([], 80), [])


class TestBufferNeedsShortTilesAndSmallLots(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()

	def setUp(self):
		_without_series_rules()

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _item(self, code, width, height):
		# Inserted here rather than with make_item so the sizes are on it from the start and the HSN code
		# India Compliance asks for (a tile code) is set.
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

	def _buffer(self, code, takes_small=True):
		make_bay(code, bay_type="buffer")
		bay_api.update_bay(code, {"takesSmallLots": takes_small})

	def test_only_a_tile_with_a_known_side_under_four_feet_fits_a_buffer(self):
		self.assertTrue(item_fits_buffer(self._item("BUF-IT-SHORT", 600, 1200)))
		self.assertFalse(item_fits_buffer(self._item("BUF-IT-LONG", 800, 1600)))
		self.assertFalse(item_fits_buffer(self._item("BUF-IT-NOSIZE", 0, 0)))
		self.assertFalse(item_fits_buffer(None))

	def test_a_short_tile_in_a_small_lot_goes_to_the_buffer_bay(self):
		item = self._item("BUF-IT-A", 300, 600)
		self._buffer("BUF30A")
		make_bay("BUF-MAIN-A", bay_type="main")
		result = suggest_bays("Vitrified", 30, "normal", item)
		self.assertIn("BUF30A", [s["bay"]["code"] for s in result["buffer"]])

	def test_a_long_tile_never_goes_to_a_buffer_bay(self):
		item = self._item("BUF-IT-B", 800, 1600)
		self._buffer("BUF31A")
		make_bay("BUF-MAIN-B", bay_type="main")
		result = suggest_bays("Vitrified", 30, "normal", item)
		self.assertNotIn("BUF31A", [s["bay"]["code"] for s in result["split"]])
		self.assertEqual(result["buffer"], [])

	def test_a_big_lot_of_a_short_tile_never_goes_to_a_buffer_bay(self):
		item = self._item("BUF-IT-C", 600, 1200)
		self._buffer("BUF32A")
		make_bay("BUF-MAIN-C", bay_type="main")
		result = suggest_bays("Vitrified", 400, "normal", item)
		self.assertNotIn("BUF32A", [s["bay"]["code"] for s in result["split"]])

	def test_a_buffer_bay_not_ticked_for_small_lots_is_left_out(self):
		item = self._item("BUF-IT-D", 300, 600)
		self._buffer("BUF33A", takes_small=False)
		result = suggest_bays("Vitrified", 30, "normal", item)
		self.assertNotIn("BUF33A", [s["bay"]["code"] for s in result["split"]])
