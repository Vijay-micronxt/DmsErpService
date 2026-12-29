import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import api as catalog_api
from dms_erp.catalog import series_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse.test_fixtures import make_dealer


def make_supplier(supplier_name):
	if frappe.db.exists("Supplier", supplier_name):
		return supplier_name
	frappe.get_doc(
		{"doctype": "Supplier", "supplier_name": supplier_name, "supplier_group": "All Supplier Groups"}
	).insert(ignore_permissions=True)
	return supplier_name


class TestProducts(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		setup_catalog()
		setup_pricing()
		cls.supplier = make_supplier("Product Test Supplier")
		cls.dealer = make_dealer("Product Test Dealer")
		# A default Series for tests that aren't themselves exercising series-related
		# behavior -- create_product now requires one (BRD C.1.1). Kept distinct from
		# "Product Test Series" below, which individual tests create/delete locally
		# with their own attributes to test the fill-in/override behavior itself.
		cls.series = series_api.create_series(series_name="Product Test Default Series", finish="Glossy", pieces_per_box=2)["id"]

	@classmethod
	def tearDownClass(cls):
		if frappe.db.exists("Product Series", "Product Test Default Series"):
			frappe.delete_doc("Product Series", "Product Test Default Series", force=True, ignore_permissions=True)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		for code in (
			"PROD-TEST-A",
			"PROD-TEST-B",
			"PROD-TEST-C",
			"PROD-TEST-D",
			"PROD-TEST-IMG-1",
			"PROD-TEST-IMG-2",
			"PROD-TEST-SUPPLIER",
		):
			if frappe.db.exists("Item Price Proposal", code):
				frappe.delete_doc("Item Price Proposal", code, force=True, ignore_permissions=True)
			if frappe.db.exists("Item", code):
				frappe.delete_doc("Item", code, force=True, ignore_permissions=True)
		if frappe.db.exists("Product Series", "Product Test Series"):
			frappe.delete_doc("Product Series", "Product Test Series", force=True, ignore_permissions=True)

	def test_create_product_creates_item_and_pending_price_proposal(self):
		product = catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
			size="600x1200mm",
			status="Active",
			pieces_per_box=2,
			sqft_per_box=15.5,
			weight_per_box_kg=28,
			lead_time_days=15,
		)

		self.assertEqual(product["code"], "PROD-TEST-A")
		self.assertIsNone(product["dealerPrice"])  # not approved yet
		self.assertTrue(product["isReorderable"])
		self.assertTrue(product["isSellable"])

		price_record = pricing_api.get_price_record("PROD-TEST-A")
		self.assertEqual(price_record["status"], "Pending")

	def test_hsn_code_passes_through_on_create_and_update(self):
		# gst_hsn_code only exists on Item when india_compliance is installed --
		# not the case in this test environment, so this only verifies our own
		# code threads the value through correctly, not that india_compliance's
		# own validation accepts/requires it (untestable here either way).
		product = catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
			hsn_code="69072100",
		)
		self.assertEqual(product["hsnCode"], "69072100")

		updated = catalog_api.update_product("PROD-TEST-A", {"hsnCode": "69072200"})
		self.assertEqual(updated["hsnCode"], "69072200")

	def test_thickness_comes_from_the_series_and_can_be_changed(self):
		series_api.create_series(series_name="Product Test Series", thickness="9mm")
		product = catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref="Product Test Series",
		)
		self.assertEqual(product["thickness"], "9mm")

		updated = catalog_api.update_product("PROD-TEST-A", {"thickness": "8.5mm"})
		self.assertEqual(updated["thickness"], "8.5mm")

	def test_list_item_groups_returns_seeded_leaf_categories_only(self):
		result = catalog_api.list_item_groups()
		names = [g["name"] for g in result["items"]]
		self.assertIn("Vitrified", names)
		self.assertIn("Floor Tiles", names)
		self.assertNotIn("All Item Groups", names)
		self.assertEqual(result["total"], len(names))

		vitrified = next(g for g in result["items"] if g["name"] == "Vitrified")
		self.assertEqual(vitrified["id"], "Vitrified")
		self.assertIsNotNone(vitrified["parentItemGroup"])

	def test_list_item_groups_is_paginated_and_searchable(self):
		page = catalog_api.list_item_groups(limit=2, offset=0)
		self.assertEqual(len(page["items"]), 2)
		self.assertGreaterEqual(page["total"], 4)  # the 4 seeded groups, at least

		found = catalog_api.list_item_groups(search="Vitrified")
		self.assertEqual(found["total"], 1)
		self.assertEqual(found["items"][0]["name"], "Vitrified")

	def test_list_products_is_paginated_and_searchable(self):
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.create_product(
			code="PROD-TEST-B",
			name="Another Product",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		page = catalog_api.list_products(limit=1, offset=0)
		self.assertEqual(len(page["items"]), 1)
		self.assertGreaterEqual(page["total"], 2)

		found = catalog_api.list_products(search="Test Marble Look")
		self.assertEqual(found["total"], 1)
		self.assertEqual(found["items"][0]["code"], "PROD-TEST-A")

		all_products = catalog_api.list_all_products()
		self.assertGreaterEqual(len(all_products), 2)

	def test_list_products_filters_by_category_and_status(self):
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.create_product(
			code="PROD-TEST-B",
			name="Another Product",
			category="Floor Tiles",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product("PROD-TEST-B", {"status": "Pulled Back"})

		vitrified_only = catalog_api.list_products(category="Vitrified")
		codes = {p["code"] for p in vitrified_only["items"]}
		self.assertIn("PROD-TEST-A", codes)
		self.assertNotIn("PROD-TEST-B", codes)

		pulled_back_only = catalog_api.list_products(status="Pulled Back")
		codes = {p["code"] for p in pulled_back_only["items"]}
		self.assertIn("PROD-TEST-B", codes)
		self.assertNotIn("PROD-TEST-A", codes)

	def test_list_products_filters_by_supplier(self):
		other_supplier = make_supplier("Product Test Supplier Two")
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.create_product(
			code="PROD-TEST-B",
			name="Another Product",
			category="Vitrified",
			supplier=other_supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		by_first_supplier = catalog_api.list_products(supplier=self.supplier)
		codes = {p["code"] for p in by_first_supplier["items"]}
		self.assertIn("PROD-TEST-A", codes)
		self.assertNotIn("PROD-TEST-B", codes)

		by_second_supplier = catalog_api.list_products(supplier=other_supplier)
		codes = {p["code"] for p in by_second_supplier["items"]}
		self.assertIn("PROD-TEST-B", codes)
		self.assertNotIn("PROD-TEST-A", codes)

	def test_create_product_requires_purchase_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			catalog_api.create_product(
				code="PROD-TEST-B",
				name="Blocked",
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=100,
				margin_pct=20,
				effective_date="2026-08-01",
				series_ref=self.series,
			)

	def test_create_product_requires_a_series_ref(self):
		with self.assertRaises(frappe.ValidationError):
			catalog_api.create_product(
				code="PROD-TEST-B",
				name="No Series",
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=100,
				margin_pct=20,
				effective_date="2026-08-01",
			)

		with self.assertRaises(frappe.ValidationError):
			catalog_api.create_product(
				code="PROD-TEST-B",
				name="Bogus Series",
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=100,
				margin_pct=20,
				effective_date="2026-08-01",
				series_ref="No Such Series",
			)

	def test_update_product_status_changes_lifecycle_flags(self):
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		updated = catalog_api.update_product("PROD-TEST-A", {"status": "Pulled Back"})
		self.assertFalse(updated["isReorderable"])
		self.assertFalse(updated["isSellable"])

	def test_status_label_is_the_raw_status_when_unconfigured(self):
		"""BRD C.10.5: a fresh site with no DMS Catalog Settings configured is a
		no-op -- statusLabel must equal the real internal status, never a blank or
		a fabricated Pacific-specific string, in both the single-item and bulk
		serialization paths."""
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		updated = catalog_api.update_product("PROD-TEST-A", {"status": "Partially Discontinued"})
		self.assertEqual(updated["statusLabel"], "Partially Discontinued")

		bulk = catalog_api.list_all_products_bulk()
		row = next(p for p in bulk if p["code"] == "PROD-TEST-A")
		self.assertEqual(row["statusLabel"], "Partially Discontinued")

	def test_status_label_uses_the_configured_white_label_wording(self):
		"""White-label config: a client's own wording (e.g. Pacific's BRD C.10.5
		"PDC") overrides the raw internal status in both _serialize and
		_serialize_many, while the internal "status" value itself -- what
		isReorderable/isSellable/filters actually match on -- stays unchanged."""
		settings = frappe.get_single("DMS Catalog Settings")
		settings.append("status_labels", {"status": "Partially Discontinued", "label": "PDC"})
		settings.save(ignore_permissions=True)
		try:
			catalog_api.create_product(
				code="PROD-TEST-A",
				name="Test Marble Look",
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
			)
			updated = catalog_api.update_product("PROD-TEST-A", {"status": "Partially Discontinued"})
			self.assertEqual(updated["status"], "Partially Discontinued")
			self.assertEqual(updated["statusLabel"], "PDC")

			bulk = catalog_api.list_all_products_bulk()
			row = next(p for p in bulk if p["code"] == "PROD-TEST-A")
			self.assertEqual(row["status"], "Partially Discontinued")
			self.assertEqual(row["statusLabel"], "PDC")
		finally:
			settings = frappe.get_single("DMS Catalog Settings")
			settings.status_labels = []
			settings.save(ignore_permissions=True)

	def test_get_status_label_map_covers_every_real_status(self):
		settings = frappe.get_single("DMS Catalog Settings")
		settings.append("status_labels", {"status": "Partially Discontinued", "label": "PDC"})
		settings.save(ignore_permissions=True)
		try:
			label_map = catalog_api.get_status_label_map()
			self.assertEqual(label_map["Partially Discontinued"], "PDC")
			self.assertEqual(label_map["Active"], "Active")  # unconfigured -- raw value, no-op
			self.assertEqual(set(label_map), {"Active", "Partially Discontinued", "Factory Discontinued", "Display Removal Pending", "Pulled Back"})
		finally:
			settings = frappe.get_single("DMS Catalog Settings")
			settings.status_labels = []
			settings.save(ignore_permissions=True)

	def test_approved_price_flows_into_product_listing(self):
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		pricing_api.approve_price(item="PROD-TEST-A", final_price=612, reason="Launch")

		product = catalog_api.get_product("PROD-TEST-A")
		self.assertEqual(product["dealerPrice"], 612)

	def test_available_stock_qty_excludes_damage_and_display_stock(self):
		"""Client finding "stock accuracy" — availableStockQty (BRD C.3.1, now
		available_to_promise: physical stock minus damage/display bay minus
		whatever's already committed to another dealer's own open order) is wired
		onto get_product's response alongside the untouched staff-facing stockQty
		(total_stock_for_item); real coverage of available_to_promise's own logic
		lives in warehouse.test_utils, this just checks the wiring."""
		product = catalog_api.create_product(
			code="PROD-TEST-STOCK",
			name="Test Stock Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		with (
			patch("dms_erp.catalog.api.total_stock_for_item", return_value=18) as total_mock,
			patch("dms_erp.catalog.api.available_to_promise", return_value=15) as available_mock,
		):
			fetched = catalog_api.get_product(product["id"])
		total_mock.assert_called_once_with(product["id"])
		available_mock.assert_called_once_with(product["id"])
		self.assertEqual(fetched["stockQty"], 18)
		self.assertEqual(fetched["availableStockQty"], 15)

	def test_get_excluded_stock_delegates_to_warehouse_utils(self):
		product = catalog_api.create_product(
			code="PROD-TEST-EXCLUDED",
			name="Test Excluded Stock Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		with patch(
			"dms_erp.warehouse.utils.excluded_stock_for_item", return_value=[{"bayType": "damage", "boxes": 3}]
		) as mock:
			rows = catalog_api.get_excluded_stock(product["id"])
		mock.assert_called_once_with(product["id"])
		self.assertEqual(rows, [{"bayType": "damage", "boxes": 3}])

	def test_new_product_has_no_dealer_codes_or_images(self):
		product = catalog_api.create_product(
			code="PROD-TEST-C",
			name="Test Codes/Images Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		self.assertEqual(product["dealerCodes"], [])
		self.assertEqual(product["images"], [])

	def test_update_product_sets_dealer_codes_and_images(self):
		catalog_api.create_product(
			code="PROD-TEST-C",
			name="Test Codes/Images Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		updated = catalog_api.update_product(
			"PROD-TEST-C",
			{
				"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "DLR-CODE-1", "sample_issued": 1}],
				"images": [{"image": "/files/tile.jpg", "image_type": "Product", "is_primary": 1}],
			},
		)

		self.assertEqual(
			updated["dealerCodes"], [{"dealer": self.dealer, "customerItemCode": "DLR-CODE-1", "sampleIssued": True}]
		)
		self.assertEqual(updated["images"], [{"image": "/files/tile.jpg", "imageType": "Product", "isPrimary": True}])

	def test_resolve_dealer_code_finds_the_item_by_the_dealers_own_code(self):
		catalog_api.create_product(
			code="PROD-TEST-C",
			name="Test Codes/Images Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product(
			"PROD-TEST-C", {"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "DLR-CODE-2", "sample_issued": 1}]}
		)

		resolved = catalog_api.resolve_dealer_code(self.dealer, "DLR-CODE-2")
		self.assertEqual(resolved["id"], "PROD-TEST-C")

	def test_resolve_dealer_code_returns_none_for_an_unknown_code(self):
		self.assertIsNone(catalog_api.resolve_dealer_code(self.dealer, "NO-SUCH-CODE"))

	def test_resolve_item_mention_finds_the_code_inside_a_free_text_message(self):
		catalog_api.create_product(
			code="PROD-TEST-M",
			name="Test Mention Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product(
			"PROD-TEST-M", {"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "GVT-6013", "sample_issued": 1}]}
		)

		# Typed exactly as stored, embedded in a sentence.
		self.assertEqual(catalog_api.resolve_item_mention(self.dealer, "GVT-6013 stock hai kya")["id"], "PROD-TEST-M")
		# Space-separated instead of hyphenated -- still resolves via the joined candidates.
		self.assertEqual(catalog_api.resolve_item_mention(self.dealer, "GVT 6013 available?")["id"], "PROD-TEST-M")
		# Concatenated, no separator at all -- recovered via the letter/digit boundary split.
		self.assertEqual(catalog_api.resolve_item_mention(self.dealer, "any GVT6013 in stock")["id"], "PROD-TEST-M")
		# Lowercase, as typed on a phone keyboard.
		self.assertEqual(catalog_api.resolve_item_mention(self.dealer, "gvt6013 milega kya")["id"], "PROD-TEST-M")

	def test_resolve_item_mention_returns_none_when_no_known_code_appears(self):
		self.assertIsNone(catalog_api.resolve_item_mention(self.dealer, "bhai kal wale rate wapas bhej do"))
		self.assertIsNone(catalog_api.resolve_item_mention(self.dealer, ""))

	def _drop_items_named(self, *names):
		"""Items persist across this class's tests, and several of them create an item with
		the same name ("Royal Glassy", "Nordic Oak Glossy"). The resolver then sees a real
		tie between the two copies, which is not what any one of these tests is about."""
		for code in frappe.get_all("Item", filters={"item_name": ["in", names]}, pluck="name"):
			frappe.delete_doc("Item", code, force=True, ignore_permissions=True)

	def test_resolve_item_by_name_tolerates_a_minor_typo(self):
		self._drop_items_named("Royal Glassy")
		catalog_api.create_product(
			code="PROD-TEST-N",
			name="Royal Glassy",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product(
			"PROD-TEST-N", {"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "RG-001", "sample_issued": 1}]}
		)

		for text in ("Royal Glass", "royal glasy", "Royal Glassy"):
			result = catalog_api.resolve_item_by_name(self.dealer, text)
			self.assertEqual(result["status"], "matched")
			self.assertEqual(result["item"]["id"], "PROD-TEST-N")

	def test_resolve_item_by_name_finds_the_name_inside_a_hindi_sentence(self):
		self._drop_items_named("Royal Glassy")
		catalog_api.create_product(
			code="PROD-TEST-HI",
			name="Royal Glassy",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product(
			"PROD-TEST-HI", {"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "RG-002", "sample_issued": 1}]}
		)

		# The item name is typed in Latin script even mid-sentence in Hindi; a typo
		# ("Glossy" for "Glassy") on top of that must still resolve.
		resolved = catalog_api.resolve_item_by_name(
			self.dealer, "Royal Glossy के लिए जाँच कर सकते हैं?"
		)
		self.assertEqual(resolved["status"], "matched")
		self.assertEqual(resolved["item"]["id"], "PROD-TEST-HI")

	def test_resolve_item_by_name_matches_a_substring_of_the_real_item_code(self):
		# A catalog-visible item with no private Item Dealer Code at all -- a dealer
		# routinely types a shortened version of the real item code itself
		# ("RUSTIC-GREY" for "PT-4040-RUSTIC-GREY"), not just the item's name.
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		catalog_api.create_product(
			code="PT-4040-RUSTIC-GREY",
			name="Rustic Grey Parking Tile",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		scoped_dealer = make_dealer("Dealer Catalog Substring Test Dealer")
		_set_product_visibility(scoped_dealer, "PT-4040-RUSTIC-GREY", True)

		for text in ("RUSTIC-GREY", "rustic-grey"):
			result = catalog_api.resolve_item_by_name(scoped_dealer, text)
			self.assertEqual(result["status"], "matched")
			self.assertEqual(result["item"]["id"], "PT-4040-RUSTIC-GREY")

	def test_a_word_in_several_item_names_lists_them_instead_of_picking_one(self):
		# "royal" sits in exactly one item CODE but in the NAME of several -- the old code-only
		# check answered with that one item and the others never came up.
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		for code, name in (
			("ZZR-100", "Zorbal Glossy Tile"),
			("ZZR-200", "Zorbal Matt Tile"),
			("ZORBAL-300", "Plain Tile"),
		):
			catalog_api.create_product(
				code=code,
				name=name,
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
			)
		dealer = make_dealer("Dealer Several Matches Test Dealer")
		for code in ("ZZR-100", "ZZR-200", "ZORBAL-300"):
			_set_product_visibility(dealer, code, True)

		result = catalog_api.resolve_item_by_name(dealer, "zorbal")

		self.assertEqual(result["status"], "ambiguous")
		self.assertEqual(result["total"], 3)
		self.assertEqual({c["id"] for c in result["candidates"]}, {"ZZR-100", "ZZR-200", "ZORBAL-300"})

	def test_an_exact_item_name_wins_over_longer_names_that_contain_it(self):
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		for code, name in (("YYQ-1", "Quillon"), ("YYQ-2", "Quillon Deluxe")):
			catalog_api.create_product(
				code=code,
				name=name,
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
			)
		dealer = make_dealer("Dealer Exact Name Test Dealer")
		for code in ("YYQ-1", "YYQ-2"):
			_set_product_visibility(dealer, code, True)

		result = catalog_api.resolve_item_by_name(dealer, "quillon")

		self.assertEqual(result["status"], "matched")
		self.assertEqual(result["item"]["id"], "YYQ-1")

	def test_an_alternative_item_can_be_set_on_a_normal_item(self):
		# ERPNext needs "Allow Alternative Item" ticked on both items before it will link
		# them; the product form never ticked it, so setting one always failed.
		for code in ("ALT-SRC-1", "ALT-DST-1"):
			catalog_api.create_product(
				code=code,
				name=code,
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
			)
			self.assertFalse(frappe.db.get_value("Item", code, "allow_alternative_item"))

		updated = catalog_api.update_product("ALT-SRC-1", {"altItemId": "ALT-DST-1"})

		self.assertEqual(updated["altItemId"], "ALT-DST-1")
		self.assertTrue(frappe.db.get_value("Item", "ALT-SRC-1", "allow_alternative_item"))
		self.assertTrue(frappe.db.get_value("Item", "ALT-DST-1", "allow_alternative_item"))
		# and it can be cleared again
		self.assertIsNone(catalog_api.update_product("ALT-SRC-1", {"altItemId": None})["altItemId"])

	def test_an_item_can_have_several_alternatives(self):
		codes = ["ALTS-SRC", "ALTS-ONE", "ALTS-TWO", "ALTS-THREE"]
		for code in codes:
			catalog_api.create_product(
				code=code,
				name=code,
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
			)

		updated = catalog_api.update_product("ALTS-SRC", {"altItemIds": ["ALTS-ONE", "ALTS-TWO", "ALTS-THREE"]})

		self.assertEqual(updated["altItemIds"], ["ALTS-ONE", "ALTS-TWO", "ALTS-THREE"])
		# the old single field is the first one, so a screen that reads only that keeps working
		self.assertEqual(updated["altItemId"], "ALTS-ONE")
		# two-way: each alternative lists the source back
		self.assertEqual(catalog_api.get_product("ALTS-TWO")["altItemIds"], ["ALTS-SRC"])
		self.assertEqual(catalog_api.get_product("ALTS-SRC")["altItemIds"], catalog_api._serialize_many(["ALTS-SRC"])[0]["altItemIds"])

		# replacing the list drops the ones left out and keeps the order sent
		updated = catalog_api.update_product("ALTS-SRC", {"altItemIds": ["ALTS-THREE", "ALTS-ONE"]})
		self.assertEqual(updated["altItemIds"], ["ALTS-THREE", "ALTS-ONE"])
		self.assertEqual(catalog_api.get_product("ALTS-TWO")["altItemIds"], [])

		self.assertEqual(catalog_api.update_product("ALTS-SRC", {"altItemIds": []})["altItemIds"], [])

	def test_the_alternatives_list_is_cleaned_before_it_is_saved(self):
		for code in ("ALTC-SRC", "ALTC-ONE"):
			catalog_api.create_product(
				code=code,
				name=code,
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
			)

		# blanks, repeats and the item itself are dropped; a form may send the list as JSON text
		updated = catalog_api.update_product("ALTC-SRC", {"altItemIds": json.dumps(["", "ALTC-ONE", "ALTC-ONE", "ALTC-SRC"])})
		self.assertEqual(updated["altItemIds"], ["ALTC-ONE"])

		with self.assertRaises(frappe.ValidationError):
			catalog_api.update_product("ALTC-SRC", {"altItemIds": ["NO-SUCH-ITEM"]})

	def test_a_very_short_word_does_not_match_the_whole_catalog(self):
		self.assertEqual(catalog_api.resolve_item_by_name(self.dealer, "a"), {"status": "none"})

	def test_resolve_item_by_name_returns_none_for_an_unrelated_or_blank_name(self):
		self.assertEqual(catalog_api.resolve_item_by_name(self.dealer, "something totally unrelated"), {"status": "none"})
		self.assertEqual(catalog_api.resolve_item_by_name(self.dealer, ""), {"status": "none"})

	def test_resolve_item_by_name_matches_an_item_outside_the_dealers_catalog_too(self):
		# ISS-2026-00644: resolve_item_by_name is scoped to browsable_catalog_for --
		# every sellable item, not just this dealer's own Dealer Catalog assignment --
		# so a dealer can be told about (and inquire on) an item they're not
		# assigned, same as the dealer portal's get_catalog/get_item. Only actually
		# *ordering* it stays assignment-gated (comms.flow_api's WhatsApp
		# order-placement path, dealer_portal_api.convert_to_order).
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		catalog_api.create_product(
			code="PROD-TEST-INSIDE",
			name="Inside Catalog Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.create_product(
			code="PROD-TEST-OUTSIDE",
			name="Outside Catalog Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		scoped_dealer = make_dealer("Dealer Catalog Scoped Test Dealer")
		_set_product_visibility(scoped_dealer, "PROD-TEST-INSIDE", True)

		inside = catalog_api.resolve_item_by_name(scoped_dealer, "Inside Catalog Item")
		self.assertEqual(inside["status"], "matched")
		self.assertEqual(inside["item"]["id"], "PROD-TEST-INSIDE")

		outside = catalog_api.resolve_item_by_name(scoped_dealer, "Outside Catalog Item")
		self.assertEqual(outside["status"], "matched")
		self.assertEqual(outside["item"]["id"], "PROD-TEST-OUTSIDE")

	def test_resolve_item_by_name_asks_to_confirm_when_two_items_are_a_close_tie(self):
		self._drop_items_named("Nordic Oak Glossy", "Nordic Oak Matte")
		# BRD C.2.1's own example: "one finish or sub-type mistaken for another" --
		# two items from the same family, a query naming only the shared part must
		# never silently guess which one was meant.
		catalog_api.create_product(
			code="PROD-TEST-GLOSSY",
			name="Nordic Oak Glossy",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.create_product(
			code="PROD-TEST-MATTE",
			name="Nordic Oak Matte",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		scoped_dealer = make_dealer("Ambiguous Match Test Dealer")
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		_set_product_visibility(scoped_dealer, "PROD-TEST-GLOSSY", True)
		_set_product_visibility(scoped_dealer, "PROD-TEST-MATTE", True)

		result = catalog_api.resolve_item_by_name(scoped_dealer, "Nordic Oak")

		self.assertEqual(result["status"], "ambiguous")
		candidate_ids = {c["id"] for c in result["candidates"]}
		self.assertEqual(candidate_ids, {"PROD-TEST-GLOSSY", "PROD-TEST-MATTE"})

	def test_resolve_item_by_name_asks_to_confirm_on_a_low_confidence_single_match(self):
		self._drop_items_named("Nordic Oak Glossy", "Nordic Oak Matte")
		# Only one plausible item exists, but the match is a "mismatch" per BRD
		# C.2.1's own wording (below the confidence bar) -- still not confident
		# enough to answer directly, even with no competing candidate.
		catalog_api.create_product(
			code="PROD-TEST-LOWCONF",
			name="Nordic Oak Glossy",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		scoped_dealer = make_dealer("Low Confidence Match Test Dealer")
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		_set_product_visibility(scoped_dealer, "PROD-TEST-LOWCONF", True)

		result = catalog_api.resolve_item_by_name(scoped_dealer, "nordik glosi")

		self.assertEqual(result["status"], "ambiguous")
		self.assertEqual([c["id"] for c in result["candidates"]], ["PROD-TEST-LOWCONF"])

	def test_resolve_item_by_name_returns_none_when_even_the_best_guess_is_too_weak(self):
		self._drop_items_named("Nordic Oak Glossy", "Nordic Oak Matte")
		catalog_api.create_product(
			code="PROD-TEST-TOOFAR",
			name="Nordic Oak Glossy",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		scoped_dealer = make_dealer("No Plausible Match Test Dealer")
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		_set_product_visibility(scoped_dealer, "PROD-TEST-TOOFAR", True)

		self.assertEqual(
			catalog_api.resolve_item_by_name(scoped_dealer, "nordik oke"), {"status": "none"}
		)

	def test_colour_and_base_colour_are_separate_fields(self):
		# BRD C.1.2: "Colour is captured as both Colour and Base Colour".
		product = catalog_api.create_product(
			code="PROD-TEST-COLOURS",
			name="Two Colour Fields Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
			color="Ivory Beige",
			base_colour="Beige",
		)
		self.assertEqual((product["color"], product["baseColour"]), ("Ivory Beige", "Beige"))

		updated = catalog_api.update_product("PROD-TEST-COLOURS", {"baseColour": "White"})
		self.assertEqual((updated["color"], updated["baseColour"]), ("Ivory Beige", "White"))
		self.assertIn("White", catalog_api.list_item_base_colours())

	def test_reorder_frequency_comes_from_the_series_and_can_be_changed_per_item(self):
		# BRD D.2 puts reorder_frequency on the Series; C.4.1 calls it item-level.
		series = series_api.create_series(series_name="Product Test Frequency Series", reorder_frequency="Every 2 months")
		self.assertEqual(series["reorderFrequency"], "Every 2 months")

		product = catalog_api.create_product(
			code="PROD-TEST-FREQ",
			name="Frequency Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=series["id"],
		)
		self.assertEqual(product["reorderFrequency"], "Every 2 months")

		updated = catalog_api.update_product("PROD-TEST-FREQ", {"reorderFrequency": "Monthly"})
		self.assertEqual(updated["reorderFrequency"], "Monthly")

	def test_create_product_with_series_ref_fills_in_unset_attributes(self):
		series_api.create_series(
			series_name="Product Test Series",
			finish="Glossy",
			pieces_per_box=2,
			sqft_per_box=15.5,
			weight_per_box_kg=28,
			bulk_qty_threshold=200,
			retail_qty_threshold=50,
		)

		product = catalog_api.create_product(
			code="PROD-TEST-D",
			name="Series-Backed Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref="Product Test Series",
		)

		self.assertEqual(product["seriesRef"], "Product Test Series")
		self.assertEqual(product["series"], "Product Test Series")
		self.assertEqual(product["finish"], "Glossy")
		self.assertEqual(product["piecesPerBox"], 2)
		self.assertEqual(product["sqftPerBox"], 15.5)
		self.assertEqual(product["weightPerBoxKg"], 28)
		self.assertEqual(product["bulkQtyThreshold"], 200)
		self.assertEqual(product["retailQtyThreshold"], 50)

	def test_create_product_explicit_attributes_override_the_series(self):
		series_api.create_series(series_name="Product Test Series", finish="Glossy", pieces_per_box=2)

		product = catalog_api.create_product(
			code="PROD-TEST-D",
			name="Series-Backed Item, Overridden",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref="Product Test Series",
			finish="Matte",
			pieces_per_box=4,
		)

		self.assertEqual(product["finish"], "Matte")
		self.assertEqual(product["piecesPerBox"], 4)

	def test_create_product_sets_the_launch_supplier_as_the_default_supplier(self):
		product = catalog_api.create_product(
			code="PROD-TEST-SUPPLIER",
			name="Default Supplier Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		self.assertEqual(product["defaultSupplier"], self.supplier)

	def test_create_product_accepts_a_default_supplier_independent_of_the_launch_supplier(self):
		other_supplier = make_supplier("Product Test Other Launch Supplier")
		product = catalog_api.create_product(
			code="PROD-TEST-SUPPLIER",
			name="Independently Sourced Item",
			category="Vitrified",
			supplier=self.supplier,
			default_supplier=other_supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		self.assertEqual(product["defaultSupplier"], other_supplier)
		# The launch supplier still seeded the pricing proposal, unaffected by default_supplier.
		price_record = pricing_api.get_price_record("PROD-TEST-SUPPLIER")
		self.assertEqual(price_record["supplier"], self.supplier)

	def test_default_supplier_falls_back_to_the_series_supplier(self):
		series_api.create_series(series_name="Product Test Series", supplier=self.supplier)
		catalog_api.create_product(
			code="PROD-TEST-SUPPLIER",
			name="Series Default Supplier Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref="Product Test Series",
		)
		# Simulates an item created before custom_default_supplier existed (or one
		# never given its own override) -- the Series it's linked to should still
		# resolve a default.
		frappe.db.set_value("Item", "PROD-TEST-SUPPLIER", "custom_default_supplier", None)

		product = catalog_api.get_product("PROD-TEST-SUPPLIER")
		self.assertEqual(product["defaultSupplier"], self.supplier)

	def test_update_product_overrides_the_default_supplier(self):
		catalog_api.create_product(
			code="PROD-TEST-SUPPLIER",
			name="Overridden Supplier Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		other_supplier = make_supplier("Product Test Other Supplier")

		updated = catalog_api.update_product("PROD-TEST-SUPPLIER", {"defaultSupplier": other_supplier})
		self.assertEqual(updated["defaultSupplier"], other_supplier)

	def test_update_product_series_ref_rederives_the_label(self):
		other_series = series_api.create_series(series_name="Product Test Other Series", finish="Matte")["id"]
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		updated = catalog_api.update_product("PROD-TEST-A", {"seriesRef": other_series})

		self.assertEqual(updated["seriesRef"], other_series)
		self.assertEqual(updated["series"], "Product Test Other Series")

		frappe.delete_doc("Product Series", other_series, force=True, ignore_permissions=True)

	def test_update_product_changes_the_dealer_price_and_records_it(self):
		# The product form's Dealer price used to be silently dropped by update_product.
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		pricing_api.approve_price(item="PROD-TEST-A", final_price=500, reason="Launch")

		updated = catalog_api.update_product("PROD-TEST-A", {"dealerPrice": 560})

		self.assertEqual(updated["dealerPrice"], 560)
		latest = pricing_api.get_price_record("PROD-TEST-A")["history"][0]
		self.assertEqual((latest["oldPrice"], latest["newPrice"]), (500, 560))

	def test_update_product_leaves_an_unchanged_dealer_price_alone(self):
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		pricing_api.approve_price(item="PROD-TEST-A", final_price=500, reason="Launch")
		history_before = len(pricing_api.get_price_record("PROD-TEST-A")["history"])

		catalog_api.update_product("PROD-TEST-A", {"size": "600x600", "dealerPrice": 500})

		self.assertEqual(len(pricing_api.get_price_record("PROD-TEST-A")["history"]), history_before)

	def test_update_product_rejects_an_unknown_series_ref(self):
		catalog_api.create_product(
			code="PROD-TEST-A",
			name="Test Marble Look",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		with self.assertRaises(frappe.ValidationError):
			catalog_api.update_product("PROD-TEST-A", {"seriesRef": "No Such Series"})

	def _fake_upload(self, filename=None, name="swatch.jpg"):
		if filename is None:
			# A real (1x1) JPEG: File.save_file decodes .jpg uploads to strip EXIF when
			# that System Setting is on, and fake bytes aren't a decodable image.
			import io

			from PIL import Image

			buf = io.BytesIO()
			Image.new("RGB", (1, 1)).save(buf, format="JPEG")
			filename = buf.getvalue()
		fake_file = MagicMock()
		fake_file.filename = name
		fake_file.stream.read.return_value = filename
		return fake_file

	def test_upload_product_image_appends_a_row_and_returns_the_gallery(self):
		catalog_api.create_product(
			code="PROD-TEST-IMG-1",
			name="Image Gallery Test Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		with patch.object(frappe.local, "request", create=True) as mock_request:
			mock_request.files = {"file": self._fake_upload()}
			# Falsy host: frappe.utils.get_url() otherwise builds the file URL from the
			# mock's auto-created .host MagicMock, which File's path check then rejects.
			mock_request.host = None
			result = catalog_api.upload_product_image(
				item="PROD-TEST-IMG-1", image_type="Application", is_primary="true"
			)

		self.assertEqual(len(result["images"]), 1)
		self.assertEqual(result["images"][0]["imageType"], "Application")
		self.assertTrue(result["images"][0]["isPrimary"])
		self.assertTrue(result["images"][0]["image"])

	def test_upload_product_image_rejects_an_invalid_image_type(self):
		catalog_api.create_product(
			code="PROD-TEST-IMG-1",
			name="Image Gallery Test Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		with patch.object(frappe.local, "request", create=True) as mock_request:
			mock_request.files = {"file": self._fake_upload()}
			with self.assertRaises(frappe.ValidationError):
				catalog_api.upload_product_image(item="PROD-TEST-IMG-1", image_type="Bogus")

	def test_upload_product_image_requires_a_file(self):
		catalog_api.create_product(
			code="PROD-TEST-IMG-1",
			name="Image Gallery Test Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)

		with patch.object(frappe.local, "request", create=True) as mock_request:
			mock_request.files = {}
			with self.assertRaises(frappe.ValidationError):
				catalog_api.upload_product_image(item="PROD-TEST-IMG-1")

	def test_remove_product_image_drops_only_the_matching_row(self):
		catalog_api.create_product(
			code="PROD-TEST-IMG-2",
			name="Image Removal Test Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		doc = frappe.get_doc("Item", "PROD-TEST-IMG-2")
		doc.append("custom_images", {"image": "/files/a.jpg", "image_type": "Product", "is_primary": 1})
		doc.append("custom_images", {"image": "/files/b.jpg", "image_type": "Application", "is_primary": 0})
		doc.save(ignore_permissions=True)

		result = catalog_api.remove_product_image(item="PROD-TEST-IMG-2", image="/files/a.jpg")

		self.assertEqual(len(result["images"]), 1)
		self.assertEqual(result["images"][0]["image"], "/files/b.jpg")

	def test_upload_and_remove_product_image_require_purchase_or_management_role(self):
		catalog_api.create_product(
			code="PROD-TEST-IMG-1",
			name="Image Gallery Test Item",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			catalog_api.upload_product_image(item="PROD-TEST-IMG-1")
		with self.assertRaises(frappe.PermissionError):
			catalog_api.remove_product_image(item="PROD-TEST-IMG-1", image="/files/a.jpg")

	def _make_bulk_test_items(self):
		for code in ("PROD-TEST-C", "PROD-TEST-D"):
			catalog_api.create_product(
				code=code,
				name=f"Bulk Test {code}",
				category="Vitrified",
				supplier=self.supplier,
				purchase_cost=400,
				margin_pct=25,
				effective_date="2026-08-01",
				series_ref=self.series,
				pieces_per_box=4,
			)
		catalog_api.update_product(
			"PROD-TEST-C",
			{
				"altItemId": "PROD-TEST-D",
				"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "BULK-1", "sample_issued": True}],
			},
		)
		pricing_api.approve_price(item="PROD-TEST-C", final_price=500, reason="Launch")

	def test_bulk_serializer_matches_one_by_one(self):
		# list_all_products_bulk feeds the same Product type every staff screen reads,
		# so it must be key-for-key what _serialize/get_product returns -- including
		# the two-way alternative seen from the other side, and child tables.
		self._make_bulk_test_items()
		codes = ["PROD-TEST-C", "PROD-TEST-D"]

		bulk = catalog_api._serialize_many(codes)

		self.assertEqual(bulk, [catalog_api.get_product(code) for code in codes])
		self.assertEqual(bulk[0]["altItemId"], "PROD-TEST-D")
		self.assertEqual(bulk[1]["altItemId"], "PROD-TEST-C")
		self.assertEqual(bulk[0]["dealerPrice"], 500)
		self.assertEqual(bulk[0]["dealerCodes"][0]["customerItemCode"], "BULK-1")

	def test_list_all_products_bulk_returns_every_match_unpaginated(self):
		self._make_bulk_test_items()
		result = catalog_api.list_all_products_bulk(search="Bulk Test PROD-TEST")
		self.assertEqual([p["code"] for p in result], ["PROD-TEST-C", "PROD-TEST-D"])

	def test_get_item_prices_lists_every_selling_price_list(self):
		self._make_bulk_test_items()
		pricing_api.set_dealer_tier_price("PROD-TEST-C", "Master Dealer", 450)

		prices = {p["priceList"]: p["rate"] for p in catalog_api.get_item_prices("PROD-TEST-C")}

		self.assertEqual(prices["Dealer"], 500)
		self.assertEqual(prices["Master Dealer"], 450)
		self.assertEqual(catalog_api.get_item_prices("PROD-TEST-D"), [])

	def test_list_item_group_names_returns_every_leaf_category_unpaginated(self):
		names = catalog_api.list_item_group_names()
		self.assertEqual(len(names), frappe.db.count("Item Group", {"is_group": 0}))
		self.assertNotIn("All Item Groups", names)

	def test_create_item_group_adds_a_leaf_category_and_refuses_duplicates(self):
		name = "Product Test New Category"
		if frappe.db.exists("Item Group", name):
			frappe.delete_doc("Item Group", name, force=True, ignore_permissions=True)
		created = catalog_api.create_item_group(name)
		self.assertEqual(created, name)
		self.assertFalse(frappe.db.get_value("Item Group", name, "is_group"))
		self.assertIn(name, catalog_api.list_item_group_names())
		with self.assertRaises(frappe.DuplicateEntryError):
			catalog_api.create_item_group(name)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			catalog_api.create_item_group("Product Test Denied Category")


class TestProductListBatching(FrappeTestCase):
	"""The product lists serialize a page of items in a fixed number of queries, and the bulk serializer
	returns exactly what the one-at-a-time serializer does. They once drifted apart (five fields missing
	from the bulk one), which is what kept the paginated list on the slow path."""

	def _some_items(self, n):
		codes = frappe.get_all("Item", pluck="name", order_by="item_code asc", limit=n)
		if len(codes) < n:
			self.skipTest(f"needs {n} items on the site")
		return codes

	def test_the_bulk_serializer_matches_the_one_at_a_time_one_on_existing_items(self):
		codes = self._some_items(8)
		self.assertEqual(
			catalog_api._serialize_many(codes), [catalog_api._serialize(frappe.get_doc("Item", c)) for c in codes]
		)

	def test_the_bulk_serializer_carries_every_key_the_one_at_a_time_one_does(self):
		code = self._some_items(1)[0]
		one = catalog_api._serialize(frappe.get_doc("Item", code))
		self.assertEqual(set(catalog_api._serialize_many([code])[0]), set(one))

	def test_a_page_of_products_costs_a_small_fixed_number_of_queries(self):
		codes = self._some_items(20)
		catalog_api._serialize_many(codes)  # warm the caches (meta, settings) so only the real lookups are counted
		seen = []
		real = frappe.db.sql

		def spy(query, *args, **kwargs):
			seen.append(query)
			return real(query, *args, **kwargs)

		with patch.object(frappe.db, "sql", spy):
			catalog_api._serialize_many(codes)
		# About a dozen however many items: one-at-a-time was around 18 queries an item (360 for a page of 20).
		self.assertLessEqual(len(seen), 25, len(seen))

	def test_list_products_never_loads_items_one_at_a_time(self):
		self._some_items(3)
		with patch.object(catalog_api, "_serialize", side_effect=AssertionError("the per-item path was used")):
			page = catalog_api.list_products(limit=3)
			everything = catalog_api.list_all_products()
		self.assertTrue(page["items"])
		self.assertEqual([p["id"] for p in page["items"]], [p["id"] for p in everything[:3]])

	def test_in_transit_for_many_items_matches_the_open_po_lines_read_directly(self):
		from dms_erp.purchase import po_api

		lines = [r for r in po_api.list_pending_po_lines() if not r["dropShip"]]
		if not lines:
			self.skipTest("needs an open purchase order line")
		wanted = sorted({r["itemCode"] for r in lines})[:5] + ["NO-SUCH-ITEM"]
		got = po_api.in_transit_for_items(wanted)
		for code in wanted:
			mine = [r for r in lines if r["itemCode"] == code]
			if not mine:
				self.assertIsNone(got[code])
				continue
			self.assertEqual(got[code]["qty"], sum(r["pendingQty"] for r in mine))
			self.assertEqual(got[code]["eta"], min((r["expectedReadyDate"] for r in mine if r["expectedReadyDate"]), default=None))
			self.assertEqual(po_api.in_transit_for_item(code), got[code])

	def test_the_bulk_and_one_at_a_time_serializers_agree_on_the_dealer_price_when_an_item_has_two_rates(self):
		# The older row was edited more recently: get_dealer_price (and so the item's own page) reads the
		# newest-modified rate, so the list must too -- it used to read the newest-created one.
		code = self._some_items(1)[0]
		self.addCleanup(frappe.db.rollback)
		for rate, created, modified in ((111, "2026-06-01 00:00:00", "2026-06-02 00:00:00"), (999, "2026-07-01 00:00:00", "2026-06-03 00:00:00")):
			frappe.get_doc(
				{"doctype": "Item Price", "name": frappe.generate_hash(length=10), "item_code": code, "price_list": pricing_api.DEALER_PRICE_LIST,
				 "price_list_rate": rate, "selling": 1, "creation": created, "modified": modified}
			).db_insert()
		self.assertEqual(catalog_api._serialize(frappe.get_doc("Item", code))["dealerPrice"], 999)
		self.assertEqual(catalog_api._serialize_many([code])[0]["dealerPrice"], 999)
		# and the reverse: the newer-created row is the older-modified one
		frappe.db.sql("update `tabItem Price` set modified = '2026-05-01 00:00:00' where item_code = %s and price_list_rate = 999", code)
		self.assertEqual(catalog_api._serialize(frappe.get_doc("Item", code))["dealerPrice"], 111)
		self.assertEqual(catalog_api._serialize_many([code])[0]["dealerPrice"], 111)


class TestSuggestSimilarItems(FrappeTestCase):
	"""comms' "smarter alternative suggestions" backlog item -- the fallback once
	an out-of-stock item has no staff-curated Item Alternative link at all."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		setup_catalog()
		setup_pricing()
		cls.supplier = make_supplier("Similar Items Test Supplier")
		cls.dealer = make_dealer("Similar Items Test Dealer")
		cls.series = series_api.create_series(series_name="Similar Items Test Series", finish="Glossy", pieces_per_box=2)["id"]
		cls.other_series = series_api.create_series(series_name="Similar Items Other Series", finish="Matte", pieces_per_box=2)["id"]

	@classmethod
	def tearDownClass(cls):
		for series in ("Similar Items Test Series", "Similar Items Other Series"):
			if frappe.db.exists("Product Series", series):
				frappe.delete_doc("Product Series", series, force=True, ignore_permissions=True)
		super().tearDownClass()

	def tearDown(self):
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		for code in ("SIM-SRC", "SIM-BEST", "SIM-WEAK", "SIM-OUT-OF-STOCK", "SIM-UNRELATED", "SIM-NO-TAGS"):
			if frappe.db.exists("Item", code):
				_set_product_visibility(self.dealer, code, False)
				frappe.delete_doc("Item", code, force=True, ignore_permissions=True)

	def _make_item(self, code, *, series_ref, size=None, finish=None, base_colour=None, visible=True):
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		catalog_api.create_product(
			code=code,
			name=code,
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=series_ref,
		)
		patch = {}
		if size is not None:
			patch["size"] = size
		if finish is not None:
			patch["finish"] = finish
		if base_colour is not None:
			patch["baseColour"] = base_colour
		if patch:
			catalog_api.update_product(code, patch)
		if visible:
			_set_product_visibility(self.dealer, code, True)
		return code

	@patch("dms_erp.warehouse.utils.total_stock_for_item")
	def test_ranks_by_how_many_attributes_match_and_requires_the_minimum(self, mock_stock):
		mock_stock.return_value = 10.0
		self._make_item("SIM-SRC", series_ref=self.series, size="600x1200", finish="Glossy", base_colour="Beige")
		# All 3 tagged attributes match -- the best suggestion.
		self._make_item("SIM-BEST", series_ref=self.series, size="600x1200", finish="Glossy", base_colour="Ivory")
		# Only the series matches -- below a min_matches=2 bar, excluded entirely.
		self._make_item("SIM-WEAK", series_ref=self.series, size="300x300", finish="Matte", base_colour="Grey")
		# Shares nothing at all.
		self._make_item("SIM-UNRELATED", series_ref=self.other_series, size="300x300", finish="Matte", base_colour="Grey")

		result = catalog_api._suggest_similar_items(self.dealer, "SIM-SRC", min_matches=2, limit=2)

		self.assertEqual([r["id"] for r in result], ["SIM-BEST"])

	@patch("dms_erp.warehouse.utils.total_stock_for_item")
	def test_never_suggests_an_out_of_stock_candidate(self, mock_stock):
		self._make_item("SIM-SRC", series_ref=self.series, size="600x1200", finish="Glossy")
		self._make_item("SIM-OUT-OF-STOCK", series_ref=self.series, size="600x1200", finish="Glossy")
		mock_stock.return_value = 0.0

		self.assertEqual(catalog_api._suggest_similar_items(self.dealer, "SIM-SRC", min_matches=2, limit=2), [])

	@patch("dms_erp.warehouse.utils.total_stock_for_item")
	def test_only_considers_items_in_the_dealers_own_catalog(self, mock_stock):
		mock_stock.return_value = 10.0
		self._make_item("SIM-SRC", series_ref=self.series, size="600x1200", finish="Glossy")
		# Never added to this dealer's own Dealer Catalog -- catalog_for excludes it,
		# same visibility boundary the single-configured-link case already uses.
		self._make_item("SIM-UNRELATED", series_ref=self.series, size="600x1200", finish="Glossy", visible=False)

		self.assertEqual(catalog_api._suggest_similar_items(self.dealer, "SIM-SRC", min_matches=2, limit=2), [])

	def test_returns_nothing_for_an_untagged_source_item(self):
		# Nothing to confidently claim "similar" against at all -- cleared after
		# creation, since create_product itself requires a Series master (BRD C.1.1).
		self._make_item("SIM-NO-TAGS", series_ref=self.series)
		catalog_api.update_product("SIM-NO-TAGS", {"seriesRef": None, "size": None, "finish": None, "baseColour": None})

		self.assertEqual(catalog_api._suggest_similar_items(self.dealer, "SIM-NO-TAGS", min_matches=2, limit=2), [])

	@patch("dms_erp.warehouse.utils.total_stock_for_item")
	def test_limit_truncates_the_ranked_list(self, mock_stock):
		mock_stock.return_value = 10.0
		self._make_item("SIM-SRC", series_ref=self.series, size="600x1200", finish="Glossy", base_colour="Beige")
		self._make_item("SIM-BEST", series_ref=self.series, size="600x1200", finish="Glossy", base_colour="Ivory")
		self._make_item("SIM-WEAK", series_ref=self.series, size="600x1200", finish="Glossy", base_colour="Charcoal")

		result = catalog_api._suggest_similar_items(self.dealer, "SIM-SRC", min_matches=2, limit=1)

		self.assertEqual(len(result), 1)


class TestDealerCatalogVocabulary(FrappeTestCase):
	"""comms' "consultative clarifying questions" backlog item -- the real
	Item Group/size/finish values a category_inquiry clarifying question (and
	the filtered search answering it) draws from, scoped per-dealer."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		setup_catalog()
		setup_pricing()
		cls.supplier = make_supplier("Vocabulary Test Supplier")
		cls.dealer = make_dealer("Vocabulary Test Dealer")
		cls.empty_dealer = make_dealer("Vocabulary Test Empty Dealer")
		cls.series = series_api.create_series(series_name="Vocabulary Test Series", finish="Glossy", pieces_per_box=2)["id"]

	@classmethod
	def tearDownClass(cls):
		if frappe.db.exists("Product Series", "Vocabulary Test Series"):
			frappe.delete_doc("Product Series", "Vocabulary Test Series", force=True, ignore_permissions=True)
		super().tearDownClass()

	def tearDown(self):
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		for code in ("VOCAB-A", "VOCAB-B"):
			if frappe.db.exists("Item", code):
				_set_product_visibility(self.dealer, code, False)
				frappe.delete_doc("Item", code, force=True, ignore_permissions=True)

	def test_collects_distinct_real_values_from_the_dealers_own_catalog(self):
		from dms_erp.catalog.dealer_catalog_api import _set_product_visibility

		catalog_api.create_product(
			code="VOCAB-A",
			name="VOCAB-A",
			category="Vitrified",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product("VOCAB-A", {"size": "600x1200", "finish": "Glossy"})
		catalog_api.create_product(
			code="VOCAB-B",
			name="VOCAB-B",
			category="Ceramic",
			supplier=self.supplier,
			purchase_cost=400,
			margin_pct=25,
			effective_date="2026-08-01",
			series_ref=self.series,
		)
		catalog_api.update_product("VOCAB-B", {"size": "300x300", "finish": "Matte"})
		_set_product_visibility(self.dealer, "VOCAB-A", True)
		_set_product_visibility(self.dealer, "VOCAB-B", True)

		vocab = catalog_api._dealer_catalog_vocabulary(self.dealer)

		self.assertEqual(set(vocab["groups"]), {"Vitrified", "Ceramic"})
		self.assertEqual(set(vocab["sizes"]), {"600x1200", "300x300"})
		self.assertEqual(set(vocab["finishes"]), {"Glossy", "Matte"})

	def test_empty_for_a_dealer_with_no_catalog_at_all(self):
		self.assertEqual(
			catalog_api._dealer_catalog_vocabulary(self.empty_dealer), {"groups": [], "sizes": [], "finishes": []}
		)
