from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.auth.dealer_api import _dealer_portal_user
from dms_erp.catalog import dealer_catalog_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.sales import dealer_portal_api, dealer_roles, inquiry_api, order_api, quotation_api
from dms_erp.sales import invoice_api
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)


class TestDealerPortalApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Items are on for every dealer by default (client decision, 30 Dec 2026). These tests are about
		# an item that is, and one that is not, in a dealer's catalogue, so they set that up themselves.
		frappe.db.set_single_value("DMS Sales Settings", "enable_all_items_for_dealers", 0)
		cls.addClassCleanup(frappe.db.set_single_value, "DMS Sales Settings", "enable_all_items_for_dealers", 1)
		ensure_company()
		setup_catalog()
		setup_pricing()
		cls.supplier = make_supplier("Dealer Portal Test Supplier")

		cls.dealer = make_dealer("Dealer Portal Test Dealer")
		cls.dealer_user = _dealer_portal_user(cls.dealer)
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)
		cls.other_dealer = make_dealer("Dealer Portal Other Dealer")
		cls.other_dealer_user = _dealer_portal_user(cls.other_dealer)
		cls.other_billing_address, cls.other_shipping_address = make_dealer_addresses(cls.other_dealer)

		cls.item = make_item("DP-TEST-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(cls.dealer, cls.item, True)
		dealer_catalog_api.set_product_visibility(cls.other_dealer, cls.item, True)
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=360, reason="Launch")

		cls.hidden_item = make_item("DP-HIDDEN-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(cls.other_dealer, cls.hidden_item, True)

	def setUp(self):
		frappe.set_user(self.dealer_user)
		# These fixtures hold no stock; every test here that turns an enquiry into an order is about
		# something other than availability, so the stock check is held "available" -- the tests that
		# are about it (TestDealerPortalAvailability below) override it.
		patcher = patch("dms_erp.sales.dealer_portal_api._line_is_available", return_value=True)
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_convert_to_order_refuses_an_enquiry_that_is_not_available(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		with (
			patch("dms_erp.sales.dealer_portal_api._line_is_available", return_value=False),
			self.assertRaises(frappe.ValidationError) as ctx,
		):
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-NOSTOCK")
		self.assertIn("request a quotation", str(ctx.exception))
		self.assertNotEqual(inquiry_api.get_inquiry(inquiry["id"])["status"], "Converted to Order")

	def test_raise_inquiries_keeps_an_optional_po_number(self):
		with_po = dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 0, "enteredBoxes": 2}], customer_po="  PO/2026/77 ")
		without = dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 0, "enteredBoxes": 2}])
		self.assertEqual(frappe.db.get_value("Inquiry", with_po["enquiry"], "customer_po"), "PO/2026/77")
		self.assertFalse(frappe.db.get_value("Inquiry", without["enquiry"], "customer_po"))

	def test_inquiry_lines_say_whether_they_are_available(self):
		with patch("dms_erp.sales.dealer_portal_api._line_is_available", return_value=False):
			self.assertFalse(dealer_portal_api.raise_inquiry(item=self.item, qty=3)["items"][0]["available"])
		self.assertTrue(dealer_portal_api.raise_inquiry(item=self.item, qty=3)["items"][0]["available"])

	def test_check_availability_judges_the_entered_quantity_and_splits_it_across_batches(self):
		batches = [{"batchNumber": "B-BIG", "boxes": 10}, {"batchNumber": "B-SMALL", "boxes": 4}]
		with (
			patch("dms_erp.sales.dealer_portal_api._line_is_available", side_effect=lambda item, boxes, damaged=False: boxes <= 12),
			patch("dms_erp.sales.dealer_portal_api.suggest_batch_combination", return_value={"batches": batches}),
		):
			ok, over = dealer_portal_api.check_availability(
				items=[{"item": self.item, "qty": 0, "enteredBoxes": 12}, {"item": self.item, "qty": 0, "enteredBoxes": 13}]
			)
		self.assertTrue(ok["available"])
		self.assertEqual(ok["batches"], [{"batchNumber": "B-BIG", "boxes": 10}, {"batchNumber": "B-SMALL", "boxes": 2}])
		self.assertFalse(over["available"])
		self.assertEqual(over["batches"], [])

	def test_check_availability_shows_the_batches_of_the_part_that_is_available(self):
		# 20 asked, 14 sellable: not orderable as a whole (`available` stays False, which is what the
		# order gate reads) but the dealer is told which batches the 14 would come from.
		batches = [{"batchNumber": "B-BIG", "boxes": 10}, {"batchNumber": "B-SMALL", "boxes": 4}]
		with (
			patch("dms_erp.sales.dealer_portal_api._line_is_available", side_effect=lambda item, boxes, damaged=False: boxes <= 14),
			patch("dms_erp.sales.dealer_portal_api._sellable_boxes_now", return_value=14),
			patch("dms_erp.sales.dealer_portal_api.suggest_batch_combination", return_value={"batches": batches}),
		):
			(short,) = dealer_portal_api.check_availability(items=[{"item": self.item, "qty": 0, "enteredBoxes": 20}])
		self.assertFalse(short["available"])
		self.assertEqual(short["availableBoxes"], 14)
		self.assertEqual(short["shortfallBoxes"], 6)
		self.assertEqual(short["batches"], batches)

	def test_check_availability_has_no_part_when_nothing_is_sellable(self):
		with (
			patch("dms_erp.sales.dealer_portal_api._line_is_available", return_value=False),
			patch("dms_erp.sales.dealer_portal_api._sellable_boxes_now", return_value=0),
		):
			(none,) = dealer_portal_api.check_availability(items=[{"item": self.item, "qty": 0, "enteredBoxes": 5}])
		self.assertEqual((none["availableBoxes"], none["shortfallBoxes"], none["batches"]), (0, 5, []))

	def test_check_availability_reports_the_first_arrival_of_in_transit_stock(self):
		def line(po, qty, eta, drop_ship=False):
			return {"itemCode": self.item, "po": po, "pendingQty": qty, "expectedReadyDate": eta, "dropShip": drop_ship}

		pending = [
			line("PO-A", 100, add_days(today(), 5)),
			line("PO-B", 40, add_days(today(), 5)),
			line("PO-C", 300, add_days(today(), 30)),
			line("PO-D", 999, add_days(today(), 2), drop_ship=True),  # never reaches Pacific's stock
		]
		with patch("dms_erp.purchase.po_api.list_pending_po_lines", return_value=pending):
			transit = dealer_portal_api._in_transit_by_item({self.item, "NOT-ON-ORDER"})
		self.assertEqual(transit[self.item], {"boxes": 140, "eta": add_days(today(), 5), "days": 5, "totalBoxes": 440})
		self.assertNotIn("NOT-ON-ORDER", transit)

	def test_in_transit_that_is_overdue_counts_as_due_now_and_an_undated_line_has_no_days(self):
		overdue = [{"itemCode": self.item, "po": "PO-LATE", "pendingQty": 12, "expectedReadyDate": add_days(today(), -4), "dropShip": False}]
		with patch("dms_erp.purchase.po_api.list_pending_po_lines", return_value=overdue):
			self.assertEqual(dealer_portal_api._in_transit_by_item({self.item})[self.item]["days"], 0)
		undated = [{"itemCode": self.item, "po": "PO-NODATE", "pendingQty": 8, "expectedReadyDate": None, "dropShip": False}]
		with patch("dms_erp.purchase.po_api.list_pending_po_lines", return_value=undated):
			self.assertEqual(
				dealer_portal_api._in_transit_by_item({self.item})[self.item],
				{"boxes": 8, "eta": None, "days": None, "totalBoxes": 8},
			)

	def test_get_catalog_shows_every_sellable_item_but_flags_unassigned_ones(self):
		# ISS-2026-00644: hidden_item is sellable but never assigned to self.dealer --
		# it still shows up in Browse, just not orderable.
		page = dealer_portal_api.get_catalog()
		by_code = {row["code"]: row for row in page["items"]}
		self.assertIn(self.item, by_code)
		self.assertTrue(by_code[self.item]["orderable"])
		self.assertIn(self.hidden_item, by_code)
		self.assertFalse(by_code[self.hidden_item]["orderable"])

	def test_get_catalog_search_also_matches_colour_and_design_attributes(self):
		# Replaces the dealer portal's four standalone attribute dropdown filters --
		# typing the attribute value into the one search box should find it too, not
		# just an item-name match.
		frappe.db.set_value("Item", self.item, "custom_colour_attribute_1", "Rustic Grey")
		try:
			page = dealer_portal_api.get_catalog(search="Rustic Grey")
			codes = [row["code"] for row in page["items"]]
			self.assertIn(self.item, codes)
			self.assertNotIn(self.hidden_item, codes)
		finally:
			frappe.db.set_value("Item", self.item, "custom_colour_attribute_1", None)

	def test_get_catalog_search_still_matches_item_name(self):
		page = dealer_portal_api.get_catalog(search=self.item)
		codes = [row["code"] for row in page["items"]]
		self.assertIn(self.item, codes)

	def test_catalog_entry_exposes_only_this_dealers_own_code_not_the_full_list(self):
		from dms_erp.catalog.api import update_product

		frappe.set_user("Administrator")
		update_product(
			self.item,
			{
				"dealerCodes": [
					{"dealer": self.dealer, "customer_item_code": "MY-OWN-CODE", "sample_issued": 1},
					{"dealer": self.other_dealer, "customer_item_code": "THEIR-CODE", "sample_issued": 1},
				]
			},
		)
		frappe.set_user(self.dealer_user)

		entry = dealer_portal_api.get_item(self.item)
		self.assertEqual(entry["dealerCode"], "MY-OWN-CODE")
		self.assertNotIn("dealerCodes", entry)
		self.assertNotIn("THEIR-CODE", str(entry))

	def test_get_item_shows_an_unassigned_item_as_not_orderable(self):
		# ISS-2026-00644: viewing is sellability-gated, not assignment-gated --
		# `orderable: false` is what actually stops a dealer booking it.
		entry = dealer_portal_api.get_item(self.hidden_item)
		self.assertFalse(entry["orderable"])

	def test_get_item_rejects_a_nonexistent_item(self):
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_item("NO-SUCH-ITEM")

	def test_get_item_never_carries_the_raw_staff_facing_stock_total(self):
		"""Client finding "stock accuracy" — a dealer only ever sees availableStockQty;
		the raw stockQty total (which would include damage/display-bay stock) is
		dropped the same way dealerCodes/dealerPrice already are."""
		entry = dealer_portal_api.get_item(self.item)
		self.assertNotIn("stockQty", entry)
		self.assertIn("availableStockQty", entry)

	def test_get_excluded_stock_matches_catalog_apis_warehouse_breakdown(self):
		with patch(
			"dms_erp.warehouse.utils.excluded_stock_for_item", return_value=[{"bayType": "display", "boxes": 2}]
		):
			rows = dealer_portal_api.get_excluded_stock(self.item)
		self.assertEqual(rows, [{"bayType": "display", "boxes": 2}])

	def test_get_excluded_stock_rejects_a_nonexistent_item(self):
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_excluded_stock("NO-SUCH-ITEM")

	def test_resolve_code_by_the_dealers_own_mapped_code(self):
		from dms_erp.catalog.api import update_product

		frappe.set_user("Administrator")
		update_product(self.item, {"dealerCodes": [{"dealer": self.dealer, "customer_item_code": "DLR-OWN-1", "sample_issued": 0}]})
		frappe.set_user(self.dealer_user)

		found = dealer_portal_api.resolve_code("DLR-OWN-1")
		self.assertEqual(found["code"], self.item)

	def test_resolve_code_falls_back_to_the_company_item_code(self):
		found = dealer_portal_api.resolve_code(self.item)
		self.assertEqual(found["code"], self.item)

	def test_resolve_code_finds_an_unassigned_item_but_marks_it_not_orderable(self):
		# ISS-2026-00644: resolve_code (company-code fallback) is sellability-gated,
		# not assignment-gated, same as get_catalog/get_item.
		found = dealer_portal_api.resolve_code(self.hidden_item)
		self.assertEqual(found["code"], self.hidden_item)
		self.assertFalse(found["orderable"])

	def test_resolve_code_returns_none_for_a_nonexistent_item(self):
		self.assertIsNone(dealer_portal_api.resolve_code("NO-SUCH-ITEM"))

	def test_raise_inquiry_is_web_sourced_and_unassigned(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=20, remarks="Need urgently")
		self.assertEqual(inquiry["source"], "Web")
		self.assertEqual(inquiry["dealerId"], self.dealer)
		self.assertIsNone(inquiry["assignedTo"])

	def test_raise_inquiry_allows_an_item_outside_the_catalog(self):
		# ISS-2026-00644: inquiry is the allowed action on an unassigned item --
		# convert_to_order below is what's actually blocked.
		inquiry = dealer_portal_api.raise_inquiry(item=self.hidden_item, qty=5)
		self.assertEqual(inquiry["items"][0]["productId"], self.hidden_item)

	def test_inquiries_carry_orderable_for_the_convert_button(self):
		# ISS-2026-00644: the portal hides "Convert to order" when this is false.
		assigned = dealer_portal_api.raise_inquiry(item=self.item, qty=5)
		unassigned = dealer_portal_api.raise_inquiry(item=self.hidden_item, qty=5)
		self.assertTrue(assigned["orderable"])
		self.assertFalse(unassigned["orderable"])
		# 12 Nov 2026 rebuild: get_my_inquiry/list_my_inquiries go through
		# _serialize_dealer_inquiry, which sets orderable per item row (an
		# Inquiry can hold several items now); raise_inquiry's own return above
		# still sets it at the top level, back-compat for its single-item shape.
		self.assertTrue(dealer_portal_api.get_my_inquiry(assigned["id"])["items"][0]["orderable"])
		self.assertFalse(dealer_portal_api.get_my_inquiry(unassigned["id"])["items"][0]["orderable"])
		listed = {i["id"]: i["items"][0]["orderable"] for i in dealer_portal_api.list_my_inquiries(limit=50)["items"]}
		self.assertFalse(listed[unassigned["id"]])

	def test_raise_inquiry_damaged_stock_status_derives_from_damage_bay_only(self):
		"""ISS-2026-00678 -- a damaged-stock request's status must reflect the
		Damages Bay's own qty, not total_stock_for_item (which blends it with
		regular stock and would report "Available" even when the Damages Bay
		alone can't cover it)."""
		from dms_erp.warehouse import allocation_api
		from dms_erp.warehouse.test_fixtures import make_bay

		item = make_item("DP-DAMAGED-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(self.dealer, item, True)
		pricing_api.ensure_price_record(item, self.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=item, final_price=360, reason="Launch")

		main_bay = make_bay("DP-DAMAGED-MAIN-01", bay_type="main", categories=["Vitrified"])
		damage_bay = make_bay("DP-DAMAGED-DMG-01", bay_type="damage", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=item, batch_no="DP-DAMAGED-B1", total_qty=100, lines=[{"bay": main_bay["code"], "qty": 100}], supplier=self.supplier
		)
		allocation_api.create_allocation(
			item=item, batch_no="DP-DAMAGED-B2", total_qty=2, lines=[{"bay": damage_bay["code"], "qty": 2}], supplier=self.supplier
		)

		# Regular inquiry: on_hand=102 (blended total) comfortably covers qty=5.
		normal = dealer_portal_api.raise_inquiry(item=item, qty=5)
		self.assertEqual(normal["items"][0]["availabilityStatus"], "Available")
		self.assertFalse(normal["items"][0]["damagedStock"])

		# Damaged-stock inquiry for the same item: only 2 boxes actually sit in
		# the Damages Bay, so qty=5 against it is Partially Available.
		damaged = dealer_portal_api.raise_inquiry(item=item, qty=5, damaged_stock=True)
		self.assertEqual(damaged["items"][0]["availabilityStatus"], "Partially Available")
		self.assertTrue(damaged["items"][0]["damagedStock"])

	def test_raise_inquiries_accepts_damaged_stock_per_line(self):
		result = dealer_portal_api.raise_inquiries(
			items=[{"item": self.item, "qty": 2, "damagedStock": True}, {"item": self.hidden_item, "qty": 1}]
		)
		by_item = {row["productId"]: row for row in result["items"]}
		self.assertTrue(by_item[self.item]["damagedStock"])
		self.assertFalse(by_item[self.hidden_item]["damagedStock"])

	def test_raising_an_enquiry_on_an_item_that_does_not_exist_says_so_plainly(self):
		with self.assertRaises(frappe.PermissionError) as refused:
			dealer_portal_api.raise_inquiry(item="NO-SUCH-ITEM", qty=1)

		self.assertEqual(str(refused.exception), "NO-SUCH-ITEM is not a valid item.")
		self.assertNotIn("Row #", str(refused.exception))

	def test_convert_to_order_rejects_an_unassigned_item(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.hidden_item, qty=5)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-UNASSIGNED")

	def test_convert_to_order_requires_a_customer_po(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="")

	def test_convert_to_order_sets_po_no_and_the_inquiry_closes_when_pacific_submits(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		order = dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-DEALER-001")

		# What a dealer sends is a draft: Pacific reviews and submits it, and that is what closes the enquiry.
		self.assertEqual(order["stage"], "Draft")
		self.assertEqual(order["customerPo"], "PO-DEALER-001")
		self.assertEqual(order["dealerId"], self.dealer)
		frappe.set_user("Administrator")
		self.assertNotEqual(inquiry_api.get_inquiry(inquiry["id"])["status"], "Converted to Order")
		self.assertEqual(inquiry_api.get_inquiry(inquiry["id"])["linkedSalesOrder"], order["id"])
		order_api.submit_draft_order(order["id"])
		self.assertEqual(inquiry_api.get_inquiry(inquiry["id"])["status"], "Converted to Order")
		self.assertEqual(inquiry_api.get_inquiry(inquiry["id"])["customerPo"], "PO-DEALER-001")

	def test_a_dealers_order_is_a_draft_they_can_see_and_a_staff_draft_is_not(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		order = dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-DRAFT")

		self.assertEqual(frappe.db.get_value("Sales Order", order["id"], "docstatus"), 0)
		self.assertIn(order["id"], [row["id"] for row in dealer_portal_api.list_my_orders()["items"]])
		self.assertIn(order["id"], [row["id"] for row in dealer_portal_api.list_my_orders(stage_group="open")["items"]])
		self.assertEqual(dealer_portal_api.get_my_order(order["id"])["stage"], "Draft")
		with self.assertRaises(frappe.ValidationError):  # one draft per enquiry
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-DRAFT-2")

		frappe.set_user("Administrator")
		staff_draft = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 1}],
			expected_dispatch=add_days(today(), 5),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			save_as_draft=True,
		)
		frappe.set_user(self.dealer_user)
		self.assertNotIn(staff_draft["id"], [row["id"] for row in dealer_portal_api.list_my_orders()["items"]])
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_order(staff_draft["id"])

	def test_a_dealer_can_withdraw_their_draft_request_and_send_the_enquiry_again(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		order = dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-WITHDRAW")

		# A dev bench that rolls tests back reuses order numbers, and an earlier order of the same number may
		# have left an approval pointing at it; a real draft never has one, and it would block the delete.
		frappe.db.delete("Approval Request", {"reference_doctype": "Sales Order", "reference_name": order["id"]})
		result = dealer_portal_api.cancel_my_order(order["id"], "changed my mind")

		self.assertTrue(result["cancelled"])
		self.assertEqual(result["order"]["stage"], "Cancelled")
		self.assertFalse(frappe.db.exists("Sales Order", order["id"]))
		self.assertNotIn(order["id"], [row["id"] for row in dealer_portal_api.list_my_orders()["items"]])
		frappe.set_user("Administrator")
		self.assertIsNone(inquiry_api.get_inquiry(inquiry["id"])["linkedSalesOrder"])
		self.assertTrue(frappe.db.exists("Comment", {"reference_doctype": "Inquiry", "reference_name": inquiry["id"], "content": ["like", "%withdrew%"]}))
		frappe.set_user(self.dealer_user)
		# The enquiry is free again: the one-draft-per-enquiry rule no longer blocks a new request.
		again = dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-WITHDRAW-2")
		self.assertEqual(again["stage"], "Draft")

	def test_a_dealer_cannot_cancel_a_draft_staff_are_preparing(self):
		frappe.set_user("Administrator")
		staff_draft = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 1}],
			expected_dispatch=add_days(today(), 5),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
			save_as_draft=True,
		)
		frappe.set_user(self.dealer_user)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.cancel_my_order(staff_draft["id"])
		self.assertTrue(frappe.db.exists("Sales Order", staff_draft["id"]))

	def test_a_dealer_can_cancel_a_confirmed_order_inside_the_window(self):
		frappe.set_user("Administrator")
		confirmed = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 1}],
			expected_dispatch=add_days(today(), 5),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		frappe.set_user(self.dealer_user)
		result = dealer_portal_api.cancel_my_order(confirmed["id"], "not needed")
		self.assertTrue(result["cancelled"])
		self.assertEqual(frappe.db.get_value("Sales Order", confirmed["id"], "custom_fulfillment_stage"), "Cancelled")

	def test_a_dealer_cannot_cancel_an_order_that_has_been_dispatched(self):
		"""Inside the 24-hour window the self-cancel branch flips the stage straight to Cancelled; once the goods
		have left there is a delivery note and maybe an invoice behind it, which only a person can unwind."""
		frappe.set_user("Administrator")
		dispatched = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 1}],
			expected_dispatch=add_days(today(), 5),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		frappe.db.set_value("Sales Order", dispatched["id"], "custom_fulfillment_stage", "Dispatched")
		frappe.set_user(self.dealer_user)

		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.cancel_my_order(dispatched["id"], "changed my mind")
		self.assertEqual(frappe.db.get_value("Sales Order", dispatched["id"], "custom_fulfillment_stage"), "Dispatched")

	def test_convert_to_order_rejects_an_inquiry_that_belongs_to_another_dealer(self):
		frappe.set_user(self.other_dealer_user)
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		frappe.set_user(self.dealer_user)

		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-X")

	def test_convert_to_order_rejects_an_already_converted_inquiry(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-1")

		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-2")

	@patch("dms_erp.sales.dealer_portal_api._create_order")
	def test_convert_to_order_never_leaks_erpnext_native_html_or_emails(self, mock_create_order):
		# A real report: ERPNext's own native Sales Order credit-limit check (not
		# anything this app raises itself) throws an HTML-formatted message naming
		# internal Credit Controller users and their emails -- convert_to_order
		# must never forward that verbatim to a dealer.
		mock_create_order.side_effect = frappe.ValidationError(
			"Credit limit has been crossed for customer Medha - 1(37290.0/1000.0)<br><br>"
			"Please contact any of the following users to extend the credit limits for Medha - 1: "
			"<br><br> <ul><li>Karthik Mxt (karthikeyan@micronxt.com)</li></ul>."
		)
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)

		with self.assertRaises(frappe.ValidationError) as ctx:
			dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-HTML-TEST")

		message = str(ctx.exception)
		self.assertNotIn("<", message)
		self.assertNotIn("micronxt.com", message)
		self.assertNotIn("Karthik", message)
		self.assertIn("Credit limit has been crossed for customer Medha - 1", message)
		self.assertIn("Pacific representative", message)

	def test_list_my_inquiries_never_shows_another_dealers_inquiries(self):
		dealer_portal_api.raise_inquiry(item=self.item, qty=1)
		frappe.set_user(self.other_dealer_user)
		dealer_portal_api.raise_inquiry(item=self.item, qty=2)

		frappe.set_user(self.dealer_user)
		mine = dealer_portal_api.list_my_inquiries()
		self.assertTrue(all(row["dealerId"] == self.dealer for row in mine["items"]))

	def test_list_my_orders_never_shows_another_dealers_orders(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-MINE")

		frappe.set_user(self.other_dealer_user)
		other_inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		dealer_portal_api.convert_to_order(inquiry=other_inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-THEIRS")
		mine = dealer_portal_api.list_my_orders()
		self.assertTrue(all(row["dealerId"] == self.other_dealer for row in mine["items"]))

	def _make_dealer_order(self):
		return order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 1}],
			expected_dispatch=add_days(today(), 5),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)

	def test_list_my_orders_stage_group_open_covers_confirmed_through_dispatched(self):
		"""Client refinement, 27 Oct 2026 -- the portal's "Open" tab groups Confirmed/
		Picking/Ready to Dispatch/Dispatched into one filter (no separate "Pending"
		tab -- a just-placed order is Open from the start). Cancelled is its own
		plain `stage` filter. Delivered is deliberately in neither tab
		(client-confirmed gap -- see OPEN_ORDER_STAGES' own comment)."""
		confirmed_order = self._make_dealer_order()
		picking_order = self._make_dealer_order()
		order_api.advance_order_stage(picking_order["id"], "Picking")
		delivered_order = self._make_dealer_order()
		frappe.db.set_value("Sales Order", delivered_order["id"], "custom_fulfillment_stage", "Delivered")
		cancelled_order = self._make_dealer_order()
		order_api.advance_order_stage(cancelled_order["id"], "Cancelled")

		frappe.set_user(self.dealer_user)
		open_tab = dealer_portal_api.list_my_orders(stage_group="open")
		ids = [row["id"] for row in open_tab["items"]]
		self.assertIn(confirmed_order["id"], ids)
		self.assertIn(picking_order["id"], ids)
		self.assertNotIn(delivered_order["id"], ids)
		self.assertNotIn(cancelled_order["id"], ids)

		cancelled_tab = dealer_portal_api.list_my_orders(stage="Cancelled")
		self.assertIn(cancelled_order["id"], [row["id"] for row in cancelled_tab["items"]])

	def test_get_my_order_rejects_another_dealers_order(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		order = dealer_portal_api.convert_to_order(inquiry=inquiry["id"], expected_dispatch=add_days(today(), 7), customer_po="PO-MINE-2")

		frappe.set_user(self.other_dealer_user)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_order(order["id"])

	def test_get_my_inquiry_rejects_another_dealers_inquiry(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=1)

		frappe.set_user(self.other_dealer_user)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_inquiry(inquiry["id"])

	def test_my_dues_is_zero_with_no_invoices_raised_yet(self):
		self.assertEqual(dealer_portal_api.my_dues(), {"outstanding": 0.0})

	def test_my_profile_returns_this_dealers_own_customer_fields(self):
		profile = dealer_portal_api.my_profile()
		self.assertEqual(profile["id"], self.dealer)
		self.assertEqual(profile["name"], self.dealer)

	def test_my_profile_reports_whether_a_password_is_set(self):
		# Drives the portal's post-OTP "set an email + password" prompt.
		from frappe.utils.password import update_password

		frappe.db.sql("delete from `__Auth` where doctype='User' and fieldname='password' and name=%s", (self.dealer_user,))
		self.assertFalse(dealer_portal_api.my_profile()["hasPassword"])
		update_password(self.dealer_user, "a-long-password-1")
		self.assertTrue(dealer_portal_api.my_profile()["hasPassword"])

	def test_my_orders_never_carry_pacific_internal_fields(self):
		from frappe.utils import add_days, today

		frappe.set_user("Administrator")
		order = order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 1}],
			expected_dispatch=add_days(today(), 5),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		frappe.set_user(self.dealer_user)

		for o in (dealer_portal_api.get_my_order(order["id"]), *dealer_portal_api.list_my_orders()["items"]):
			for key in ("channel", "owner", "advanceConfirmed", "advance", "reservation", "deliveryNotes"):
				self.assertNotIn(key, o)
			self.assertTrue(all("by" not in e for e in o["history"]))

	def test_suggest_alternatives_excludes_the_item_itself(self):
		alternatives = dealer_portal_api.suggest_alternatives(item=self.item)
		self.assertNotIn(self.item, [row["code"] for row in alternatives])

	# ---- Price follows the role's "See prices in the portal" tick ---------------------

	def _tick_see_price(self, on: bool):
		# The dealer's own role, whichever it is, so the test does not depend on the shipped defaults
		# (Accounts on, Sales off) or on what the site has ticked.
		role = dealer_roles.role_for_user()
		frappe.db.set_single_value("DMS Sales Settings", dealer_roles.setting_field(role, "see_price"), 1 if on else 0)

	def _every_catalog_view(self):
		"""The four places the catalog hands a dealer an item, since the permission was once applied
		to orders, quotations and invoices only and these four sent every price regardless."""
		views = {
			"get_item": dealer_portal_api.get_item(self.item),
			"resolve_code": dealer_portal_api.resolve_code(self.item),
		}
		views.update({f"get_catalog/{row['code']}": row for row in dealer_portal_api.get_catalog(search=self.item, limit=100)["items"]})
		views.update({f"suggest_alternatives/{row['code']}": row for row in dealer_portal_api.suggest_alternatives(item=self.item)})
		return views

	def test_the_catalog_carries_a_price_when_the_role_may_see_prices(self):
		self._tick_see_price(True)
		views = self._every_catalog_view()
		self.assertIn(self.item, [row["code"] for row in dealer_portal_api.get_catalog(search=self.item, limit=100)["items"]])
		for name, row in views.items():
			self.assertIn("price", row, name)
			self.assertNotIn("dealerPrice", row, name)

	def test_the_catalog_carries_no_price_when_the_role_may_not_see_prices(self):
		# Not a null price: a null is "no price resolved", shown as Price on request, which would say
		# a price exists but is unpublished. The key is simply absent, and the item has an approved
		# price (setUpClass), so its absence is the permission and not an empty price list.
		self._tick_see_price(False)
		views = self._every_catalog_view()
		self.assertIn(self.item, [row["code"] for row in dealer_portal_api.get_catalog(search=self.item, limit=100)["items"]])
		for name, row in views.items():
			self.assertNotIn("price", row, name)
			self.assertNotIn("dealerPrice", row, name)

	def test_the_dealers_own_price_switch_hides_the_catalog_price_even_for_a_role_that_may_see_prices(self):
		"""BRD C.13.1 shows the price "if enabled for that dealer". "Show price in dealer portal" on the dealer form
		was saved but no longer read once roles took over, so unticking it hid nothing."""
		self._tick_see_price(True)
		frappe.db.set_value("Customer", self.dealer, "custom_price_visible", 0)
		for name, row in self._every_catalog_view().items():
			self.assertNotIn("price", row, name)

		frappe.db.set_value("Customer", self.dealer, "custom_price_visible", 1)
		for name, row in self._every_catalog_view().items():
			self.assertIn("price", row, name)

	def test_raised_and_listed_enquiries_never_carry_a_price(self):
		inquiry = dealer_portal_api.raise_inquiry(item=self.item, qty=3)
		self.assertNotIn("price", inquiry)
		self.assertNotIn("price", dealer_portal_api.get_my_inquiry(inquiry["id"]))
		for row in dealer_portal_api.list_my_inquiries()["items"]:
			self.assertNotIn("price", row)

	@patch("dms_erp.sales.dealer_portal_api.all_batches")
	@patch("dms_erp.sales.dealer_portal_api.top_batches")
	def test_item_detail_lists_every_batch_but_the_catalog_list_stays_a_preview(self, mock_top, mock_all):
		batches = [{"batchNumber": f"B{i}", "itemCode": self.item, "itemName": "x", "boxes": 10 - i} for i in range(5)]
		mock_all.return_value = batches
		mock_top.return_value = batches[:3]

		self.assertEqual(len(dealer_portal_api.get_item(self.item)["topBatches"]), 5)
		self.assertEqual(len(dealer_portal_api.resolve_code(self.item)["topBatches"]), 5)
		listed = {row["code"]: row for row in dealer_portal_api.get_catalog(limit=100)["items"]}
		self.assertEqual(len(listed[self.item]["topBatches"]), 3)

	# ---- Separate section for items outside the dealer's catalogue ------------------

	def test_get_catalog_scope_splits_assigned_from_other_items(self):
		assigned = {row["code"] for row in dealer_portal_api.get_catalog(scope="assigned", limit=100)["items"]}
		other = {row["code"] for row in dealer_portal_api.get_catalog(scope="other", limit=100)["items"]}
		self.assertIn(self.item, assigned)
		self.assertNotIn(self.hidden_item, assigned)
		self.assertIn(self.hidden_item, other)
		self.assertNotIn(self.item, other)
		self.assertFalse(assigned & other)

	# ---- Several items in one enquiry -----------------------------------------------

	def test_raise_inquiries_creates_one_inquiry_with_every_item_as_a_row(self):
		# 12 Nov 2026 rebuild (BRD D.3) -- these all land as rows on the SAME
		# Inquiry now, not N separate records glued together by a request_group
		# string (that field and the whole workaround are gone).
		result = dealer_portal_api.raise_inquiries(
			items=[{"item": self.item, "qty": 5}, {"item": self.hidden_item, "qty": 8}], remarks="For a site in Mysore"
		)
		self.assertEqual(len(result["items"]), 2)
		inquiry_id = result["requestGroup"]
		self.assertEqual(inquiry_id, result["enquiry"])
		self.assertEqual(frappe.db.count("Inquiry Item", {"parent": inquiry_id}), 2)
		self.assertEqual(frappe.db.get_value("Inquiry", inquiry_id, "source"), "Web")
		self.assertEqual(frappe.db.get_value("Inquiry", inquiry_id, "dealer"), self.dealer)
		self.assertEqual(frappe.db.get_value("Inquiry", inquiry_id, "remarks"), "For a site in Mysore")
		by_item = {row["productId"]: row for row in result["items"]}
		self.assertTrue(by_item[self.item]["orderable"])
		self.assertFalse(by_item[self.hidden_item]["orderable"])

	def test_raise_inquiries_accepts_a_json_string_like_a_form_post(self):
		import json

		result = dealer_portal_api.raise_inquiries(items=json.dumps([{"item": self.item, "qty": 2}]))
		self.assertEqual(len(result["items"]), 1)

	def test_raise_inquiries_validates_everything_before_creating_anything(self):
		before = frappe.db.count("Inquiry", {"dealer": self.dealer})
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 1}, {"item": "NO-SUCH-ITEM", "qty": 1}])
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 1}, {"item": self.item, "qty": 2}])
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 0}])
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.raise_inquiries(items=[])
		self.assertEqual(frappe.db.count("Inquiry", {"dealer": self.dealer}), before)

	# ---- One enquiry, however many items it holds -----------------------------------

	def _third_item(self):
		return make_item("DP-THIRD-ITEM", "Vitrified")

	def test_items_raised_together_come_back_as_one_enquiry(self):
		third = self._third_item()
		result = dealer_portal_api.raise_inquiries(
			items=[{"item": self.item, "qty": 5}, {"item": self.hidden_item, "qty": 8}, {"item": third, "qty": 3}]
		)
		group = result["requestGroup"]

		enquiries = {e["id"]: e for e in dealer_portal_api.list_my_enquiries(limit=100)["items"]}
		self.assertIn(group, enquiries)
		enquiry = enquiries[group]
		self.assertEqual(enquiry["itemCount"], 3)
		self.assertEqual({i["productId"] for i in enquiry["items"]}, {self.item, self.hidden_item, third})
		self.assertTrue(all(i.get("productName") for i in enquiry["items"]))

	def test_a_single_item_enquiry_is_an_enquiry_of_one(self):
		single = dealer_portal_api.raise_inquiry(item=self.item, qty=4)
		enquiries = {e["id"]: e for e in dealer_portal_api.list_my_enquiries(limit=100)["items"]}
		self.assertEqual(enquiries[single["id"]]["itemCount"], 1)

	def test_enquiries_are_paged_by_enquiry_never_splitting_one(self):
		third = self._third_item()
		dealer_portal_api.raise_inquiry(item=self.item, qty=1)
		result = dealer_portal_api.raise_inquiries(
			items=[{"item": self.item, "qty": 5}, {"item": self.hidden_item, "qty": 8}, {"item": third, "qty": 3}]
		)

		first_page = dealer_portal_api.list_my_enquiries(limit=1)
		self.assertEqual(len(first_page["items"]), 1)
		# The newest enquiry is the 3-item one, whole -- not one of its three records.
		self.assertEqual(first_page["items"][0]["id"], result["requestGroup"])
		self.assertEqual(first_page["items"][0]["itemCount"], 3)
		self.assertGreaterEqual(first_page["total"], 2)

	def test_an_enquiry_status_is_a_single_workflow_status_for_the_whole_inquiry(self):
		# 12 Nov 2026 rebuild -- there's only one real Inquiry record per enquiry now
		# (never several records glued together by request_group), so there's no
		# "Mixed" status to compute any more: the whole enquiry's workflow status is
		# just that one Inquiry's own status, whatever its items' own stock
		# availability looks like individually.
		third = self._third_item()
		result = dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 5}, {"item": third, "qty": 3}])
		group = result["requestGroup"]
		shared = dealer_portal_api.get_my_enquiry(group)
		self.assertEqual(shared["status"], "Open")

		frappe.db.set_value("Inquiry", group, "status", "Quoted")
		self.assertEqual(dealer_portal_api.get_my_enquiry(group)["status"], "Quoted")

	def test_get_my_enquiry_returns_a_group_or_a_single_and_never_another_dealers(self):
		result = dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 5}, {"item": self.hidden_item, "qty": 8}])
		group = result["requestGroup"]
		self.assertEqual(dealer_portal_api.get_my_enquiry(group)["itemCount"], 2)
		single = dealer_portal_api.raise_inquiry(item=self.item, qty=2)
		self.assertEqual(dealer_portal_api.get_my_enquiry(single["id"])["itemCount"], 1)

		frappe.set_user(self.other_dealer_user)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_enquiry(group)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_enquiry(single["id"])

	# ---- Quotations the dealer receives and accepts ---------------------------------

	def _staff_quotation(self, dealer=None, inquiries=None, validity_days=7, freight=1200):
		dealer = dealer or self.dealer
		frappe.set_user("Administrator")
		try:
			billing, shipping = make_dealer_addresses(dealer)
			return quotation_api.create_quotation(
				dealer=dealer,
				lines=[{"item": self.item, "qty": 10}],
				markup_pct=12,
				customer_address=billing,
				shipping_address_name=shipping,
				freight=freight,
				validity_days=validity_days,
				inquiries=inquiries,
			)
		finally:
			frappe.set_user(self.dealer_user)

	def test_dealer_sees_their_quotation_without_any_internal_numbers(self):
		quotation = self._staff_quotation()

		listed = {row["id"]: row for row in dealer_portal_api.list_my_quotations()["items"]}
		self.assertIn(quotation["id"], listed)
		detail = dealer_portal_api.get_my_quotation(quotation["id"])
		self.assertTrue(detail["canAccept"])
		self.assertEqual(detail["lines"][0]["itemCode"], self.item)
		self.assertEqual(detail["lines"][0]["rate"], 403)  # round(360 * 1.12)
		self.assertEqual(detail["freight"], 1200)
		self.assertEqual(detail["totalPayable"], detail["netTotal"] + detail["totalTaxesAndCharges"] + 1200)
		# Pacific's own markup %, sales channel and the item's purchase cost are staff-only.
		for key in ("markupPct", "channel"):
			self.assertNotIn(key, detail)
		for line in detail["lines"]:
			self.assertNotIn("purchaseCost", line)
			self.assertNotIn("belowPurchaseCost", line)

	def test_a_dealer_never_sees_another_dealers_quotation(self):
		quotation = self._staff_quotation(dealer=self.other_dealer)
		self.assertNotIn(quotation["id"], [row["id"] for row in dealer_portal_api.list_my_quotations()["items"]])
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_quotation(quotation["id"])
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.accept_quotation(quotation["id"], add_days(today(), 10), "PO-STOLEN")

	def test_accepting_a_quotation_places_the_order_as_quoted_with_the_dealers_po(self):
		first = dealer_portal_api.raise_inquiry(item=self.item, qty=10)
		second = dealer_portal_api.raise_inquiry(item=self.item, qty=4)
		quotation = self._staff_quotation(inquiries=[first["id"], second["id"]])

		order = dealer_portal_api.accept_quotation(quotation["id"], add_days(today(), 10), "  PO-ACCEPT-1 ")

		self.assertEqual(order["customerPo"], "PO-ACCEPT-1")
		self.assertEqual(order["sourceType"], "Quotation")
		self.assertEqual(order["sourceRef"], quotation["id"])
		self.assertEqual(order["lines"][0]["rate"], 403)
		self.assertEqual(order["lines"][0]["qty"], 10)
		# Every inquiry the quotation covered closes, not only the first one.
		for inquiry in (first, second):
			self.assertEqual(frappe.db.get_value("Inquiry", inquiry["id"], "status"), "Converted to Order")
			self.assertEqual(frappe.db.get_value("Inquiry", inquiry["id"], "linked_sales_order"), order["id"])
		self.assertFalse(dealer_portal_api.get_my_quotation(quotation["id"])["canAccept"])

	def test_a_quotation_cannot_be_accepted_twice(self):
		quotation = self._staff_quotation()
		dealer_portal_api.accept_quotation(quotation["id"], add_days(today(), 10), "PO-ONCE")
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.accept_quotation(quotation["id"], add_days(today(), 10), "PO-TWICE")

	def test_accepting_needs_a_po_number(self):
		quotation = self._staff_quotation()
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.accept_quotation(quotation["id"], add_days(today(), 10), "   ")

	def test_an_expired_quotation_cannot_be_accepted(self):
		quotation = self._staff_quotation()
		frappe.db.set_value("Quotation", quotation["id"], "valid_till", add_days(today(), -1))
		detail = dealer_portal_api.get_my_quotation(quotation["id"])
		self.assertFalse(detail["canAccept"])
		self.assertEqual(detail["status"], "Expired")
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.accept_quotation(quotation["id"], add_days(today(), 10), "PO-LATE")

	# ---- Invoices on the portal -----------------------------------------------------

	def _invoice_for(self, dealer):
		# Undone after the test: an invoice left in the shared class transaction would
		# otherwise leak into test_my_dues_is_zero_with_no_invoices_raised_yet.
		savepoint = f"dp_invoice_{dealer.replace(' ', '_')}"
		frappe.db.savepoint(savepoint)
		self.addCleanup(frappe.db.rollback, save_point=savepoint)
		frappe.set_user("Administrator")
		try:
			billing, shipping = make_dealer_addresses(dealer)
			order = order_api.create_order(
				dealer=dealer,
				lines=[{"item": self.item, "qty": 2}],
				expected_dispatch=add_days(today(), 5),
				customer_address=billing,
				shipping_address_name=shipping,
			)
			frappe.db.set_value("Sales Order", order["id"], "custom_fulfillment_stage", "Dispatched")
			invoice = order_api.create_sales_invoice(order["id"])
			# A dealer only ever sees submitted invoices.
			invoice_api.submit_sales_invoice(invoice["id"])
			return invoice["id"]
		finally:
			frappe.set_user(self.dealer_user)

	def test_dealer_sees_only_their_own_invoices(self):
		mine = self._invoice_for(self.dealer)
		theirs = self._invoice_for(self.other_dealer)

		listed = [row["id"] for row in dealer_portal_api.list_my_invoices(limit=100)["items"]]
		self.assertIn(mine, listed)
		self.assertNotIn(theirs, listed)
		detail = dealer_portal_api.get_my_invoice(mine)
		self.assertEqual(detail["id"], mine)
		self.assertEqual(detail["items"][0]["itemCode"], self.item)
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_my_invoice(theirs)

	def test_invoice_search_finds_by_number(self):
		mine = self._invoice_for(self.dealer)
		found = [row["id"] for row in dealer_portal_api.list_my_invoices(search=mine)["items"]]
		self.assertEqual(found, [mine])
		self.assertEqual(dealer_portal_api.list_my_invoices(search="NO-SUCH-INVOICE")["items"], [])

	# ---- The alternative item staff set --------------------------------------------

	def _with_alternative(self, alt_code):
		from dms_erp.catalog.api import _set_alt_item

		out_of_stock = make_item("DP-ALT-SOURCE", "Vitrified")
		_set_alt_item(out_of_stock, alt_code)
		return out_of_stock

	@patch("dms_erp.sales.dealer_portal_api.total_stock_for_item")
	def test_the_alternative_staff_chose_comes_first_and_is_flagged(self, mock_stock):
		mock_stock.side_effect = lambda code: 10 if code == self.item else 0
		source = self._with_alternative(self.item)

		result = dealer_portal_api.suggest_alternatives(item=source)

		self.assertEqual(result[0]["id"], self.item)
		self.assertTrue(result[0]["isRecommended"])
		self.assertEqual([r["id"] for r in result].count(self.item), 1)  # never listed twice
		for other in result[1:]:
			self.assertFalse(other["isRecommended"])

	@patch("dms_erp.sales.dealer_portal_api.total_stock_for_item")
	def test_an_alternative_with_no_stock_is_not_recommended(self, mock_stock):
		mock_stock.return_value = 0
		source = self._with_alternative(self.item)

		result = dealer_portal_api.suggest_alternatives(item=source)

		self.assertFalse(any(r["isRecommended"] for r in result))

	@patch("dms_erp.sales.dealer_portal_api.total_stock_for_item")
	def test_an_alternative_outside_the_dealers_catalog_is_not_recommended(self, mock_stock):
		mock_stock.return_value = 10
		source = self._with_alternative(self.hidden_item)  # assigned to the other dealer only

		result = dealer_portal_api.suggest_alternatives(item=source)

		self.assertNotIn(self.hidden_item, [r["id"] for r in result])
		self.assertFalse(any(r["isRecommended"] for r in result))

	def test_a_staff_only_session_cannot_use_the_dealer_portal(self):
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.PermissionError):
			dealer_portal_api.get_catalog()


	def test_my_catalog_export_is_the_dealers_own_catalogue_without_prices(self):
		# BRD C.14.1 -- shareable catalogue in the dealer app; never priced for a dealer.
		html = dealer_portal_api.my_catalog_export()
		self.assertIn(self.item, html)
		self.assertNotIn(self.hidden_item, html)  # another dealer's item
		self.assertNotIn("₹", html)
		self.assertIn("price-exclusive format", html)

	def test_a_dealer_cannot_use_the_staff_catalog_export(self):
		# It takes any dealer plus a price toggle -- a dealer could otherwise pull another
		# dealer's catalogue with that dealer's prices.
		with self.assertRaises(frappe.PermissionError):
			dealer_catalog_api.dealer_catalog_export(self.other_dealer, include_price=True)


