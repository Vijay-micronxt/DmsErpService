import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import api as catalog_api
from dms_erp.catalog import series_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse.test_fixtures import make_supplier


class TestSeriesApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		setup_catalog()
		cls.supplier = make_supplier("Series Test Supplier")

	def tearDown(self):
		frappe.set_user("Administrator")
		for name in ("Series Test Marbello", "Series Test Granito"):
			if frappe.db.exists("Product Series", name):
				frappe.delete_doc("Product Series", name, force=True, ignore_permissions=True)

	def test_create_series_and_get(self):
		created = series_api.create_series(
			series_name="Series Test Marbello",
			supplier=self.supplier,
			size="600x1200mm",
			thickness="9mm",
			finish="Glossy",
			pieces_per_box=2,
			sqft_per_box=15.5,
			weight_per_box_kg=28,
			bulk_qty_threshold=200,
			retail_qty_threshold=50,
		)
		self.assertEqual(created["id"], "Series Test Marbello")
		self.assertEqual(created["finish"], "Glossy")
		self.assertEqual(created["bulkQtyThreshold"], 200)

		fetched = series_api.get_series("Series Test Marbello")
		self.assertEqual(fetched["sqftPerBox"], 15.5)

	def test_list_series_filters_by_search(self):
		series_api.create_series(series_name="Series Test Marbello")
		series_api.create_series(series_name="Series Test Granito")

		results = series_api.list_series(search="Marbello")
		self.assertEqual([r["id"] for r in results["items"]], ["Series Test Marbello"])

	def test_list_series_filters_by_attributes_and_offers_only_values_in_use(self):
		series_api.create_series(series_name="Series Test Marbello", supplier=self.supplier, size="ST-111", finish="ST-Matt", design_attribute_2="ST-Veined")
		series_api.create_series(series_name="Series Test Granito", size="ST-111", finish="ST-Gloss", withdrawal_automation_enabled=True)

		def ids(**filters):
			return [r["id"] for r in series_api.list_series(**filters)["items"]]

		self.assertEqual(ids(size="ST-111"), ["Series Test Granito", "Series Test Marbello"])
		self.assertEqual(ids(size="ST-111", finish="ST-Matt"), ["Series Test Marbello"])
		self.assertEqual(ids(design="ST-Veined"), ["Series Test Marbello"])
		self.assertEqual(ids(size="ST-111", withdrawal="on"), ["Series Test Granito"])
		self.assertEqual(ids(search="ST-Veined"), ["Series Test Marbello"])
		self.assertEqual(ids(search="Granito", design="ST-Veined"), [])
		self.assertEqual(series_api.list_series(size="ST-111", limit=1)["total"], 2)
		options = series_api.list_series_filter_options()
		self.assertIn("ST-Veined", options["designs"])
		self.assertIn(self.supplier, [s["value"] for s in options["suppliers"]])

	def test_update_series_patches_thresholds_and_rates(self):
		series_api.create_series(series_name="Series Test Marbello", bulk_qty_threshold=100)

		updated = series_api.update_series(
			"Series Test Marbello",
			{"bulkQtyThreshold": 250, "priceListRates": [{"price_list": "Standard Selling", "rate": 450}]},
		)
		self.assertEqual(updated["bulkQtyThreshold"], 250)
		self.assertEqual(updated["priceListRates"], [{"priceList": "Standard Selling", "rate": 450}])

	def test_the_staff_app_edit_form_can_set_and_clear_the_withdrawal_rules(self):
		"""The edit form sends every field it shows: a box the person emptied arrives as null or 0,
		and has to wipe the stored value rather than be ignored."""
		series_api.create_series(series_name="Series Test Marbello", size="600x1200mm", thickness="9mm", pieces_per_box=4)
		turned_on = series_api.update_series(
			"Series Test Marbello",
			{
				"thickness": None,
				"piecesPerBox": 0,
				"reorderFrequency": None,
				"withdrawalAutomationEnabled": True,
				"withdrawalMinDisplayMonths": 6,
				"withdrawalMinStoreCount": 5,
				"withdrawalMinAnnualSalesBoxes": 50,
			},
		)
		self.assertEqual(turned_on["id"], "Series Test Marbello")
		self.assertEqual(turned_on["size"], "600x1200mm")
		self.assertFalse(turned_on["thickness"])
		self.assertEqual(turned_on["piecesPerBox"], 0)
		self.assertTrue(turned_on["withdrawalAutomationEnabled"])
		self.assertEqual(
			(turned_on["withdrawalMinDisplayMonths"], turned_on["withdrawalMinStoreCount"], turned_on["withdrawalMinAnnualSalesBoxes"]),
			(6, 5, 50),
		)

		turned_off = series_api.update_series(
			"Series Test Marbello",
			{"withdrawalAutomationEnabled": False, "withdrawalMinDisplayMonths": 0, "withdrawalMinStoreCount": 0, "withdrawalMinAnnualSalesBoxes": 0},
		)
		self.assertFalse(turned_off["withdrawalAutomationEnabled"])
		self.assertEqual(turned_off["withdrawalMinStoreCount"], 0)

	def test_create_series_requires_purchase_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			series_api.create_series(series_name="Series Test Marbello")

	def test_series_colour_and_design_are_optional_and_patchable(self):
		created = series_api.create_series(series_name="Series Test Marbello", color="Ivory", design_attribute_1="Veined")
		self.assertEqual((created["color"], created["designAttribute1"], created["baseColour"] or ""), ("Ivory", "Veined", ""))
		updated = series_api.update_series("Series Test Marbello", {"baseColour": "White", "colourAttribute2": "Warm"})
		self.assertEqual((updated["color"], updated["baseColour"], updated["colourAttribute2"]), ("Ivory", "White", "Warm"))

	def test_a_new_item_takes_size_colour_and_design_from_its_series_unless_given(self):
		setup_pricing()
		series_api.create_series(series_name="Series Test Marbello", size="600x1200mm", color="Ivory", design_attribute_1="Veined")
		for code in ("SERIES-DEFAULTS-1", "SERIES-DEFAULTS-2"):
			if frappe.db.exists("Item", code):
				frappe.delete_doc("Item", code, force=True, ignore_permissions=True)
		common = {"category": "Vitrified", "supplier": self.supplier, "purchase_cost": 300, "margin_pct": 20, "effective_date": "2026-08-01", "series_ref": "Series Test Marbello"}
		catalog_api.create_product("SERIES-DEFAULTS-1", "Defaults", **common)
		catalog_api.create_product("SERIES-DEFAULTS-2", "Own", size="300x300mm", color="Grey", **common)
		fields = ["custom_size", "custom_color", "custom_design_attribute_1"]
		self.assertEqual(frappe.db.get_value("Item", "SERIES-DEFAULTS-1", fields), ("600x1200mm", "Ivory", "Veined"))
		self.assertEqual(frappe.db.get_value("Item", "SERIES-DEFAULTS-2", fields), ("300x300mm", "Grey", "Veined"))
