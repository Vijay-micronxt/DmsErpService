from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import dealer_catalog_api as api
from dms_erp.catalog import dealer_codes
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse.test_fixtures import make_dealer


def make_item(item_code, item_group="Vitrified"):
	if frappe.db.exists("Item", item_code):
		frappe.delete_doc("Item", item_code, force=True, ignore_permissions=True)
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": item_code,
			"item_name": item_code,
			"item_group": item_group,
			"stock_uom": "Box",
			"is_stock_item": 1,
		}
	).insert(ignore_permissions=True)


def make_supplier(supplier_name):
	if frappe.db.exists("Supplier", supplier_name):
		return supplier_name
	frappe.get_doc(
		{"doctype": "Supplier", "supplier_name": supplier_name, "supplier_group": "All Supplier Groups"}
	).insert(ignore_permissions=True)
	return supplier_name


def use_settings(cls, enable_all: int, codes: int):
	"""Sets the two dealer-catalog switches for a test class and puts them back afterwards."""
	for field, value in (("enable_all_items_for_dealers", enable_all), ("show_dealer_item_code", codes)):
		before = frappe.db.get_single_value("DMS Sales Settings", field)
		frappe.db.set_single_value("DMS Sales Settings", field, value)
		cls.addClassCleanup(frappe.db.set_single_value, "DMS Sales Settings", field, before)


