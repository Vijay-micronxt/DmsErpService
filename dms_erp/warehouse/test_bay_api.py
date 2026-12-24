from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.warehouse import bay_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import bay_size_kwargs, ensure_company, make_bay
from dms_erp.warehouse.utils import (
	bay_capacity_for_item,
	bay_size_label,
	compute_bay_capacity,
)


class TestBayApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_compute_bay_capacity_matches_the_agreed_worked_example(self):
		# 40 x 6 ft bay, 600 mm tile, 1 inch box, 100 mm slot gap, 4 back / 5 front margin.
		result = compute_bay_capacity(12192, 1828.8, 100, 4, 5, tile_width_mm=600, box_thickness_mm=25.4)
		self.assertEqual(result["slots"], 17)  # 17 x 600 + 16 x 100 = 11,800 <= 12,192; 18 would need 12,500
		self.assertEqual(result["lowerStackBoxes"], 72)
		self.assertEqual(result["upperStackBoxes"], 63)
		self.assertEqual(result["boxesPerSlot"], 135)
		self.assertEqual(result["capacityBoxes"], 2295)

	def test_compute_bay_capacity_other_tile_widths_and_a_thicker_box(self):
		def slots(tile):
			return compute_bay_capacity(12192, 1828.8, 100, 4, 5, tile_width_mm=tile)["slots"]

		self.assertEqual((slots(300), slots(600), slots(1200)), (30, 17, 9))
		two_inch = compute_bay_capacity(12192, 1828.8, 100, 4, 5, box_thickness_mm=50.8)
		self.assertEqual((two_inch["lowerStackBoxes"], two_inch["upperStackBoxes"]), (36, 27))
		self.assertEqual(two_inch["capacityBoxes"], 17 * 63)

	def test_a_bays_capacity_follows_the_item_being_stored(self):
		# The 40 x 6 ft bay from the worked example, with each item's own tile width and box thickness.
		bay = frappe._dict(
			custom_length_mm=12192, custom_width_mm=1828.8, custom_height_mm=2438.4, custom_slot_gap_mm=100, custom_back_margin_boxes=4,
			custom_front_margin_boxes=5, custom_capacity_boxes=2295,
		)

		def capacity(tile, thickness):
			with patch("dms_erp.warehouse.utils.item_packing", return_value={"tileWidthMm": tile, "boxThicknessMm": thickness, "boxHeightMm": 1200, "exact": True}):
				return bay_capacity_for_item(bay, "X")

		self.assertEqual(capacity(600, 25.4)["capacityBoxes"], 2295)
		self.assertEqual(capacity(600, 50.8)["capacityBoxes"], 1071)
		self.assertEqual(capacity(300, 25.4)["capacityBoxes"], 4050)
		self.assertEqual(capacity(1200, 25.4)["capacityBoxes"], 1215)

	def test_without_an_item_the_stored_capacity_is_used_and_approximate(self):
		bay = frappe._dict(custom_length_mm=12192, custom_width_mm=1828.8, custom_capacity_boxes=2295)
		result = bay_capacity_for_item(bay, None)
		self.assertEqual((result["capacityBoxes"], result["exact"]), (2295, False))

	def test_stacks_follow_the_bay_height_plus_clearance_over_the_box_height(self):
		def at(box_height, bay_height=2438.4):
			return compute_bay_capacity(12192, 1828.8, 100, 4, 5, bay_height_mm=bay_height, top_clearance_mm=15, box_height_mm=box_height)

		# The worked example: 2,438.4 + 15 = 2,453.4 usable, so two 1,200 mm boxes fit and 17 x 135 = 2,295.
		self.assertEqual((at(1200)["stacks"], at(1200)["capacityBoxes"]), (2, 2295))
		# A taller box leaves room for one stack only: the lower one.
		self.assertEqual((at(1800)["stacks"], at(1800)["boxesPerSlot"]), (1, 72))
		# A box taller than the bay does not fit at all.
		self.assertEqual(at(2500)["capacityBoxes"], 0)
		# A lower bay (7 ft) can't take two 1,200 mm boxes.
		self.assertEqual(at(1200, bay_height=2133.6)["stacks"], 1)
		# The clearance is extra room above the bay, so exactly 6 ft with 3 ft boxes still takes two.
		self.assertEqual(at(914.4, bay_height=1828.8)["stacks"], 2)
		# A box a little taller than the bay (within the clearance) still counts as one stack.
		self.assertEqual(at(1830, bay_height=1828.8)["stacks"], 1)
		# 300 mm boxes: 8 stacks, each further one the size of the upper stack.
		self.assertEqual(at(300)["boxesPerSlot"], 72 + 63 * 7)

	def test_compute_bay_capacity_never_goes_negative(self):
		# Margins bigger than the stack leave no upper stack, not a negative one.
		result = compute_bay_capacity(12192, 100, 100, 4, 5)
		self.assertEqual(result["lowerStackBoxes"], 3)
		self.assertEqual(result["upperStackBoxes"], 0)
		# A bay too short for even one slot has zero capacity.
		self.assertEqual(compute_bay_capacity(300, 1828.8, 100, 4, 5)["capacityBoxes"], 0)

	def test_bay_size_label_is_derived_in_feet(self):
		self.assertEqual(bay_size_label(12192, 1828.8), "40x6")

	def test_create_bay_computes_capacity_and_label_from_the_sizes(self):
		bay = make_bay("TEST-A-01", dimensions="40x6")
		self.assertEqual(bay["capacityBoxes"], 2295)
		self.assertEqual(bay["freeBoxes"], 2295)
		self.assertEqual(bay["occupancyPct"], 0)
		self.assertEqual(bay["dimensions"], "40x6")
		# Millimetres come from feet x 304.8, so allow for float noise in the last digit.
		self.assertAlmostEqual(bay["lengthMm"], 12192, places=2)
		self.assertAlmostEqual(bay["widthMm"], 1828.8, places=2)
		self.assertEqual((bay["slotGapMm"], bay["backMarginBoxes"], bay["frontMarginBoxes"], bay["topClearanceMm"]), (100, 4, 5, 15))

	def test_create_bay_requires_every_size_field(self):
		main_warehouse = next(g["id"] for g in bay_api.list_warehouse_groups() if g["name"] == "Pacific Main — Morbi")
		sizes = bay_size_kwargs("40x6")
		for field in sizes:
			with self.subTest(missing=field), self.assertRaises(frappe.ValidationError):
				bay_api.create_bay(
					code="REQ-A-01", bay_type="main", parent_warehouse=main_warehouse, zone="Z", row="R1",
					**{**sizes, field: None},
				)
		self.assertFalse(frappe.db.exists("Warehouse", {"custom_bay_code": "REQ-A-01"}))

	def test_create_bay_rejects_nonsense_sizes(self):
		main_warehouse = next(g["id"] for g in bay_api.list_warehouse_groups() if g["name"] == "Pacific Main — Morbi")
		for bad in ({"length_mm": 0}, {"width_mm": -5}, {"slot_gap_mm": -1}, {"top_clearance_mm": -1}):
			with self.subTest(bad=bad), self.assertRaises(frappe.ValidationError):
				bay_api.create_bay(
					code="BAD-A-01", bay_type="main", parent_warehouse=main_warehouse, zone="Z", row="R1",
					**{**bay_size_kwargs("40x6"), **bad},
				)

	def test_update_bay_recomputes_capacity_when_a_size_changes(self):
		make_bay("TEST-A-04", dimensions="40x6")
		# Halving the length: (6096 + 100) // 700 = 8 slots -> 8 x 135.
		updated = bay_api.update_bay("TEST-A-04", {"lengthMm": 6096})
		self.assertEqual(updated["capacityBoxes"], 8 * 135)
		self.assertEqual(updated["dimensions"], "20x6")

	def test_update_bay_ignores_a_hand_typed_capacity(self):
		make_bay("TEST-A-05", dimensions="40x6")
		updated = bay_api.update_bay("TEST-A-05", {"capacityBoxes": 5, "dimensions": "1x1"})
		self.assertEqual(updated["capacityBoxes"], 2295)
		self.assertEqual(updated["dimensions"], "40x6")

	def test_list_bay_size_options_offers_the_defaults_and_every_saved_value(self):
		make_bay("TEST-A-06", dimensions="40x6")
		bay_api.update_bay("TEST-A-06", {"slotGapMm": 120, "backMarginBoxes": 3})

		options = bay_api.list_bay_size_options()

		self.assertIn(100, options["slotGapMm"])  # starting default stays on offer
		self.assertIn(120, options["slotGapMm"])  # a value saved on a bay is offered on the next
		self.assertIn(3, options["backMarginBoxes"])
		self.assertIn(4, options["backMarginBoxes"])
		self.assertIn(5, options["frontMarginBoxes"])
		self.assertIn(15, options["topClearanceMm"])
		self.assertIn(12192, options["lengthMm"])

	def test_list_warehouse_groups_returns_the_two_physical_warehouses(self):
		groups = bay_api.list_warehouse_groups()
		names = {g["name"] for g in groups}
		self.assertIn("Pacific Main — Morbi", names)
		self.assertIn("Pacific Buffer — Wankaner", names)

		main = next(g for g in groups if g["name"] == "Pacific Main — Morbi")
		self.assertEqual(main["id"], frappe.db.get_value("Warehouse", {"warehouse_name": "Pacific Main — Morbi"}, "name"))

	def test_create_warehouse_group_adds_a_third_physical_site(self):
		created = bay_api.create_warehouse_group("Pacific Overflow — Rajkot")
		self.assertEqual(created["name"], "Pacific Overflow — Rajkot")

		groups = bay_api.list_warehouse_groups()
		self.assertIn("Pacific Overflow — Rajkot", {g["name"] for g in groups})

		bay = bay_api.create_bay(
			code="OVERFLOW-A-01",
			bay_type="main",
			parent_warehouse=created["id"],
			zone="Zone-O",
			row="R1",
			**bay_size_kwargs("32x6"),
		)
		self.assertEqual(bay["warehouse"], "Pacific Overflow — Rajkot")

	def test_create_warehouse_group_rejects_a_duplicate_name(self):
		with self.assertRaises(frappe.DuplicateEntryError):
			bay_api.create_warehouse_group("Pacific Main — Morbi")

	def test_list_warehouse_groups_search_filters_by_name(self):
		bay_api.create_warehouse_group("Pacific Search Test — Junagadh")

		found = bay_api.list_warehouse_groups(search="Search Test")
		self.assertEqual({g["name"] for g in found}, {"Pacific Search Test — Junagadh"})

		self.assertNotIn("Pacific Search Test — Junagadh", {g["name"] for g in bay_api.list_warehouse_groups(search="Morbi")})

	def test_create_bay_grid_creates_sequential_codes(self):
		main_warehouse = next(g["id"] for g in bay_api.list_warehouse_groups() if g["name"] == "Pacific Main — Morbi")
		result = bay_api.create_bay_grid(
			prefix="GRID",
			count=3,
			start_at=1,
			bay_type="main",
			parent_warehouse=main_warehouse,
			zone="Zone-G",
			**bay_size_kwargs("32x6"),
		)
		self.assertEqual(result["created"], 3)
		for code in ("GRID-01", "GRID-02", "GRID-03"):
			self.assertTrue(frappe.db.exists("Warehouse", {"custom_bay_code": code}))

	def test_update_bay_patches_status_and_categories(self):
		make_bay("TEST-A-02")
		updated = bay_api.update_bay("TEST-A-02", {"status": "reserved", "suitableCategories": ["Wall Tiles", "Floor Tiles"]})
		self.assertEqual(updated["status"], "reserved")
		self.assertEqual(updated["suitableCategories"], ["Wall Tiles", "Floor Tiles"])

	def test_write_requires_warehouse_or_management_role(self):
		make_bay("TEST-A-03")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			bay_api.update_bay("TEST-A-03", {"status": "blocked"})

	def _sign_in_with(self, role: str, email: str):
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role}).insert(ignore_permissions=True)
		if not frappe.db.exists("User", email):
			frappe.get_doc({"doctype": "User", "email": email, "first_name": "Bay", "send_welcome_email": 0}).insert(ignore_permissions=True)
		frappe.get_doc("User", email).add_roles(role)
		frappe.set_user(email)

	def test_only_a_system_manager_may_change_bays(self):
		make_bay("TEST-A-90")
		for role in ("DMS Warehouse", "DMS Management"):
			with self.subTest(role=role):
				self._sign_in_with(role, f"bay.{role.split()[-1].lower()}@test.example")
				with self.assertRaises(frappe.PermissionError):
					bay_api.update_bay("TEST-A-90", {"zone": "Elsewhere"})
				with self.assertRaises(frappe.PermissionError):
					bay_api.delete_bay("TEST-A-90")
				frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Warehouse", {"custom_bay_code": "TEST-A-90"}, "custom_zone"), "Z")

	def test_a_desk_save_of_a_bay_is_refused_for_warehouse_and_management(self):
		make_bay("TEST-A-91")
		name = frappe.db.get_value("Warehouse", {"custom_bay_code": "TEST-A-91"}, "name")
		self._sign_in_with("DMS Warehouse", "bay.desk@test.example")
		bay = frappe.get_doc("Warehouse", name)
		bay.custom_zone = "Changed in Desk"
		with self.assertRaises(frappe.PermissionError):
			bay.save()
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Warehouse", name, "custom_zone"), "Z")

	def test_bay_configurations_can_be_viewed_and_changed_by_warehouse_and_management(self):
		from dms_erp.warehouse import bay_config_api

		for role, email in (("DMS Warehouse", "bay.cfgview@test.example"), ("DMS Management", "bay.cfgmgmt@test.example")):
			frappe.set_user("Administrator")
			self._sign_in_with(role, email)
			self.assertIsInstance(bay_config_api.list_bay_configs(), list)
			# Past the permission check: the row does not exist, which is a different error.
			with self.assertRaises(frappe.DoesNotExistError):
				bay_config_api.update_bay_config("anything", {})

	def test_bay_configurations_cannot_be_changed_by_sales(self):
		from dms_erp.warehouse import bay_config_api

		self._sign_in_with("DMS Sales", "bay.cfgsalesw@test.example")
		with self.assertRaises(frappe.PermissionError):
			bay_config_api.update_bay_config("anything", {})
		with self.assertRaises(frappe.PermissionError):
			bay_config_api.delete_bay_config("anything")

	def test_bay_configurations_are_not_viewable_by_sales(self):
		from dms_erp.warehouse import bay_config_api

		self._sign_in_with("DMS Sales", "bay.cfgsales@test.example")
		with self.assertRaises(frappe.PermissionError):
			bay_config_api.list_bay_configs()

	def test_list_bays_is_paginated_and_searchable(self):
		for code in ("PAGE-B-01", "PAGE-B-02", "PAGE-B-03"):
			make_bay(code)

		page = bay_api.list_bays(search="PAGE-B-", limit=2, offset=0)
		self.assertEqual(page["total"], 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)

		next_page = bay_api.list_bays(search="PAGE-B-", limit=2, offset=2)
		self.assertEqual(len(next_page["items"]), 1)

		found = bay_api.list_bays(search="PAGE-B-02")
		self.assertEqual(found["total"], 1)
		self.assertEqual(found["items"][0]["code"], "PAGE-B-02")

	def test_list_all_bays_returns_the_full_unpaginated_set(self):
		for code in ("ALL-B-01", "ALL-B-02", "ALL-B-03"):
			make_bay(code)

		codes = {b["code"] for b in bay_api.list_all_bays(search="ALL-B-")}
		self.assertEqual(codes, {"ALL-B-01", "ALL-B-02", "ALL-B-03"})

	def test_create_bay_accepts_a_linked_main_bay(self):
		main = make_bay("LINK-MAIN-01", bay_type="main")
		buffer_bay = bay_api.create_bay(
			code="LINK-BUF-01",
			bay_type="buffer",
			parent_warehouse=frappe.db.get_value("Warehouse", main["id"], "parent_warehouse"),
			zone="Zone-A",
			row="R1",
			linked_main_bay=main["id"],
			**bay_size_kwargs("36x8"),
		)
		self.assertEqual(buffer_bay["linkedMainBay"], main["id"])

	def test_create_bay_rejects_a_linked_main_bay_that_is_not_type_main(self):
		buffer_target = make_bay("LINK-NOTMAIN-01", bay_type="buffer")
		with self.assertRaises(frappe.ValidationError):
			bay_api.create_bay(
				code="LINK-BUF-02",
				bay_type="buffer",
				parent_warehouse=frappe.db.get_value("Warehouse", buffer_target["id"], "parent_warehouse"),
				zone="Zone-A",
				row="R1",
				linked_main_bay=buffer_target["id"],
				**bay_size_kwargs("36x8"),
			)

	def test_update_bay_sets_and_rejects_linked_main_bay(self):
		main = make_bay("LINK-MAIN-02", bay_type="main")
		buffer_bay = make_bay("LINK-BUF-03", bay_type="buffer")

		updated = bay_api.update_bay("LINK-BUF-03", {"linkedMainBay": main["id"]})
		self.assertEqual(updated["linkedMainBay"], main["id"])

		with self.assertRaises(frappe.ValidationError):
			bay_api.update_bay("LINK-BUF-03", {"linkedMainBay": buffer_bay["id"]})

	def test_list_bays_filters_by_type_status_and_parent_warehouse(self):
		main_warehouse = next(g["id"] for g in bay_api.list_warehouse_groups() if g["name"] == "Pacific Main — Morbi")
		buffer_warehouse = next(g["id"] for g in bay_api.list_warehouse_groups() if g["name"] == "Pacific Buffer — Wankaner")

		make_bay("FILTER-MAIN-01", bay_type="main", parent_warehouse=main_warehouse)
		make_bay("FILTER-BUFFER-01", bay_type="buffer", parent_warehouse=buffer_warehouse)
		bay_api.update_bay("FILTER-MAIN-01", {"status": "reserved"})

		by_type = bay_api.list_bays(bay_type="buffer", search="FILTER-")
		self.assertEqual({b["code"] for b in by_type["items"]}, {"FILTER-BUFFER-01"})

		by_status = bay_api.list_bays(status="reserved", search="FILTER-")
		self.assertEqual({b["code"] for b in by_status["items"]}, {"FILTER-MAIN-01"})

		by_parent = bay_api.list_bays(parent_warehouse=buffer_warehouse, search="FILTER-")
		self.assertEqual({b["code"] for b in by_parent["items"]}, {"FILTER-BUFFER-01"})


