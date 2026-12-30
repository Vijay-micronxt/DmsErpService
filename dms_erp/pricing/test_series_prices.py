import json

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import series_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing import series_prices
from dms_erp.pricing.dealer_classification import DEALER_CLASSIFICATION_MASTER as MASTER
from dms_erp.pricing.dealer_classification import (
	DEALER_CLASSIFICATION_STANDARD as STANDARD,
)
from dms_erp.pricing.setup import DEALER_PRICE_LIST as DEALER
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse.test_fixtures import ensure_company, make_item, make_supplier


class TestSeriesPrices(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		cls.supplier = make_supplier("Series Price Test Supplier")

	def tearDown(self):
		frappe.set_user("Administrator")

	def _series(self, name):
		return series_api.create_series(series_name=name)["id"]

	def _item(self, code, series):
		item = make_item(code, "Vitrified")
		frappe.db.set_value("Item", item, "custom_series_ref", series)
		return item

	def _rates(self, **rates):
		return {{"standard": STANDARD, "dealer": DEALER, "master": MASTER}[key]: value for key, value in rates.items()}

	def test_saving_series_prices_changes_no_item(self):
		series = self._series("SP Save Series")
		item = self._item("SP-SAVE", series)
		preview = series_prices.save_series_prices(series, self._rates(standard=420, dealer=400, master=380))
		self.assertIsNone(pricing_api.get_dealer_price(item))
		(row,) = preview["items"]
		self.assertEqual((row["item"], sorted(row["changes"])), (item, sorted([STANDARD, DEALER, MASTER])))

	def test_applying_puts_all_three_prices_on_the_chosen_items_only(self):
		series = self._series("SP Apply Series")
		chosen, left = self._item("SP-CHOSEN", series), self._item("SP-LEFT", series)
		pricing_api.ensure_price_record(chosen, self.supplier, 300, 20, "2026-08-01")
		rates = self._rates(standard=420, dealer=400, master=380)
		series_prices.save_series_prices(series, rates)

		result = series_prices.apply_series_prices(series, [chosen], rates)
		self.assertEqual(result["applied"], 1)
		self.assertEqual(pricing_api.get_dealer_tier_prices(chosen), rates)
		self.assertIsNone(pricing_api.get_dealer_price(left))
		self.assertEqual([row["item"] for row in result["preview"]["items"]], [left])
		record = pricing_api.get_price_record(chosen)
		self.assertEqual((record["status"], len(record["history"])), ("Approved", 3))

	def test_the_desk_button_sends_items_and_rates_as_json_text(self):
		# frappe.call from Desk form-encodes a list and an object as JSON text; the typed signature used to
		# refuse that ("Argument 'items' should be of type list[str] but got str") before anything ran.
		series = self._series("SP Desk Series")
		item = self._item("SP-DESK", series)
		rates = self._rates(dealer=400)
		series_prices.save_series_prices(series, rates)
		result = series_prices.apply_series_prices(series, json.dumps([item]), json.dumps(rates))
		self.assertEqual(result["applied"], 1)
		self.assertEqual(pricing_api.get_dealer_price(item), 400)

	def test_an_item_with_no_price_proposal_gets_the_price_and_a_comment(self):
		series = self._series("SP Comment Series")
		item = self._item("SP-NOPROPOSAL", series)
		rates = self._rates(dealer=400)
		series_prices.save_series_prices(series, rates)
		series_prices.apply_series_prices(series, [item], rates)
		self.assertEqual(pricing_api.get_dealer_price(item), 400)
		self.assertFalse(frappe.db.exists("Item Price Proposal", item))
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Item", "reference_name": item, "content": ["like", "%Series price%"]}))

	def test_a_list_with_no_series_rate_keeps_the_items_own_price(self):
		series = self._series("SP Blank Series")
		item = self._item("SP-BLANK", series)
		pricing_api.set_price_for_list(item, MASTER, 350)
		series_prices.save_series_prices(series, self._rates(dealer=400, master=380))
		series_prices.save_series_prices(series, self._rates(master=None))
		series_prices.apply_series_prices(series, [item], self._rates(dealer=400))
		self.assertEqual((pricing_api.get_dealer_price(item), pricing_api.get_dealer_price(item, MASTER)), (400, 350))

	def test_stale_figures_and_outsiders_are_refused(self):
		series = self._series("SP Stale Series")
		item = self._item("SP-STALE", series)
		outsider = make_item("SP-OUTSIDER", "Vitrified")
		series_prices.save_series_prices(series, self._rates(dealer=400))
		with self.assertRaises(frappe.ValidationError):
			series_prices.apply_series_prices(series, [item], self._rates(dealer=390))
		with self.assertRaises(frappe.ValidationError):
			series_prices.apply_series_prices(series, [outsider], self._rates(dealer=400))
		with self.assertRaises(frappe.ValidationError):
			series_prices.save_series_prices(series, self._rates(dealer=-1))

	def test_a_price_below_landing_cost_is_pointed_out(self):
		series = self._series("SP Cost Series")
		item = self._item("SP-COST", series)
		pricing_api.ensure_price_record(item, self.supplier, 390, 20, "2026-08-01")
		(row,) = series_prices.save_series_prices(series, self._rates(standard=420, master=380))["items"]
		self.assertEqual(row["belowCost"], [MASTER])

	def test_only_purchase_or_management_may_see_or_change_them(self):
		series = self._series("SP Role Series")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			series_prices.preview_series_prices(series)


class TestDealerPriceList(FrappeTestCase):
	def test_tagged_list_wins_then_tier_then_standard(self):
		from dms_erp.warehouse.test_fixtures import make_dealer

		setup_pricing()
		dealer = make_dealer("SP Tier Dealer")
		self.assertEqual(pricing_api.get_dealer_price_list(dealer), STANDARD)
		frappe.db.set_value("Customer", dealer, "custom_dealer_classification", MASTER)
		self.assertEqual(pricing_api.get_dealer_price_list(dealer), MASTER)
		frappe.db.set_value("Customer", dealer, "default_price_list", DEALER)
		self.assertEqual(pricing_api.get_dealer_price_list(dealer), DEALER)