class TestUpdateMyEmail(FrappeTestCase):
	"""A dedicated dealer+user, separate from TestDealerPortalApi's shared fixtures
	above, since this mutates Customer.custom_email -- now a login-password lookup
	key (auth.dealer_api.login_with_password), so it shouldn't bleed into any of
	those other tests."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		cls.dealer = make_dealer("Update My Email Test Dealer")
		cls.dealer_user = _dealer_portal_user(cls.dealer)
		cls.other_dealer = make_dealer("Update My Email Other Test Dealer")
		frappe.db.set_value("Customer", cls.other_dealer, "custom_email", "taken@pacific.example")

	def setUp(self):
		frappe.set_user(self.dealer_user)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("Customer", self.dealer, "custom_email", None)

	def test_update_my_email_sets_it_and_returns_the_updated_profile(self):
		profile = dealer_portal_api.update_my_email(email="dealer@pacific.example")
		self.assertEqual(profile["email"], "dealer@pacific.example")
		self.assertEqual(dealer_portal_api.my_profile()["email"], "dealer@pacific.example")

	def test_update_my_email_rejects_an_email_already_used_by_another_dealer(self):
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.update_my_email(email="taken@pacific.example")

	def test_update_my_email_requires_a_value(self):
		with self.assertRaises(frappe.ValidationError):
			dealer_portal_api.update_my_email(email="")


class TestReorderNudgeCandidate(FrappeTestCase):
	"""comms' "purchase-history-aware reorder nudges" backlog item -- derived
	purely from a dealer's own real Sales Order history, never a fixed/assumed
	cadence."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		supplier = make_supplier("Reorder Nudge Test Supplier")
		cls.dealer = make_dealer("Reorder Nudge Test Dealer")
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)

		cls.item = make_item("REORDER-NUDGE-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(cls.dealer, cls.item, True)
		pricing_api.ensure_price_record(cls.item, supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=360, reason="Launch")

		cls.fast_item = make_item("REORDER-NUDGE-FAST-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(cls.dealer, cls.fast_item, True)
		pricing_api.ensure_price_record(cls.fast_item, supplier, 100, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.fast_item, final_price=120, reason="Launch")

	def _place_order(self, item, qty=10):
		order = order_api._create_order(
			dealer=self.dealer,
			lines=[{"item": item, "qty": qty}],
			expected_dispatch=add_days(today(), 7),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)
		return order["id"]

	def _backdate(self, order_name, days_ago):
		frappe.db.set_value("Sales Order", order_name, "transaction_date", add_days(today(), -days_ago))

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Sales Order", {"customer": self.dealer})

	def test_returns_none_with_no_order_history(self):
		self.assertIsNone(dealer_portal_api._reorder_nudge_candidate(self.dealer))

	def test_returns_none_with_only_a_single_past_order(self):
		# One order proves nothing about cadence -- never guessed from n=1.
		self._backdate(self._place_order(self.item), 60)
		self.assertIsNone(dealer_portal_api._reorder_nudge_candidate(self.dealer))

	def test_due_once_past_the_dealers_own_average_interval(self):
		self._backdate(self._place_order(self.item), 60)
		self._backdate(self._place_order(self.item), 30)  # 30-day gap -> last one 30 days ago is "due"

		candidate = dealer_portal_api._reorder_nudge_candidate(self.dealer)

		self.assertEqual(candidate["item"], self.item)
		self.assertEqual(candidate["avgIntervalDays"], 30)
		self.assertEqual(candidate["daysSinceLast"], 30)

	def test_not_yet_due_before_the_average_interval_has_passed(self):
		self._backdate(self._place_order(self.item), 40)
		self._backdate(self._place_order(self.item), 10)  # 30-day gap, only 10 days since -- not due yet

		self.assertIsNone(dealer_portal_api._reorder_nudge_candidate(self.dealer))

	def test_picks_the_most_overdue_by_ratio_not_by_raw_days(self):
		# Item A: ~180-day cadence, 200 days since last -> ratio ~1.11.
		self._backdate(self._place_order(self.item), 380)
		self._backdate(self._place_order(self.item), 200)
		# Item B: ~10-day cadence, 15 days since last -> ratio 1.5, smaller
		# absolute gap but a stronger signal relative to its OWN cadence.
		self._backdate(self._place_order(self.fast_item), 25)
		self._backdate(self._place_order(self.fast_item), 15)

		candidate = dealer_portal_api._reorder_nudge_candidate(self.dealer)

		self.assertEqual(candidate["item"], self.fast_item)
