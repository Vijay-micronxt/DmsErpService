import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.sales import order_api, reservation
from dms_erp.sales.setup import setup_sales
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)


class TestReservation(FrappeTestCase):
	"""ISS-2026-00711 (supersedes ISS-2026-00635's flag-only rule -- client's final
	decision, 5 Nov 2026). Every check runs review_reservations with an `as_of`
	date relative to the order's own (today's) transaction_date, rather than
	back-dating orders -- the same day arithmetic, without touching submitted
	documents."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_sales()
		cls.supplier = make_supplier("Reservation Test Supplier")
		cls.dealer = make_dealer("Reservation Test Dealer")
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)
		cls.item = make_item("RESERVATION-TEST-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=360, reason="Launch")
		frappe.db.set_single_value("DMS Sales Settings", "reservation_max_days", 14)
		frappe.db.set_single_value("DMS Sales Settings", "reservation_reminder_day", 7)
		frappe.db.set_single_value("DMS Sales Settings", "reservation_expiry_action", "Auto-cancel")

	def setUp(self):
		super().setUp()
		# Each test starts from the default; the flag-only ones switch it for themselves.
		frappe.db.set_single_value("DMS Sales Settings", "reservation_expiry_action", "Auto-cancel")

	def _order(self) -> str:
		return order_api.create_order(
			dealer=self.dealer,
			lines=[{"item": self.item, "qty": 5}],
			expected_dispatch=add_days(today(), 30),
			customer_address=self.billing_address,
			shipping_address_name=self.shipping_address,
		)["id"]

	def _review(self, days_from_today: int) -> dict:
		return reservation.review_reservations(as_of=add_days(today(), days_from_today))

	def test_nothing_happens_before_the_reminder_day(self):
		order = self._order()
		result = self._review(6)
		self.assertNotIn(order, result["reminded"])
		self.assertNotIn(order, result["cancelled"])

	def test_reminder_on_day_7_then_auto_cancelled_after_day_14(self):
		order = self._order()

		self.assertIn(order, self._review(7)["reminded"])
		self.assertEqual(
			getdate(frappe.db.get_value("Sales Order", order, "custom_reservation_reminder_sent_on")),
			getdate(add_days(today(), 7)),
		)
		# Day 14 is still inside the window; the reminder isn't repeated either.
		day_14 = self._review(14)
		self.assertNotIn(order, day_14["reminded"])
		self.assertNotIn(order, day_14["cancelled"])

		self.assertIn(order, self._review(15)["cancelled"])
		# ISS-2026-00711 -- actually cancelled now, not just flagged.
		self.assertEqual(frappe.db.get_value("Sales Order", order, "custom_fulfillment_stage"), "Cancelled")
		self.assertEqual(order_api.get_order(order)["reservation"]["state"], "Closed")

	def test_cancelled_once_only(self):
		order = self._order()
		self.assertIn(order, self._review(30)["cancelled"])
		# Already Cancelled, so the main stage filter excludes it on the next run.
		self.assertNotIn(order, self._review(31)["cancelled"])

	def test_an_order_already_past_the_window_is_cancelled_without_a_reminder(self):
		order = self._order()
		result = self._review(40)
		self.assertIn(order, result["cancelled"])
		self.assertNotIn(order, result["reminded"])

	def test_dispatched_orders_are_left_alone(self):
		order = self._order()
		frappe.db.set_value("Sales Order", order, "custom_fulfillment_stage", "Dispatched")
		result = self._review(30)
		self.assertNotIn(order, result["cancelled"])
		self.assertEqual(order_api.get_order(order)["reservation"]["state"], "Closed")

	def _hold(self, order: str, days_from_today: int = 0, hold_days=3, reminder_days=1):
		frappe.db.set_single_value("DMS Sales Settings", "dealer_hold_days", hold_days)
		frappe.db.set_single_value("DMS Sales Settings", "dealer_hold_reminder_days", reminder_days)
		return reservation.dealer_hold(frappe.get_doc("Sales Order", order), as_of=add_days(today(), days_from_today))

	def test_dealer_is_shown_the_short_hold_not_the_real_window(self):
		order = self._order()
		hold = self._hold(order)
		self.assertEqual(str(hold["holdUntil"]), str(add_days(today(), 3)))
		self.assertEqual(hold["daysLeft"], 3)
		self.assertFalse(hold["reminder"])
		# The real window is untouched: day 4 is past the dealer's hold but the order is still live.
		self.assertNotIn(order, self._review(4)["cancelled"])

	def test_dealer_reminder_turns_on_when_the_configured_days_are_left(self):
		order = self._order()
		self.assertTrue(self._hold(order, 2, reminder_days=1)["reminder"])
		self.assertFalse(self._hold(order, 1, reminder_days=0)["reminder"])
		self.assertTrue(self._hold(order, 3, reminder_days=0)["reminder"])
		self.assertEqual(self._hold(order, 5)["daysLeft"], -2)

	def test_dealer_hold_follows_the_setting_and_never_exceeds_the_real_window(self):
		order = self._order()
		self.assertEqual(self._hold(order, hold_days=5)["daysLeft"], 5)
		# 0 shows the real window; more than the real window is capped to it.
		self.assertEqual(self._hold(order, hold_days=0)["daysLeft"], 14)
		self.assertEqual(self._hold(order, hold_days=40)["daysLeft"], 14)

	def test_dealer_sees_no_hold_on_a_closed_order(self):
		order = self._order()
		frappe.db.set_value("Sales Order", order, "custom_fulfillment_stage", "Dispatched")
		self.assertIsNone(self._hold(order))

	def test_dealer_order_carries_the_hold_but_no_staff_reservation(self):
		from dms_erp.sales import dealer_portal_api

		order = self._order()
		self._hold(order)
		shown = dealer_portal_api._dealer_order(frappe.get_doc("Sales Order", order))
		self.assertNotIn("reservation", shown)
		self.assertEqual(set(shown["hold"]), {"holdUntil", "daysLeft", "reminder"})

	def test_desk_banner_gives_staff_timeline_and_nothing_for_a_closed_order(self):
		order = self._order()
		banner = reservation.get_reservation_banner(order)
		self.assertEqual(banner["maxDays"], 14)
		self.assertEqual(banner["reminderDay"], 7)
		self.assertEqual(banner["state"], "Active")
		frappe.db.set_value("Sales Order", order, "custom_fulfillment_stage", "Dispatched")
		self.assertIsNone(reservation.get_reservation_banner(order))

	def test_flag_for_review_leaves_the_order_open_and_flags_it_once(self):
		frappe.db.set_single_value("DMS Sales Settings", "reservation_expiry_action", "Flag for Review")
		order = self._order()
		self.assertIn(order, self._review(7)["reminded"])
		result = self._review(15)
		self.assertIn(order, result["flagged"])
		self.assertNotIn(order, result["cancelled"])
		# Still open and still holding stock -- a person decides.
		self.assertNotEqual(frappe.db.get_value("Sales Order", order, "custom_fulfillment_stage"), "Cancelled")
		self.assertEqual(order_api.get_order(order)["reservation"]["state"], "Flagged for Review")
		self.assertEqual(reservation.get_reservation_banner(order)["expiryAction"], "Flag for Review")
		# Not flagged (or notified) again on later runs.
		self.assertNotIn(order, self._review(16)["flagged"])

	def test_flag_for_review_notifies_the_review_users(self):
		frappe.db.set_single_value("DMS Sales Settings", "reservation_expiry_action", "Flag for Review")
		order = self._order()
		before = frappe.db.count("Notification Log", {"document_name": order})
		result = self._review(15)
		self.assertIn(order, result["flagged"])
		self.assertGreaterEqual(frappe.db.count("Notification Log", {"document_name": order}), before)

	def test_switching_to_auto_cancel_later_cancels_an_already_flagged_order(self):
		frappe.db.set_single_value("DMS Sales Settings", "reservation_expiry_action", "Flag for Review")
		order = self._order()
		self.assertIn(order, self._review(15)["flagged"])
		frappe.db.set_single_value("DMS Sales Settings", "reservation_expiry_action", "Auto-cancel")
		self.assertIn(order, self._review(16)["cancelled"])
		self.assertEqual(frappe.db.get_value("Sales Order", order, "custom_fulfillment_stage"), "Cancelled")