class TestDealerCatalog(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		setup_catalog()
		setup_pricing()
		# These tests are about switching items on one by one, so they start from "nothing on" and with
		# dealer codes generated; TestEveryItemOnByDefault covers the defaults.
		use_settings(cls, enable_all=0, codes=1)
		cls.item_a = "DCAT-TEST-A"
		cls.item_b = "DCAT-TEST-B"
		make_item(cls.item_a, "Vitrified")
		make_item(cls.item_b, "Wall Tiles")
		cls.dealer = make_dealer("Dealer Catalog Test Dealer")
		cls.supplier = make_supplier("Dealer Catalog Test Supplier")

	def tearDown(self):
		frappe.set_user("Administrator")
		if frappe.db.exists("Dealer Catalog", self.dealer):
			frappe.delete_doc("Dealer Catalog", self.dealer, force=True, ignore_permissions=True)
		for item in (self.item_a, self.item_b):
			frappe.db.delete("Item Customer Detail", {"parent": item, "customer_name": self.dealer})

	def _codes(self, item):
		return frappe.get_all(
			"Item Customer Detail", filters={"parent": item, "customer_name": self.dealer}, fields=["ref_code", "custom_sample_issued"]
		)

	def test_a_dealer_with_nothing_switched_on_can_order_nothing(self):
		# Every item starts off for every dealer; Purchase switches them on dealer by dealer.
		self.assertFalse(api.is_visible(self.dealer, self.item_a))
		self.assertEqual(api.catalog_for(self.dealer), [])

	def test_switching_an_item_on_makes_the_dealers_code_row(self):
		api.set_product_visibility(self.dealer, self.item_a, True)
		code = self._codes(self.item_a)[0]["ref_code"]
		self.assertRegex(code, r"^[A-Z0-9]{3}-\d{4}$")
		self.assertEqual(self._codes(self.item_b), [])
		# Switching it on again does not add a second row.
		api.set_product_visibility(self.dealer, self.item_a, True)
		self.assertEqual(len(self._codes(self.item_a)), 1)

	def test_switching_an_item_off_and_on_keeps_its_code(self):
		api.set_product_visibility(self.dealer, self.item_a, True)
		api.set_product_visibility(self.dealer, self.item_b, True)
		frappe.db.set_value(
			"Item Customer Detail", {"parent": self.item_b, "customer_name": self.dealer}, "ref_code", "DEALER-OWN-CODE"
		)
		first = self._codes(self.item_a)[0]["ref_code"]
		for item in (self.item_a, self.item_b):
			api.set_product_visibility(self.dealer, item, False)
			api.set_product_visibility(self.dealer, item, True)
		self.assertEqual([c["ref_code"] for c in self._codes(self.item_a)], [first])
		self.assertEqual([c["ref_code"] for c in self._codes(self.item_b)], ["DEALER-OWN-CODE"])

	def test_each_item_gets_the_next_number_and_a_placeholder_row_is_filled(self):
		api.set_product_visibility(self.dealer, self.item_a, True)
		first = self._codes(self.item_a)[0]["ref_code"]
		api.set_product_visibility(self.dealer, self.item_b, True)
		second = self._codes(self.item_b)[0]["ref_code"]
		self.assertEqual(int(second[-4:]), int(first[-4:]) + 1)
		frappe.db.set_value(
			"Item Customer Detail", {"parent": self.item_b, "customer_name": self.dealer}, "ref_code", self.item_b
		)
		api.set_product_visibility(self.dealer, self.item_b, True)
		self.assertEqual(self._codes(self.item_b)[0]["ref_code"], second)

	def test_a_category_switch_makes_a_code_row_for_each_item(self):
		api.set_category_visibility(self.dealer, "Vitrified", True)
		self.assertEqual(len(self._codes(self.item_a)), 1)
		self.assertEqual(self._codes(self.item_b), [])

	def test_browsable_catalog_for_includes_unassigned_items(self):
		# ISS-2026-00644: browsable_catalog_for ignores assignment entirely -- a
		# restricted dealer still sees every sellable item through this one.
		api.set_product_visibility(self.dealer, self.item_a, True)
		self.assertNotIn(self.item_b, api.catalog_for(self.dealer))
		self.assertIn(self.item_a, api.browsable_catalog_for(self.dealer))
		self.assertIn(self.item_b, api.browsable_catalog_for(self.dealer))

	def test_browsable_catalog_for_still_excludes_pulled_back_items(self):
		frappe.db.set_value("Item", self.item_a, "custom_discontinuation_status", "Pulled Back")
		try:
			self.assertNotIn(self.item_a, api.browsable_catalog_for(self.dealer))
			self.assertIn(self.item_b, api.browsable_catalog_for(self.dealer))
		finally:
			frappe.db.set_value("Item", self.item_a, "custom_discontinuation_status", "Active")

	def test_set_product_visibility_creates_restricted_catalog(self):
		api.set_product_visibility(self.dealer, self.item_a, True)

		self.assertTrue(api.is_visible(self.dealer, self.item_a))
		self.assertFalse(api.is_visible(self.dealer, self.item_b))
		self.assertEqual(api.catalog_for(self.dealer), [self.item_a])

		api.set_product_visibility(self.dealer, self.item_a, False)
		self.assertFalse(api.is_visible(self.dealer, self.item_a))

	def test_hiding_an_item_from_a_dealer_with_nothing_on_changes_nothing(self):
		api.set_product_visibility(self.dealer, self.item_a, False)
		self.assertFalse(api.is_visible(self.dealer, self.item_a))
		self.assertFalse(frappe.db.exists("Dealer Catalog", self.dealer))

	def test_hide_all_category_on_a_dealer_with_nothing_on_changes_nothing(self):
		api.set_category_visibility(self.dealer, "Vitrified", False)
		self.assertFalse(frappe.db.exists("Dealer Catalog", self.dealer))
		self.assertEqual(api.category_coverage(self.dealer, "Vitrified")["visible"], 0)

	def test_visibility_accepts_string_booleans(self):
		# A form-encoded POST delivers "false" as a truthy string.
		api.set_product_visibility(self.dealer, self.item_a, "true")
		api.set_product_visibility(self.dealer, self.item_b, "true")
		api.set_product_visibility(self.dealer, self.item_a, "false")
		self.assertFalse(api.is_visible(self.dealer, self.item_a))
		self.assertTrue(api.is_visible(self.dealer, self.item_b))

	def test_list_catalog_assignments_only_lists_dealers_with_a_catalog(self):
		self.assertNotIn(self.dealer, api.list_catalog_assignments())
		api.set_product_visibility(self.dealer, self.item_a, True)
		self.assertEqual(api.list_catalog_assignments()[self.dealer], [self.item_a])
		api.set_product_visibility(self.dealer, self.item_a, False)
		# An existing-but-empty catalog is still listed -- it means "nothing", not "everything".
		self.assertEqual(api.list_catalog_assignments()[self.dealer], [])

	def test_list_catalog_assignments_sends_star_for_a_dealer_holding_every_item(self):
		api.enable_everything(self.dealer)
		out = api.list_catalog_assignments()
		self.assertEqual(out[self.dealer], "*")
		# One item short of everything goes back to a plain list, so nothing is hidden by the shortcut.
		frappe.db.delete("Dealer Catalog Item", {"parent": self.dealer, "item": self.item_a})
		self.assertIsInstance(api.list_catalog_assignments()[self.dealer], list)
		self.assertNotIn(self.item_a, api.list_catalog_assignments()[self.dealer])

	def test_set_category_visibility_bulk_toggles(self):
		api.set_category_visibility(self.dealer, "Vitrified", True)
		coverage = api.category_coverage(self.dealer, "Vitrified")
		self.assertEqual(coverage["visible"], coverage["total"])
		self.assertTrue(api.is_visible(self.dealer, self.item_a))
		self.assertFalse(api.is_visible(self.dealer, self.item_b))

	def test_write_requires_purchase_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			api.set_product_visibility(self.dealer, self.item_a, True)

	def test_catalog_for_excludes_pulled_back_items_even_when_visible(self):
		api.set_product_visibility(self.dealer, self.item_a, True)
		api.set_product_visibility(self.dealer, self.item_b, True)
		frappe.db.set_value("Item", self.item_b, "custom_discontinuation_status", "Pulled Back")
		try:
			catalog = api.catalog_for(self.dealer)
			self.assertIn(self.item_a, catalog)
			self.assertNotIn(self.item_b, catalog)
			# is_visible is a pure assignment check — unaffected by sellability.
			self.assertTrue(api.is_visible(self.dealer, self.item_b))
		finally:
			frappe.db.set_value("Item", self.item_b, "custom_discontinuation_status", "Active")

	def test_catalog_for_excludes_pulled_back_items_for_unassigned_dealer(self):
		api.set_product_visibility(self.dealer, self.item_a, True)
		frappe.db.set_value("Item", self.item_a, "custom_discontinuation_status", "Pulled Back")
		try:
			self.assertNotIn(self.item_a, api.catalog_for(self.dealer))
		finally:
			frappe.db.set_value("Item", self.item_a, "custom_discontinuation_status", "Active")

	def test_dealer_catalog_export_lists_only_visible_items_with_price(self):
		pricing_api.ensure_price_record(self.item_a, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=self.item_a, final_price=360, reason="Launch")
		api.set_product_visibility(self.dealer, self.item_a, True)

		html = api.dealer_catalog_export(self.dealer, include_price=True)

		self.assertIn(self.item_a, html)
		self.assertNotIn(self.item_b, html)
		self.assertIn("₹360.00", html)
		self.assertIn("price-inclusive format", html)

	def test_dealer_catalog_export_can_omit_price(self):
		pricing_api.ensure_price_record(self.item_a, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=self.item_a, final_price=360, reason="Launch")
		api.set_product_visibility(self.dealer, self.item_a, True)

		html = api.dealer_catalog_export(self.dealer, include_price=False)

		self.assertIn(self.item_a, html)
		self.assertNotIn("₹360.00", html)
		self.assertIn("price-exclusive format", html)

	def test_dealer_catalog_export_includes_the_dealers_own_item_code(self):
		from dms_erp.catalog.api import update_product

		api.set_product_visibility(self.dealer, self.item_a, True)
		# update_product's dealerCodes patch takes the child table's own snake_case row
		# shape directly (dealer/customer_item_code/sample_issued), not the camelCase
		# shape get_product/update_product otherwise return.
		update_product(
			self.item_a,
			{"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "DLR-CODE-1", "sample_issued": False}]},
		)

		html = api.dealer_catalog_export(self.dealer, include_price=False)

		self.assertIn("DLR-CODE-1", html)

	def test_dealer_catalog_export_escapes_item_name(self):
		frappe.db.set_value("Item", self.item_a, "item_name", "Statuario <script>alert(1)</script>")
		api.set_product_visibility(self.dealer, self.item_a, True)

		html = api.dealer_catalog_export(self.dealer, include_price=False)

		self.assertNotIn("<script>", html)
		self.assertIn("&lt;script&gt;", html)

	def test_dealer_catalog_export_shows_every_image_with_its_type(self):
		# BRD C.14.1: product, application/room and additional images, not just the primary.
		api.set_product_visibility(self.dealer, self.item_a, True)
		doc = frappe.get_doc("Item", self.item_a)
		doc.set("custom_images", [])
		doc.append("custom_images", {"image": "/files/room.jpg", "image_type": "Application", "is_primary": 0})
		doc.append("custom_images", {"image": "/files/main.jpg", "image_type": "Product", "is_primary": 1})
		doc.append("custom_images", {"image": "https://cdn.example.com/extra.jpg", "image_type": "Additional", "is_primary": 0})
		doc.save(ignore_permissions=True)

		html = api.dealer_catalog_export(self.dealer, include_price=False)

		main, room, extra = (html.find(s) for s in ("main.jpg", "room.jpg", "extra.jpg"))
		self.assertTrue(0 < main < room < extra, "primary first, then the rest in order")
		self.assertIn(frappe.utils.get_url("/files/main.jpg"), html)  # relative paths made absolute
		self.assertIn("https://cdn.example.com/extra.jpg", html)  # absolute URLs left alone
		for caption in ("Product", "Room", "More"):
			self.assertIn(f"<figcaption>{caption}</figcaption>", html)

	def test_dealer_catalog_export_handles_an_empty_catalog(self):
		# an actually-empty (not merely unassigned) Dealer Catalog -- add then remove
		# the one item so the record exists with items=[], unlike the fallback-to-full
		# behavior an unassigned dealer gets.
		api.set_product_visibility(self.dealer, self.item_a, True)
		api.set_product_visibility(self.dealer, self.item_a, False)

		html = api.dealer_catalog_export(self.dealer, include_price=True)

		self.assertIn("No items are currently visible", html)


class TestEveryItemOnByDefault(FrappeTestCase):
	"""Client decision, 30 Dec 2026: every item is enabled for every dealer until staff switch it off, and
	a dealer code exists only while "Generate Dealer Code" is ticked."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		setup_catalog()
		setup_pricing()
		use_settings(cls, enable_all=1, codes=0)
		cls.item_a = "DCAT-DEFAULT-A"
		make_item(cls.item_a, "Vitrified")

	def tearDown(self):
		# Tests switch these two settings; each starts from the class's own (default on, codes off).
		frappe.db.set_single_value("DMS Sales Settings", "show_dealer_item_code", 0)

	def _dealer(self, name):
		dealer = make_dealer(name)
		self.addCleanup(lambda: frappe.db.exists("Dealer Catalog", dealer) and frappe.delete_doc("Dealer Catalog", dealer, force=True, ignore_permissions=True))
		return dealer

	def _codes(self, item, dealer):
		return frappe.get_all("Item Customer Detail", filters={"parent": item, "customer_name": dealer}, pluck="ref_code")

	def test_a_new_dealer_can_order_every_item(self):
		dealer = self._dealer("Default Catalog Dealer")
		self.assertTrue(api.is_visible(dealer, self.item_a))
		self.assertIn(self.item_a, api.catalog_for(dealer))
		self.assertEqual(api.category_coverage(dealer, "Vitrified")["visible"], api.category_coverage(dealer, "Vitrified")["total"])

	def test_a_new_item_reaches_a_dealer_who_already_has_a_catalog(self):
		dealer = self._dealer("Default Catalog Dealer Two")
		make_item("DCAT-DEFAULT-LATER", "Vitrified")
		self.assertTrue(api.is_visible(dealer, "DCAT-DEFAULT-LATER"))
		self.assertEqual(frappe.db.count("Dealer Catalog Item", {"parent": dealer, "item": "DCAT-DEFAULT-LATER"}), 1)

	def test_hiding_one_item_leaves_the_rest_on(self):
		dealer = self._dealer("Default Catalog Dealer Three")
		before = len(api.catalog_for(dealer))
		api.set_product_visibility(dealer, self.item_a, False)
		self.assertFalse(api.is_visible(dealer, self.item_a))
		self.assertEqual(len(api.catalog_for(dealer)), before - 1)

	def test_hiding_from_a_dealer_who_has_no_catalog_yet_still_leaves_the_rest_on(self):
		dealer = self._dealer("Default Catalog Dealer Four")
		frappe.delete_doc("Dealer Catalog", dealer, force=True, ignore_permissions=True)
		api.set_product_visibility(dealer, self.item_a, False)
		self.assertFalse(api.is_visible(dealer, self.item_a))
		self.assertTrue(len(api.catalog_for(dealer)) > 0)

	def test_switching_the_default_off_gives_a_new_dealer_nothing(self):
		self.addCleanup(frappe.db.set_single_value, "DMS Sales Settings", "enable_all_items_for_dealers", 1)
		frappe.db.set_single_value("DMS Sales Settings", "enable_all_items_for_dealers", 0)
		dealer = self._dealer("Default Catalog Dealer Five")
		self.assertFalse(frappe.db.exists("Dealer Catalog", dealer))
		self.assertEqual(api.catalog_for(dealer), [])

	def test_no_dealer_code_is_made_while_the_setting_is_off(self):
		dealer = self._dealer("Default Catalog Dealer Six")
		api.set_product_visibility(dealer, self.item_a, True)
		self.assertEqual(self._codes(self.item_a, dealer), [])

	def test_the_code_is_made_and_shown_once_the_setting_is_on(self):
		dealer = self._dealer("Default Catalog Dealer Seven")
		frappe.db.set_single_value("DMS Sales Settings", "show_dealer_item_code", 1)
		api.set_product_visibility(dealer, self.item_a, True)
		code = self._codes(self.item_a, dealer)[0]
		self.assertRegex(code, r"^[A-Z0-9]{3}-\d{4}$")
		self.assertIn(code, api.dealer_catalog_export(dealer, include_price=False))

	def test_ticking_the_setting_makes_the_codes_that_were_skipped(self):
		dealer = self._dealer("Default Catalog Dealer Eight")
		self.assertEqual(self._codes(self.item_a, dealer), [])
		frappe.db.set_single_value("DMS Sales Settings", "show_dealer_item_code", 1)
		# It commits per dealer, which would keep this test's rows past its rollback.
		with patch("frappe.db.commit"):
			dealer_codes.generate_for_all_dealers([dealer])
			self.assertEqual(len(self._codes(self.item_a, dealer)), 1)
			first = self._codes(self.item_a, dealer)
			dealer_codes.generate_for_all_dealers([dealer])
		self.assertEqual(self._codes(self.item_a, dealer), first)

	def test_an_existing_code_is_hidden_from_the_export_while_the_setting_is_off(self):
		dealer = self._dealer("Default Catalog Dealer Nine")
		frappe.db.set_single_value("DMS Sales Settings", "show_dealer_item_code", 1)
		api.set_product_visibility(dealer, self.item_a, True)
		code = self._codes(self.item_a, dealer)[0]
		frappe.db.set_single_value("DMS Sales Settings", "show_dealer_item_code", 0)
		html = api.dealer_catalog_export(dealer, include_price=False)
		self.assertIn(self.item_a, html)
		self.assertNotIn(code, html)