class TestBayUnitsApi(FrappeTestCase):
	"""A bay's sizes are stored in millimetres whatever unit they were entered in; the unit is remembered
	per field so the bay opens the way its owner wrote it."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()

	def tearDown(self):
		frappe.set_user("Administrator")

	def _main(self):
		return next(g["id"] for g in bay_api.list_warehouse_groups() if g["name"] == "Pacific Main — Morbi")

	def _create(self, code, units=None, **sizes):
		return bay_api.create_bay(
			code=code, bay_type="main", parent_warehouse=self._main(), zone="Z", row="R1",
			**{**bay_size_kwargs("40x6"), **sizes}, units=units,
		)

	def test_a_bay_made_without_units_opens_in_feet_and_millimetres(self):
		bay = self._create("UNIT-A-01")
		self.assertEqual(bay["units"], {"length": "ft", "width": "ft", "height": "ft", "slotGap": "mm", "topClearance": "mm"})
		self.assertEqual(bay["sizeLabel"], "40x6 ft")

	def test_each_size_keeps_the_unit_it_was_entered_in(self):
		units = {"length": "m", "width": "inch", "height": "ft", "slotGap": "cm", "topClearance": "inch"}
		bay = self._create("UNIT-A-02", units=units)
		self.assertEqual(bay["units"], units)
		self.assertEqual(bay["sizeLabel"], "12.192 m x 72 in")
		# what is stored did not change with the unit: still millimetres
		self.assertAlmostEqual(bay["lengthMm"], 12192, places=2)
		self.assertAlmostEqual(bay["widthMm"], 1828.8, places=2)
		stored = frappe.db.get_value("Warehouse", {"custom_bay_code": "UNIT-A-02"}, ["custom_length_unit", "custom_slot_gap_unit"], as_dict=True)
		self.assertEqual((stored.custom_length_unit, stored.custom_slot_gap_unit), ("m", "cm"))

	def test_a_unit_given_as_json_text_works_too(self):
		bay = self._create("UNIT-A-03", units='{"length": "m"}')
		self.assertEqual(bay["units"]["length"], "m")
		self.assertEqual(bay["units"]["width"], "ft")

	def test_the_same_physical_bay_has_the_same_capacity_in_any_unit(self):
		# 40 x 6 ft typed in feet, in metres and in inches reaches the API as the same millimetres.
		from dms_erp.warehouse.units import to_mm

		capacities, labels = set(), set()
		for n, (length, width, unit) in enumerate(((40, 6, "ft"), (12.192, 1.8288, "m"), (480, 72, "inch"))):
			bay = self._create(
				f"UNIT-A-1{n}", units={"length": unit, "width": unit},
				length_mm=to_mm(length, unit), width_mm=to_mm(width, unit),
			)
			capacities.add(bay["capacityBoxes"])
			labels.add(bay["dimensions"])  # the feet label older screens use
		self.assertEqual(capacities, {2295})
		self.assertEqual(labels, {"40x6"})

	def test_changing_only_the_units_leaves_the_bay_as_it_was(self):
		before = self._create("UNIT-A-04")
		after = bay_api.update_bay("UNIT-A-04", {"units": {"length": "m"}})
		self.assertEqual(after["units"]["length"], "m")
		self.assertEqual(after["units"]["width"], "ft")  # not named, so kept
		self.assertEqual(after["sizeLabel"], "12.192 m x 6 ft")
		for key in ("lengthMm", "widthMm", "heightMm", "slotGapMm", "topClearanceMm", "capacityBoxes", "dimensions"):
			self.assertEqual(after[key], before[key], key)

	def test_changing_a_size_keeps_the_units_it_already_had(self):
		self._create("UNIT-A-05", units={"length": "m"})
		after = bay_api.update_bay("UNIT-A-05", {"lengthMm": 6096})
		self.assertEqual(after["units"]["length"], "m")
		self.assertEqual(after["sizeLabel"], "6.096 m x 6 ft")
		self.assertEqual(after["capacityBoxes"], 8 * 135)

	def test_a_size_and_its_unit_can_change_together(self):
		self._create("UNIT-A-06")
		after = bay_api.update_bay("UNIT-A-06", {"lengthMm": 6096, "units": {"length": "inch"}})
		self.assertEqual(after["sizeLabel"], "240 in x 6 ft")

	def test_an_unknown_unit_or_size_is_refused_and_no_bay_is_made(self):
		for bad in ({"length": "yard"}, {"depth": "ft"}):
			with self.subTest(bad=bad), self.assertRaises(frappe.ValidationError):
				self._create("UNIT-A-07", units=bad)
		self.assertFalse(frappe.db.exists("Warehouse", {"custom_bay_code": "UNIT-A-07"}))
		self._create("UNIT-A-08")
		with self.assertRaises(frappe.ValidationError):
			bay_api.update_bay("UNIT-A-08", {"units": {"width": "furlong"}})

	def test_a_bay_saved_before_units_existed_reads_the_defaults(self):
		self._create("UNIT-A-09", units={"length": "m"})
		for field in ("custom_length_unit", "custom_width_unit", "custom_height_unit", "custom_slot_gap_unit", "custom_top_clearance_unit"):
			frappe.db.set_value("Warehouse", {"custom_bay_code": "UNIT-A-09"}, field, None)
		bay = bay_api.get_bay_detail("UNIT-A-09")
		self.assertEqual(bay["units"], {"length": "ft", "width": "ft", "height": "ft", "slotGap": "mm", "topClearance": "mm"})
		self.assertEqual(bay["sizeLabel"], "40x6 ft")

	def test_a_grid_of_bays_all_get_the_units(self):
		created = bay_api.create_bay_grid(
			prefix="UNITGRID", count=3, start_at=1, bay_type="main", parent_warehouse=self._main(), zone="Z",
			units={"length": "m", "width": "m"}, **bay_size_kwargs("40x6"),
		)
		self.assertEqual(created["created"], 3)
		for n in (1, 2, 3):
			self.assertEqual(bay_api.get_bay_detail(f"UNITGRID-0{n}")["units"]["length"], "m")
