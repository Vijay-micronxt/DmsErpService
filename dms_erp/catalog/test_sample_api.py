import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_months, today

from dms_erp.catalog import dealer_catalog_api, sample_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse import allocation_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_dealer, make_item, make_supplier


class TestSampleApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		cls.supplier = make_supplier("Sample Test Supplier")
		cls.dealer = make_dealer("Sample Test Dealer")
		cls.item = make_item("SAMPLE-TEST-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 400, 25, "2026-08-01")
		cls.bay = make_bay("SAMPLE-MAIN-01", bay_type="main", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=cls.item,
			batch_no="SAMPLE-BATCH-1",
			total_qty=50,
			lines=[{"bay": "SAMPLE-MAIN-01", "qty": 50}],
			supplier=cls.supplier,
		)

	def tearDown(self):
		frappe.set_user("Administrator")

	def _approved_request(self, dealer=None, qty=1):
		request = sample_api.create_sample_request(item=self.item, dealer=dealer or self.dealer, qty=qty)
		return sample_api.approve_sample_request(request["id"], approve=True)

	def _empty_catalog(self):
		"""A fresh, empty Dealer Catalog for the dealer. Records persist across this class's
		tests, and issuing a sample creates one, so a plain insert collided with an earlier
		test's catalog (DuplicateEntryError)."""
		if frappe.db.exists("Dealer Catalog", self.dealer):
			frappe.delete_doc("Dealer Catalog", self.dealer, force=True, ignore_permissions=True)
		frappe.get_doc({"doctype": "Dealer Catalog", "dealer": self.dealer, "items": []}).insert(ignore_permissions=True)

	def test_full_lifecycle_issues_generates_qr_and_grants_catalog_visibility(self):
		# An empty Dealer Catalog record so is_visible reflects real assignment rather
		# than the "no record yet -> sees everything" fallback (dealer_catalog_api's
		# own documented behavior for an unassigned dealer).
		self._empty_catalog()
		self.assertFalse(dealer_catalog_api.is_visible(self.dealer, self.item))

		approved = self._approved_request()
		self.assertEqual(approved["approvalStatus"], "Approved")

		result = sample_api.issue_sample(approved["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")

		self.assertEqual(result["sampleRequest"]["approvalStatus"], "Issued")
		self.assertTrue(result["sampleRequest"]["sampleQrCode"].startswith(f"{self.item}-"))
		self.assertEqual(result["placement"]["item"], self.item)
		self.assertEqual(result["placement"]["dealer"], self.dealer)
		self.assertEqual(result["placement"]["status"], "Active")

		# BRD C.1.5 -- issuing the sample is what grants catalog visibility.
		self.assertTrue(dealer_catalog_api.is_visible(self.dealer, self.item))

		item_doc = frappe.get_doc("Item", self.item)
		row = next(r for r in item_doc.customer_items if r.customer_name == self.dealer)
		self.assertTrue(row.custom_sample_issued)
		self.assertEqual(row.custom_sample_issued_date, frappe.utils.getdate(today()))

	def test_qr_code_carries_the_dealers_prefix(self):
		from dms_erp.catalog import dealer_codes

		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")

		qr = result["sampleRequest"]["sampleQrCode"]
		self.assertTrue(qr.startswith(f"{self.item}-{dealer_codes.dealer_prefix(self.dealer)}-"))

	def test_qr_code_differs_per_dealer_for_the_same_item(self):
		other_dealer = make_dealer("Sample Test Dealer Two")

		first = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		second = sample_api.issue_sample(
			self._approved_request(dealer=other_dealer)["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1"
		)

		self.assertNotEqual(first["sampleRequest"]["sampleQrCode"], second["sampleRequest"]["sampleQrCode"])

	def test_create_sample_request_requires_sales_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			sample_api.create_sample_request(item=self.item, dealer=self.dealer)

	def test_approve_and_issue_require_warehouse_or_management_role(self):
		request = sample_api.create_sample_request(item=self.item, dealer=self.dealer)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			sample_api.approve_sample_request(request["id"], approve=True)

	def test_approve_sample_request_refuses_a_non_pending_request(self):
		approved = self._approved_request()
		with self.assertRaises(frappe.ValidationError):
			sample_api.approve_sample_request(approved["id"], approve=True)

	def test_issue_sample_refuses_a_non_approved_request(self):
		request = sample_api.create_sample_request(item=self.item, dealer=self.dealer)
		with self.assertRaises(frappe.ValidationError):
			sample_api.issue_sample(request["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")

	def test_list_sample_requests_filters_by_item_and_request_date(self):
		other_item = make_item("SAMPLE-TEST-ITEM-2", "Vitrified")
		mine = sample_api.create_sample_request(item=self.item, dealer=self.dealer)
		other = sample_api.create_sample_request(item=other_item, dealer=self.dealer)

		def ids(**kw):
			return {r["id"] for r in sample_api.list_sample_requests(limit=100, **kw)["items"]}

		self.assertIn(mine["id"], ids(item=self.item))
		self.assertNotIn(other["id"], ids(item=self.item))
		self.assertIn(mine["id"], ids(from_date=today(), to_date=today()))
		self.assertNotIn(mine["id"], ids(to_date=add_months(today(), -1)))
		self.assertNotIn(mine["id"], ids(from_date=add_months(today(), 1)))

	def test_an_approved_request_can_be_cancelled_then_deleted(self):
		approved = self._approved_request()

		cancelled = sample_api.cancel_sample_request(approved["id"])
		self.assertEqual(cancelled["approvalStatus"], "Cancelled")
		with self.assertRaises(frappe.ValidationError):
			sample_api.issue_sample(approved["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")

		sample_api.delete_sample_request(approved["id"])
		self.assertFalse(frappe.db.exists("Sample Request", approved["id"]))

	def test_delete_refuses_a_request_that_was_not_cancelled_first(self):
		approved = self._approved_request()
		with self.assertRaises(frappe.ValidationError):
			sample_api.delete_sample_request(approved["id"])
		# The document's own guard covers a delete made from Desk.
		with self.assertRaises(frappe.ValidationError):
			frappe.delete_doc("Sample Request", approved["id"])
		self.assertTrue(frappe.db.exists("Sample Request", approved["id"]))

	def test_cancel_refuses_pending_and_issued_requests(self):
		pending = sample_api.create_sample_request(item=self.item, dealer=self.dealer)
		with self.assertRaises(frappe.ValidationError):
			sample_api.cancel_sample_request(pending["id"])

		issued = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		with self.assertRaises(frappe.ValidationError):
			sample_api.cancel_sample_request(issued["sampleRequest"]["id"])
		with self.assertRaises(frappe.ValidationError):
			sample_api.delete_sample_request(issued["sampleRequest"]["id"])

	def test_cancel_and_delete_require_warehouse_or_management_role(self):
		approved = self._approved_request()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			sample_api.cancel_sample_request(approved["id"])
		with self.assertRaises(frappe.PermissionError):
			sample_api.delete_sample_request(approved["id"])

	def test_issue_sources_offers_only_bays_holding_the_item_with_their_batches(self):
		make_bay("SAMPLE-EMPTY-01", bay_type="main", categories=["Vitrified"])
		sources = sample_api.list_issue_sources([self._approved_request()["id"]])

		self.assertEqual([b["code"] for b in sources["bays"]], ["SAMPLE-MAIN-01"])
		self.assertEqual(sources["requiredQty"], 1)
		self.assertTrue(sources["bays"][0]["enough"])
		self.assertEqual([b["batchNumber"] for b in sources["bays"][0]["batches"]], ["SAMPLE-BATCH-1"])

	def test_issue_sources_marks_a_bay_short_of_the_requested_quantity(self):
		sources = sample_api.list_issue_sources([self._approved_request(qty=100000)["id"]])

		self.assertFalse(sources["bays"][0]["enough"])

	def test_issue_sources_requires_warehouse_or_management_role(self):
		request = self._approved_request()
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			sample_api.list_issue_sources([request["id"]])

	def test_record_reconciliation_defaults_action_from_response(self):
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		slip = result["placement"]["id"]

		still_displayed = sample_api.record_reconciliation(slip, "Still Displayed")
		self.assertEqual(still_displayed["action"], "Keep")
		self.assertEqual(sample_api.get_display_placement(slip)["status"], "Active")

		removed = sample_api.record_reconciliation(slip, "Removed")
		self.assertEqual(removed["action"], "Pullback")
		self.assertEqual(sample_api.get_display_placement(slip)["status"], "Removed")

	def test_record_reconciliation_accepts_an_explicit_action_override(self):
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		slip = result["placement"]["id"]

		recon = sample_api.record_reconciliation(slip, "Still Displayed", action="Put-up Replacement")
		self.assertEqual(recon["action"], "Put-up Replacement")

	def test_get_sample_sticker_data_after_issuance(self):
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		request_id = result["sampleRequest"]["id"]

		data = sample_api.get_sample_sticker_data(request_id)
		self.assertEqual(data["itemCode"], self.item)
		self.assertEqual(data["dealer"], self.dealer)
		self.assertEqual(data["qrPayload"], result["sampleRequest"]["sampleQrCode"])
		self.assertTrue(data["qrCode"].startswith("data:image/png;base64,"))

	def test_the_dealers_item_code_is_on_the_sample_and_its_sticker_data(self):
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		request_id = result["sampleRequest"]["id"]
		# Issuing generates a code if the dealer has none; set a known one so the assertion is exact.
		frappe.db.set_value(
			"Item Customer Detail",
			{"parent": self.item, "customer_name": self.dealer},
			"ref_code",
			"ZZZ-0042",
		)

		self.assertEqual(sample_api._serialize_request(frappe.get_doc("Sample Request", request_id))["dealerItemCode"], "ZZZ-0042")
		self.assertEqual(sample_api.get_sample_sticker_data(request_id)["dealerItemCode"], "ZZZ-0042")

	def test_get_sample_sticker_data_refuses_a_not_yet_issued_request(self):
		request = sample_api.create_sample_request(item=self.item, dealer=self.dealer)
		with self.assertRaises(frappe.ValidationError):
			sample_api.get_sample_sticker_data(request["id"])

	def test_the_sample_sticker_is_the_erp_print_format_and_only_once_issued(self):
		from unittest import mock

		from dms_erp import print_api

		request = self._approved_request()
		# Not issued yet: no QR, so nothing to stick on a tile.
		with self.assertRaises(frappe.ValidationError):
			print_api.render_sample_sticker_html(request["id"])

		issued = sample_api.issue_sample(request["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		name = issued["sampleRequest"]["id"]
		fmt = print_api.SAMPLE_STICKER_FORMAT
		# A real Print Format cannot be made here: saving one commits, which the test rollback cannot undo.
		with mock.patch.object(print_api.frappe.db, "exists", return_value=True), mock.patch.object(
			print_api, "_print_from_desk", return_value="<p>sticker</p>"
		) as printed:
			self.assertEqual(print_api.render_sample_sticker_html(name), "<p>sticker</p>")
		printed.assert_called_once_with("Sample Request", name, fmt)

		# The layout is the client's to make in Desk: with none, the message says which one to create.
		with mock.patch.object(print_api.frappe.db, "exists", return_value=False):
			with self.assertRaises(frappe.DoesNotExistError) as ctx:
				print_api.render_sample_sticker_html(name)
		self.assertIn(fmt, str(ctx.exception))

	def test_pullback_display_records_condition_and_decision_without_moving_stock(self):
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		slip = result["placement"]["id"]

		pulled = sample_api.pullback_display(slip, condition="Fair", decision="Clearance")

		self.assertEqual(pulled["status"], "Pulled Back")
		self.assertEqual(pulled["condition"], "Fair")
		self.assertEqual(pulled["pullbackDecision"], "Clearance")

	def test_pullback_display_revokes_catalog_visibility_when_no_placement_remains_active(self):
		self._empty_catalog()
		# Earlier tests in this class leave Active placements for the same dealer+item,
		# which (correctly) keep visibility on -- clear them so this one is the only one.
		frappe.db.set_value(
			"Display Placement Slip", {"dealer": self.dealer, "item": self.item, "status": "Active"}, "status", "Pulled Back"
		)
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		slip = result["placement"]["id"]
		self.assertTrue(dealer_catalog_api.is_visible(self.dealer, self.item))

		sample_api.pullback_display(slip, condition="Fair", decision="Clearance")

		self.assertFalse(dealer_catalog_api.is_visible(self.dealer, self.item))
		# The sample flag is cleared, and the stand-in code row made when the item was switched on goes
		# with the visibility (no real dealer code was ever typed into it).
		item_doc = frappe.get_doc("Item", self.item)
		self.assertFalse([r for r in item_doc.customer_items if r.customer_name == self.dealer and r.custom_sample_issued])

	def test_pullback_display_keeps_visibility_when_another_placement_is_still_active(self):
		self._empty_catalog()
		first = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		second = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")

		sample_api.pullback_display(first["placement"]["id"], condition="Fair", decision="Clearance")

		# The second placement for the same dealer+item is still Active -- visibility must stay on.
		self.assertTrue(dealer_catalog_api.is_visible(self.dealer, self.item))
		self.assertEqual(sample_api.get_display_placement(second["placement"]["id"])["status"], "Active")

	def test_monitoring_reminders_fire_once_per_interval_crossed(self):
		result = sample_api.issue_sample(self._approved_request()["id"], bay="SAMPLE-MAIN-01", batch_no="SAMPLE-BATCH-1")
		slip = result["placement"]["id"]

		sent = sample_api.send_display_monitoring_reminders()
		self.assertEqual(sent, 0)  # just placed today, no interval crossed yet

		frappe.db.set_value("Display Placement Slip", slip, "placement_date", add_months(today(), -4))
		sent = sample_api.send_display_monitoring_reminders()
		self.assertEqual(sent, 1)  # crossed the 3-month mark
		self.assertEqual(frappe.db.get_value("Display Placement Slip", slip, "last_reminder_interval_months"), 3)

		sent_again = sample_api.send_display_monitoring_reminders()
		self.assertEqual(sent_again, 0)  # 3-month reminder already sent, 6 not reached yet
