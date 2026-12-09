import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_months, today

from dms_erp.catalog import sample_api, series_api, withdrawal_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.catalog.test_top_dealers import _invoice
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer, make_item

SERIES = "Withdrawal Test Series"


class TestWithdrawalApi(FrappeTestCase):
	"""BRD C.10.5 -- shown long and widely enough, still not selling, and confirmed per item."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		cls.dealers = [make_dealer(f"Withdrawal Display Dealer {i}") for i in range(2)]
		cls.bulk = make_dealer("Withdrawal Bulk Dealer")
		frappe.db.set_value("Customer", cls.bulk, "custom_dealer_type", "Bulk")

	def setUp(self):
		self._make_series()

	def tearDown(self):
		frappe.set_user("Administrator")
		if frappe.db.exists("Product Series", SERIES):
			frappe.delete_doc("Product Series", SERIES, force=True, ignore_permissions=True)

	def _make_series(self, **overrides):
		params = {
			"series_name": SERIES,
			"withdrawal_automation_enabled": True,
			"withdrawal_min_display_months": 3,
			"withdrawal_min_store_count": 2,
			"withdrawal_min_annual_sales_boxes": 100,
		}
		params.update(overrides)
		if frappe.db.exists("Product Series", SERIES):
			frappe.delete_doc("Product Series", SERIES, force=True, ignore_permissions=True)
		return series_api.create_series(**params)

	def _item(self, code, stores=2, months_ago=4):
		item = make_item(code, "Vitrified", has_batch_no=0)
		frappe.db.set_value("Item", item, "custom_series_ref", SERIES)
		for dealer in self.dealers[:stores]:
			request = frappe.get_doc(
				{
					"doctype": "Sample Request",
					"item": item,
					"dealer": dealer,
					"qty": 1,
					"requested_by": "Administrator",
					"request_date": today(),
					"approval_status": "Issued",
				}
			).insert(ignore_permissions=True)
			frappe.get_doc(
				{
					"doctype": "Display Placement Slip",
					"sample_request": request.name,
					"item": item,
					"dealer": dealer,
					"display_qty": 1,
					"placement_date": add_months(today(), -months_ago),
					"status": "Active",
				}
			).insert(ignore_permissions=True)
		return item

	def _waiting(self, item):
		return [c for c in withdrawal_api.withdrawal_review()["candidates"] if c["item"] == item]

	def _status(self, item):
		return frappe.db.get_value("Item", item, "custom_discontinuation_status") or "Active"

	def test_lists_an_item_shown_long_and_widely_enough_but_the_job_changes_nothing(self):
		item = self._item("WITHDRAW-DUE-ITEM")

		self.assertGreaterEqual(withdrawal_api.evaluate_product_withdrawals(), 1)

		[candidate] = self._waiting(item)
		self.assertEqual(candidate["nextStatus"], "Partially Discontinued")
		self.assertEqual(candidate["displayStores"], 2)
		self.assertEqual(self._status(item), "Active")

	def test_too_few_stores_is_not_listed(self):
		self.assertEqual(self._waiting(self._item("WITHDRAW-FEWSTORES-ITEM", stores=1)), [])

	def test_a_recent_display_does_not_count(self):
		self.assertEqual(self._waiting(self._item("WITHDRAW-RECENT-ITEM", months_ago=1)), [])

	def test_enough_retail_sales_keeps_the_item(self):
		item = self._item("WITHDRAW-SELLING-ITEM")
		_invoice(self.dealers[0], item, 100, 500)
		self.assertEqual(self._waiting(item), [])

	def test_bulk_sales_do_not_count_as_retail(self):
		item = self._item("WITHDRAW-BULKSOLD-ITEM")
		_invoice(self.bulk, item, 1000, 500)
		[candidate] = self._waiting(item)
		self.assertEqual(candidate["retailSalesBoxes"], 0)

	def test_a_series_missing_a_limit_takes_no_part(self):
		self._make_series(withdrawal_min_store_count=0)
		self.assertEqual(self._waiting(self._item("WITHDRAW-INCOMPLETE-ITEM")), [])

	def test_confirming_moves_one_step_and_lists_the_displays_to_pull_back(self):
		item = self._item("WITHDRAW-CONFIRM-ITEM")

		result = withdrawal_api.confirm_withdrawal(item, "Partially Discontinued")

		self.assertEqual(self._status(item), "Partially Discontinued")
		self.assertEqual({r["dealer"] for r in result["removals"]}, set(self.dealers))
		# A second click on the same row must not push it a further step.
		with self.assertRaises(frappe.ValidationError):
			withdrawal_api.confirm_withdrawal(item, "Partially Discontinued")
		self.assertEqual(self._status(item), "Partially Discontinued")

	def test_a_pulled_back_display_moves_from_the_to_do_list_to_the_done_list(self):
		item = self._item("WITHDRAW-DONE-ITEM")
		withdrawal_api.confirm_withdrawal(item, "Partially Discontinued")
		slip = withdrawal_api._removals(item)[0]["placement"]

		sample_api.pullback_display(slip, condition="Fair", decision="Resell")

		self.assertNotIn(slip, [r["placement"] for r in withdrawal_api._removals(item)])
		done = [r for r in withdrawal_api.withdrawal_review()["pulledBack"] if r["placement"] == slip]
		self.assertEqual(len(done), 1)
		self.assertEqual(done[0]["decision"], "Resell")
		self.assertEqual(done[0]["condition"], "Fair")

	def test_only_management_can_confirm(self):
		item = self._item("WITHDRAW-ROLE-ITEM")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			withdrawal_api.confirm_withdrawal(item, "Partially Discontinued")

	def test_never_offers_a_step_past_display_removal_pending(self):
		item = self._item("WITHDRAW-TERMINAL-ITEM")
		frappe.db.set_value("Item", item, "custom_discontinuation_status", "Display Removal Pending")
		self.assertEqual(self._waiting(item), [])

	def test_series_api_round_trips_withdrawal_limits(self):
		created = self._make_series()
		self.assertTrue(created["withdrawalAutomationEnabled"])
		self.assertEqual(created["withdrawalMinDisplayMonths"], 3)
		self.assertEqual(created["withdrawalMinStoreCount"], 2)
		self.assertEqual(created["withdrawalMinAnnualSalesBoxes"], 100)

		updated = series_api.update_series(SERIES, {"withdrawalMinStoreCount": 7})
		self.assertEqual(updated["withdrawalMinStoreCount"], 7)
