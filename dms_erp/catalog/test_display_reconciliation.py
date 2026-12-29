from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog import display_monitoring, display_reconciliation, sample_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer, make_item

SERIES = "RECON-TEST-SERIES"


class TestDisplayReconciliationView(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		cls.dealer = make_dealer("Recon View Dealer")
		cls.other_dealer = make_dealer("Recon View Other Dealer")
		cls.shown = make_item("RECON-SHOWN", "Vitrified")  # the display that comes down
		cls.newer = make_item("RECON-NEWER", "Vitrified")
		cls.older = make_item("RECON-OLDER", "Vitrified")
		cls.elsewhere = make_item("RECON-ELSEWHERE", "Vitrified")  # another series
		for code in (cls.shown, cls.newer, cls.older):
			frappe.db.set_value("Item", code, "custom_series_ref", SERIES)
		frappe.db.set_value("Item", cls.elsewhere, "custom_series_ref", "RECON-OTHER-SERIES")
		frappe.db.set_value("Item", cls.older, "creation", add_days(today(), -400))
		frappe.db.set_value("Item", cls.shown, "creation", add_days(today(), -200))
		frappe.db.set_value("Item", cls.newer, "creation", add_days(today(), -10))
		# nothing else's displays may count in these tests
		frappe.db.set_value("Display Placement Slip", {"status": ["in", ["Active", "Removed", "Pulled Back"]]}, "status", "Pulled Back")
		frappe.db.set_value("Display Placement Slip", {"status": "Pulled Back"}, "modified", add_days(today(), -400), update_modified=False)

	def setUp(self):
		# Tests in a class share one transaction, so each starts from no displays for these two dealers.
		for dealer in (self.dealer, self.other_dealer):
			frappe.db.delete("Sample Display Reconciliation", {"dealer": dealer})
			frappe.db.delete("Display Placement Slip", {"dealer": dealer})
			frappe.db.delete("Sample Request", {"dealer": dealer})

	def tearDown(self):
		frappe.set_user("Administrator")

	def _slip(self, item=None, dealer=None, status="Active", placed=None):
		request = frappe.get_doc(
			{"doctype": "Sample Request", "item": item or self.shown, "dealer": dealer or self.dealer, "qty": 1,
			"requested_by": "Administrator", "request_date": today(), "approval_status": "Pending"}
		).insert(ignore_permissions=True)
		slip = frappe.get_doc(
			{"doctype": "Display Placement Slip", "sample_request": request.name, "item": item or self.shown, "dealer": dealer or self.dealer,
			"display_qty": 1, "placement_date": placed or add_days(today(), -120), "status": status}
		).insert(ignore_permissions=True)
		return slip.name

	def _answer(self, slip, response, via="WhatsApp", action=None):
		with patch("dms_erp.catalog.withdrawal_api._notify"):
			return sample_api._record_reconciliation(slip, response, responded_via=via, action=action)

	def _put_up(self, slip):
		return next((r for r in display_reconciliation.put_up_list() if r["placement"] == slip), None)

	# -- one dealer, all displays ----------------------------------------------------------------------

	def test_a_dealers_active_displays_are_listed_with_their_last_answer(self):
		answered = self._slip(self.shown)
		fresh = self._slip(self.newer)
		sample_api.pullback_display(self._slip(self.older), condition="Good", decision="Resell")
		self._slip(self.elsewhere, dealer=self.other_dealer)
		self._answer(answered, "Still Displayed", via="Staff")

		rows = {r["placement"]: r for r in sample_api.list_dealer_displays(self.dealer)}

		self.assertEqual(set(rows), {answered, fresh})
		self.assertEqual(rows[answered]["lastResponse"], "Still Displayed")
		self.assertIsNone(rows[fresh]["lastResponse"])
		self.assertEqual(rows[fresh]["item"], self.newer)

	def test_bulk_reconciliation_records_each_display_on_its_own_with_default_actions(self):
		keep, down, loose = self._slip(self.shown), self._slip(self.newer), self._slip(self.older)

		out = sample_api.record_reconciliations_bulk(
			self.dealer,
			[
				{"placementSlip": keep, "response": "Still Displayed"},
				{"placementSlip": down, "response": "Removed"},
				{"placementSlip": loose, "response": "Loose Not Shown", "action": "Put-up Replacement", "remarks": "Behind the counter"},
			],
		)

		self.assertEqual([r["action"] for r in out["items"]], ["Keep", "Pullback", "Put-up Replacement"])
		self.assertEqual(frappe.db.count("Sample Display Reconciliation", {"dealer": self.dealer}), 3)
		self.assertEqual(frappe.db.get_value("Display Placement Slip", keep, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Display Placement Slip", down, "status"), "Removed")
		self.assertEqual(frappe.db.get_value("Display Placement Slip", loose, "status"), "Active")
		self.assertEqual(frappe.db.get_value("Sample Display Reconciliation", {"placement_slip": loose}, "remarks"), "Behind the counter")

	def test_bulk_reconciliation_writes_nothing_when_one_row_is_wrong(self):
		mine = self._slip(self.shown)
		theirs = self._slip(self.newer, dealer=self.other_dealer)
		gone = self._slip(self.older)
		sample_api.pullback_display(gone, condition="Good", decision="Resell")

		for bad in (theirs, gone, "NO-SUCH-SLIP"):
			with self.assertRaises(frappe.ValidationError):
				sample_api.record_reconciliations_bulk(
					self.dealer,
					[{"placementSlip": mine, "response": "Removed"}, {"placementSlip": bad, "response": "Removed"}],
				)
		with self.assertRaises(frappe.ValidationError):
			sample_api.record_reconciliations_bulk(self.dealer, [{"placementSlip": mine, "response": "Maybe"}])
		with self.assertRaises(frappe.ValidationError):
			sample_api.record_reconciliations_bulk(self.dealer, [{"placementSlip": mine, "response": "Removed", "action": "Burn"}])
		with self.assertRaises(frappe.ValidationError):
			sample_api.record_reconciliations_bulk(
				self.dealer, [{"placementSlip": mine, "response": "Removed"}, {"placementSlip": mine, "response": "Removed"}]
			)
		with self.assertRaises(frappe.ValidationError):
			sample_api.record_reconciliations_bulk(self.dealer, [])

		self.assertEqual(frappe.db.count("Sample Display Reconciliation", {"dealer": self.dealer}), 0)
		self.assertEqual(frappe.db.get_value("Display Placement Slip", mine, "status"), "Active")

	def test_bulk_reconciliation_needs_a_display_role(self):
		slip = self._slip(self.shown)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			sample_api.record_reconciliations_bulk(self.dealer, [{"placementSlip": slip, "response": "Removed"}])
		with self.assertRaises(frappe.PermissionError):
			sample_api.list_dealer_displays(self.dealer)

	# -- the answers ---------------------------------------------------------------------------------

	def test_the_answers_are_listed_with_names_and_can_be_filtered(self):
		first = self._slip()
		second = self._slip(item=self.newer, dealer=self.other_dealer)
		self._answer(first, "Removed", via="Email")
		self._answer(second, "Still Displayed", via="WhatsApp")

		everything = display_reconciliation.list_reconciliations(placement_slip=first)
		self.assertEqual(everything["total"], 1)
		row = everything["items"][0]
		self.assertEqual((row["dealerName"], row["response"], row["respondedVia"], row["action"]), ("Recon View Dealer", "Removed", "Email", "Pullback"))
		self.assertEqual(row["itemName"], frappe.db.get_value("Item", self.shown, "item_name"))

		self.assertEqual(display_reconciliation.list_reconciliations(dealer=self.other_dealer, response="Still Displayed")["total"], 1)
		self.assertEqual(display_reconciliation.list_reconciliations(dealer=self.other_dealer, response="Removed")["total"], 0)
		self.assertEqual(display_reconciliation.list_reconciliations(dealer=self.dealer, responded_via="Email")["total"], 1)

	# -- who has not answered --------------------------------------------------------------------------

	def test_a_reminded_display_waits_on_the_list_until_it_is_answered(self):
		slip = self._slip()
		never_reminded = self._slip(item=self.newer)
		frappe.db.set_value("Display Placement Slip", slip, {"last_reminder_sent": add_days(today(), -6), "last_reminder_interval_months": 3})

		waiting = {r["placement"]: r for r in display_reconciliation.awaiting_answers()}
		self.assertIn(slip, waiting)
		self.assertNotIn(never_reminded, waiting)
		self.assertEqual(waiting[slip]["daysWaiting"], 6)
		self.assertEqual(waiting[slip]["reminderMonths"], 3)

		self._answer(slip, "Still Displayed")
		self.assertNotIn(slip, {r["placement"] for r in display_reconciliation.awaiting_answers()})

	# -- the put-up list -----------------------------------------------------------------------------------

	def test_a_display_that_came_down_is_listed_with_newer_designs_of_its_series(self):
		slip = self._slip()
		self._answer(slip, "Removed")
		row = self._put_up(slip)
		self.assertEqual(row["reason"], "Dealer says it was removed")
		suggested = [s["item"] for s in row["suggestions"]]
		self.assertEqual(suggested[:2], [self.newer, self.older])  # newer first
		self.assertTrue(row["suggestions"][0]["newer"])
		self.assertFalse(row["suggestions"][1]["newer"])
		self.assertNotIn(self.shown, suggested)  # not the one that came down
		self.assertNotIn(self.elsewhere, suggested)  # not another series

	def test_a_design_the_dealer_already_shows_is_not_suggested(self):
		slip = self._slip()
		self._slip(item=self.newer)  # the dealer already shows the newer one
		self._answer(slip, "Loose Not Shown")
		row = self._put_up(slip)
		self.assertEqual(row["reason"], "Dealer says it is loose / not shown")
		self.assertNotIn(self.newer, [s["item"] for s in row["suggestions"]])

	def test_a_replacement_put_up_afterwards_takes_the_display_off_the_list(self):
		slip = self._slip()
		self._answer(slip, "Removed")
		self.assertIsNotNone(self._put_up(slip))
		self._slip(item=self.newer, placed=today())  # put up after it came down
		self.assertIsNone(self._put_up(slip))

	def test_a_display_marked_for_replacement_is_listed_while_still_up(self):
		slip = self._slip()
		self._answer(slip, "Still Displayed", action="Put-up Replacement")
		self.assertEqual(frappe.db.get_value("Display Placement Slip", slip, "status"), "Active")
		self.assertEqual(self._put_up(slip)["reason"], "Marked for replacement")

		kept = self._slip(item=self.older, dealer=self.other_dealer)
		self._answer(kept, "Still Displayed")  # Keep
		self.assertIsNone(self._put_up(kept))

	def test_a_pulled_back_display_is_listed(self):
		slip = self._slip()
		sample_api.pullback_display(slip, condition="Good", decision="Resell")
		self.assertEqual(self._put_up(slip)["reason"], "Pulled back to the warehouse")

	def test_an_item_with_no_series_is_listed_with_no_suggestions_and_no_error(self):
		loose = make_item("RECON-NO-SERIES", "Vitrified")
		slip = self._slip(item=loose)
		self._answer(slip, "Removed")
		self.assertEqual(self._put_up(slip)["suggestions"], [])

	# -- telling staff --------------------------------------------------------------------------------------

	def test_a_dealers_answer_that_needs_work_is_announced_to_staff(self):
		slip = self._slip()
		with patch("dms_erp.catalog.withdrawal_api._notify") as notify:
			sample_api._record_reconciliation(slip, "Removed", responded_via="Email")
		notify.assert_called_once()
		self.assertIn("Recon View Dealer", notify.call_args.args[1])
		self.assertIn("Removed", notify.call_args.args[1])

	def test_answers_that_need_nothing_are_not_announced(self):
		for response, via in (("Still Displayed", "WhatsApp"), ("Removed", "Staff")):
			slip = self._slip()
			with patch("dms_erp.catalog.withdrawal_api._notify") as notify:
				sample_api._record_reconciliation(slip, response, responded_via=via)
			notify.assert_not_called()

	# -- who may look -------------------------------------------------------------------------------------------

	def test_only_the_display_roles_may_read_these(self):
		email = "recon.outsider@pacific.test"
		if frappe.db.exists("User", email):
			frappe.delete_doc("User", email, force=True, ignore_permissions=True)
		frappe.get_doc({"doctype": "User", "email": email, "first_name": "Outsider", "send_welcome_email": 0, "roles": [{"role": "DMS Purchase"}]}).insert(ignore_permissions=True)
		frappe.set_user(email)
		for call in (display_reconciliation.list_reconciliations, display_reconciliation.awaiting_answers, display_reconciliation.put_up_list):
			with self.assertRaises(frappe.PermissionError):
				call()

	def test_an_answer_by_email_still_reaches_the_reconciliation_view(self):
		slip = self._slip()
		frappe.db.set_value("Display Placement Slip", slip, {"last_reminder_sent": today(), "last_reminder_interval_months": 3})
		frappe.set_user("Guest")
		with patch("dms_erp.catalog.withdrawal_api._notify"):
			display_monitoring.submit_display_status(slip, 3, display_monitoring._sign(slip, 3), "loose")
		frappe.set_user("Administrator")
		row = display_reconciliation.list_reconciliations(placement_slip=slip)["items"][0]
		self.assertEqual((row["response"], row["respondedVia"]), ("Loose Not Shown", "Email"))
