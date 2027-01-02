from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from dms_erp.catalog.setup import setup_catalog
from dms_erp.comms import api as comms_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.sales import inquiry_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer, make_item

TEST_WEBHOOK_SECRET = "unit-test-webhook-secret"


class TestCommsApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Test Dealer")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_send_message_creates_outbound_sent(self):
		message = comms_api.send_message(dealer=self.dealer, text="Checking stock, will confirm shortly.")
		self.assertEqual(message["direction"], "Outbound")
		self.assertEqual(message["status"], "Sent")
		self.assertEqual(message["sentBy"], "Administrator")

	def test_send_message_requires_sales_or_management_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			comms_api.send_message(dealer=self.dealer, text="hi")

	def test_list_messages_returns_ascending_by_sent_at(self):
		comms_api.send_message(dealer=self.dealer, text="first")
		comms_api.send_message(dealer=self.dealer, text="second")

		thread = comms_api.list_messages(self.dealer)["items"]
		self.assertEqual([m["text"] for m in thread[-2:]], ["first", "second"])
		self.assertEqual(comms_api.last_message(self.dealer)["text"], "second")

	def test_list_messages_is_paginated(self):
		dealer = make_dealer("Comms Pagination Dealer")
		for text in ("one", "two", "three"):
			comms_api.send_message(dealer=dealer, text=text)

		page = comms_api.list_messages(dealer, limit=2, offset=0)
		self.assertEqual(page["total"], 3)
		self.assertEqual(len(page["items"]), 2)
		self.assertEqual(page["limit"], 2)
		self.assertEqual(page["offset"], 0)
		self.assertEqual([m["text"] for m in page["items"]], ["one", "two"])

		next_page = comms_api.list_messages(dealer, limit=2, offset=2)
		self.assertEqual(len(next_page["items"]), 1)
		self.assertEqual(next_page["items"][0]["text"], "three")

	def test_webhook_inbound_message_rejects_wrong_secret(self):
		with self.assertRaises(frappe.PermissionError):
			comms_api.webhook_inbound_message(secret="wrong", dealer=self.dealer, text="hi")

	def test_webhook_inbound_message_creates_delivered_inbound(self):
		message = comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="Need 320 boxes urgently.")
		self.assertEqual(message["direction"], "Inbound")
		self.assertEqual(message["status"], "Delivered")
		self.assertIsNone(message["sentBy"])

	def test_webhook_inbound_message_accepts_an_iso_8601_sent_at(self):
		# whats91 (and WhatsApp Business API generally) sends timestamps like this --
		# MariaDB's Datetime column rejects the literal string outright (a real bug
		# found via a live end-to-end test, not a hypothetical), so this is a
		# regression test for _parse_sent_at doing the conversion first.
		message = comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="Hi", sent_at="2026-09-26T09:00:00.000Z"
		)
		self.assertEqual(message["direction"], "Inbound")

	def test_webhook_inbound_message_falls_back_to_now_for_an_unparseable_sent_at(self):
		message = comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="hi", sent_at="not a real timestamp"
		)
		self.assertEqual(message["direction"], "Inbound")

	def test_webhook_inbound_message_resolves_dealer_from_phone(self):
		dealer = make_dealer("Comms Phone Dealer")
		frappe.db.set_value("Customer", dealer, "custom_phone", "9620204657")

		# Differently formatted from how it's stored -- same normalization OTP login uses.
		message = comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, phone="+91 96202 04657", text="Stock hai kya")
		self.assertEqual(message["dealerId"], dealer)
		self.assertEqual(message["direction"], "Inbound")

	def test_webhook_inbound_message_silently_ignores_an_unresolvable_phone(self):
		# Not a caller error -- this webhook's WhatsApp number isn't exclusive to
		# dms_erp (a shared test number has carried another project's traffic too),
		# so a phone that isn't any known dealer is routine, not exceptional.
		before = frappe.db.count("WhatsApp Message")
		result = comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, phone="9999999999", text="hi")
		self.assertIsNone(result)
		self.assertEqual(frappe.db.count("WhatsApp Message"), before)

	def test_webhook_inbound_message_requires_dealer_or_phone(self):
		with self.assertRaises(frappe.ValidationError):
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, text="hi")

	def test_mark_read_transitions_inbound_message(self):
		message = comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="Any update?")
		updated = comms_api.mark_read(message["id"])
		self.assertEqual(updated["status"], "Read")

	def test_webhook_status_update_progresses_outbound_message(self):
		message = comms_api.send_message(dealer=self.dealer, text="Your order is confirmed.")
		updated = comms_api.webhook_status_update(secret=TEST_WEBHOOK_SECRET, message=message["id"], status="Delivered")
		self.assertEqual(updated["status"], "Delivered")
		updated = comms_api.webhook_status_update(secret=TEST_WEBHOOK_SECRET, message=message["id"], status="Read")
		self.assertEqual(updated["status"], "Read")

	def test_webhook_status_update_rejects_inbound_message(self):
		message = comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="hi")
		with self.assertRaises(frappe.ValidationError):
			comms_api.webhook_status_update(secret=TEST_WEBHOOK_SECRET, message=message["id"], status="Read")

	def test_unreplied_inbound_count(self):
		dealer = make_dealer("Comms Test Dealer 2")
		self.assertEqual(comms_api.unreplied_inbound_count(dealer), 0)

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=dealer, text="Need stock update")
		self.assertEqual(comms_api.unreplied_inbound_count(dealer), 1)

		comms_api.send_message(dealer=dealer, text="Checking now")
		self.assertEqual(comms_api.unreplied_inbound_count(dealer), 0)

	def test_list_templates_returns_seeded_templates(self):
		templates = comms_api.list_templates()
		self.assertTrue(any(t["label"] == "Item available" for t in templates))


class TestCommsAutoReply(FrappeTestCase):
	"""_maybe_auto_reply's own dependencies (item-mention resolution, the LLM
	classification call itself, catalog visibility/sellability gating) each have
	their own tests elsewhere (catalog.test_products, comms.test_intent,
	sales.test_inquiry_api) -- these only verify this module's orchestration: given
	those pieces behave a certain way, does the webhook correctly resolve, gate, and
	reply (or correctly do nothing)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Auto-Reply Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011123")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def setUp(self):
		# The same reply text is sent by several tests here; the repeat limit counts what this dealer was already sent.
		for name in frappe.get_all("WhatsApp Message", filters={"dealer": self.dealer}, pluck="name"):
			frappe.delete_doc("WhatsApp Message", name, force=True)

	def tearDown(self):
		frappe.set_user("Administrator")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_replies_and_logs_an_inquiry_when_in_stock(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")

		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=1, source="WhatsApp")
		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["direction"], "Outbound")
		self.assertIn("Nordic Oak", reply["text"])
		# Availability only, never the stock count (as in the dealer portal).
		self.assertIn("is available", reply["text"])
		self.assertIn("How many boxes do you need?", reply["text"])
		self.assertNotIn("40", reply["text"])
		# BRD-unrelated, this session's own real finding: _send_message alone never
		# transmitted anything -- _maybe_auto_reply is the one caller that also
		# attempts a real send, and logs "Sent" only once that send actually succeeded.
		mock_send_text.assert_called_once_with("9900011123", reply["text"])
		self.assertEqual(reply["status"], "Sent")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_replies_out_of_stock_when_on_hand_is_zero(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")

		reply = comms_api.last_message(self.dealer)
		self.assertIn("out of stock", reply["text"])
		# No altItemId on the resolved item (not set above) -- nothing to invite
		# a "check alternatives" question about, so it shouldn't ask one.
		self.assertNotIn("check alternatives", reply["text"])
		# Regression lock: the outbound reply must be linked to the real Inquiry
		# it's about (comms.api._maybe_follow_up_reply depends on this to resolve
		# "which item was this out-of-stock offer about" for a later yes/no reply).
		self.assertEqual(reply["relatedRef"], "INQ-TEST")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_out_of_stock_invites_checking_alternatives_only_when_one_is_mapped(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak", "altItemId": "GVT-6020"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")

		reply = comms_api.last_message(self.dealer)
		self.assertIn("out of stock", reply["text"])
		self.assertIn("check alternatives", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_out_of_stock_shows_lead_time_when_known(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		# Parity with flow_api.get_item_info's own out-of-stock reply, which has
		# always shown this -- no toggle needed, pure data surfacing.
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak", "leadTimeDays": 14}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")

		reply = comms_api.last_message(self.dealer)
		self.assertIn("Expected lead time: 14 days", reply["text"])
		# Toggle is off by default -- still just the invite, not a named alternative.
		self.assertNotIn("in stock now", reply["text"])

	@patch("dms_erp.comms.flow_api._alt_item_suggestion")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_lead_time_routing_names_the_alternative_immediately_when_enabled(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_alt_suggestion
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak", "leadTimeDays": 14, "altItemId": "GVT-6020"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True
		mock_alt_suggestion.return_value = "Nordic Ash (GVT-6020)"
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertIn("Expected lead time: 14 days", reply["text"])
		self.assertIn("Nordic Ash (GVT-6020)", reply["text"])
		self.assertIn("in stock now", reply["text"])
		self.assertNotIn("check alternatives", reply["text"])  # named directly, never just invited

	@patch("dms_erp.comms.flow_api._alt_item_suggestion")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_lead_time_routing_falls_back_to_plain_reply_when_no_alternative_exists(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_alt_suggestion
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak", "leadTimeDays": 14}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True
		mock_alt_suggestion.return_value = None
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertIn("Expected lead time: 14 days", reply["text"])
		self.assertNotIn("check alternatives", reply["text"])
		self.assertNotIn("in stock now", reply["text"])

	@patch("dms_erp.catalog.api._suggest_similar_items")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_out_of_stock_invites_checking_alternatives_via_smart_suggestion_when_enabled(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_similar
	):
		# No altItemId at all -- the staff-curated link case above never applies
		# here. Once WhatsApp Settings' smart-alternatives toggle is on and a
		# real catalog match exists, the question is still worth inviting.
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True
		mock_similar.return_value = [{"id": "GVT-6099", "name": "Nordic Ash"}]
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertIn("out of stock", reply["text"])
		self.assertIn("check alternatives", reply["text"])

	@patch("dms_erp.catalog.api._suggest_similar_items")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_out_of_stock_does_not_invite_when_smart_suggestion_finds_nothing(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_similar
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True
		mock_similar.return_value = []
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 available?")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertIn("out of stock", reply["text"])
		self.assertNotIn("check alternatives", reply["text"])

	@patch("dms_erp.sales.dealer_portal_api._reorder_nudge_candidate")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_no_reorder_nudge_when_the_setting_is_off(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_candidate
	):
		# Off is the default -- a real candidate exists but is never even asked for.
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True
		mock_candidate.return_value = {"item": "REORDER-ITEM", "avgIntervalDays": 30, "daysSinceLast": 35}

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")

		mock_candidate.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertNotIn(comms_api._REORDER_NUDGE_MARKER, reply["text"])

	@patch("dms_erp.sales.dealer_portal_api._reorder_nudge_candidate")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_reorder_nudge_rides_along_with_a_normal_reply_when_enabled(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_candidate
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True
		mock_candidate.return_value = {"item": "REORDER-ITEM", "avgIntervalDays": 30, "daysSinceLast": 35}
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertIn("Nordic Oak", reply["text"])  # the normal reply is still there
		self.assertIn(comms_api._REORDER_NUDGE_MARKER, reply["text"])
		self.assertIn("35 days", reply["text"])
		self.assertIn("30 days", reply["text"])

	@patch("dms_erp.sales.dealer_portal_api._reorder_nudge_candidate")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_no_reorder_nudge_within_the_cooldown_window(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_candidate
	):
		# A nudge already went out earlier today -- too soon for another one,
		# regardless of which item it was about.
		comms_api._send_message(self.dealer, comms_api._REORDER_NUDGE_MARKER + " already sent once", related_type="General")
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True
		mock_candidate.return_value = {"item": "REORDER-ITEM", "avgIntervalDays": 30, "daysSinceLast": 35}
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 0)

		mock_candidate.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertNotIn("35 days", reply["text"])

	@patch("dms_erp.sales.dealer_portal_api._reorder_nudge_candidate")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_reorder_nudge_fires_again_once_the_cooldown_has_passed(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_candidate
	):
		old_message = comms_api._send_message(
			self.dealer, comms_api._REORDER_NUDGE_MARKER + " already sent once", related_type="General"
		)
		frappe.db.set_value(
			"WhatsApp Message", old_message["id"], "sent_at", frappe.utils.add_days(frappe.utils.now_datetime(), -30)
		)
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True
		mock_candidate.return_value = {"item": "REORDER-ITEM", "avgIntervalDays": 30, "daysSinceLast": 35}
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertIn("35 days", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_logs_the_reply_as_failed_when_the_real_send_fails(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = False  # whats91 outage, bad number, etc.

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")

		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["status"], "Failed")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_not_attempt_a_real_send_when_the_dealer_has_no_phone_on_file(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		no_phone_dealer = make_dealer("Comms Auto-Reply Dealer No Phone")
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=no_phone_dealer, text="GVT 6013 stock hai kya")

		mock_send_text.assert_not_called()
		reply = comms_api.last_message(no_phone_dealer)
		self.assertEqual(reply["status"], "Failed")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_not_attempt_a_real_send_when_the_site_setting_is_off(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled", 0)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled", 1)

		mock_send_text.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["status"], "Failed")

	def test_setting_defaults_to_enabled_when_never_saved_on_this_site(self):
		# frappe.db.get_single_value returns None, not the field's own schema default,
		# for a Single field no one has ever saved -- this is the exact trap already
		# hit by Tally Sync's switches (warehouse.tally_settings.DIRECTION_SWITCHES);
		# an unset value here must still read as "on".
		frappe.db.sql(
			"delete from `tabSingles` where doctype = 'WhatsApp Settings' and field = %s",
			("whatsapp_auto_reply_send_enabled",),
		)
		self.assertIsNone(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled"))
		self.assertTrue(comms_api._whatsapp_auto_reply_send_enabled())
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled", 1)

	def test_smart_alt_min_matches_defaults_to_two_when_never_saved_on_this_site(self):
		# Same unset-vs-off trap as the Check fields above, but for an Int field:
		# a never-saved value reads back as None, which must fall back to the
		# documented default (2), not cint(None) == 0 (which would mean "any
		# single shared attribute is confident enough," far looser than intended).
		frappe.db.sql(
			"delete from `tabSingles` where doctype = 'WhatsApp Settings' and field = %s",
			("whatsapp_smart_alt_min_matches",),
		)
		self.assertIsNone(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_smart_alt_min_matches"))
		self.assertEqual(comms_api._smart_alt_min_matches(), 2)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alt_min_matches", 2)

	@patch("dms_erp.pricing.api.get_price_for_dealer")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_price_check_includes_a_real_price_when_the_setting_is_on(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_price
	):
		mock_classify.return_value = {"intent": "price_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True
		mock_price.return_value = 360.0
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 price kya hai")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 0)

		mock_price.assert_called_once_with("GVT-6013", self.dealer)
		reply = comms_api.last_message(self.dealer)
		self.assertIn("₹360", reply["text"])

	@patch("dms_erp.pricing.api.get_price_for_dealer")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_price_check_has_no_price_when_the_setting_is_off(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_price
	):
		# Off is the default -- matches flow_api.get_item_info's own "never show
		# price over WhatsApp" policy until a site explicitly opts in.
		mock_classify.return_value = {"intent": "price_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 price kya hai")

		mock_price.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertNotIn("₹", reply["text"])
		self.assertIn("quotation", reply["text"])

	@patch("dms_erp.pricing.api.get_price_for_dealer")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_price_check_falls_back_to_no_price_when_none_is_published(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_price
	):
		mock_classify.return_value = {"intent": "price_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True
		mock_price.return_value = None
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 price kya hai")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 0)

		reply = comms_api.last_message(self.dealer)
		self.assertNotIn("₹", reply["text"])
		self.assertIn("quotation", reply["text"])

	@patch("dms_erp.pricing.api.get_price_for_dealer")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_price_check_out_of_stock_matches_availability_wording(
		self, mock_classify, mock_resolve, mock_create_inquiry, mock_stock, mock_send_text, mock_price
	):
		# No price to quote on an item that isn't available either way -- out of
		# stock looks identical whether the question was about price or stock.
		mock_classify.return_value = {"intent": "price_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 0.0
		mock_send_text.return_value = True
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 1)
		try:
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 price kya hai")
		finally:
			frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 0)

		mock_price.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertIn("out of stock", reply["text"])
		self.assertNotIn("₹", reply["text"])

	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_nothing_when_llm_is_not_configured(self, mock_classify, mock_create_inquiry):
		mock_classify.return_value = None

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="bhai rate bhejo")

		mock_create_inquiry.assert_not_called()
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), 1)

	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_nothing_for_a_non_availability_intent(self, mock_classify, mock_create_inquiry):
		mock_classify.return_value = {"intent": "other", "item_mention": None}

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="thanks bhai")

		mock_create_inquiry.assert_not_called()

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.catalog.api.resolve_item_by_name")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api.classify_message")
	def test_asks_a_clarifying_question_when_neither_code_nor_name_resolves(
		self, mock_classify, mock_create_inquiry, mock_resolve, mock_resolve_by_name, mock_send_text
	):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "NO-SUCH-CODE"}
		mock_resolve.return_value = None
		mock_resolve_by_name.return_value = {"status": "none"}
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="NO-SUCH-CODE available?")

		# No item was confidently identified, so no Inquiry is created -- but
		# going completely silent here was the actual client complaint this
		# fallback fixes, so a clarifying reply goes out instead.
		mock_create_inquiry.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["direction"], "Outbound")
		self.assertIn("NO-SUCH-CODE", reply["text"])
		self.assertIn("item code", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.catalog.api.resolve_item_by_name")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api.classify_message")
	def test_asks_a_clarifying_question_when_the_name_match_is_ambiguous(
		self, mock_classify, mock_create_inquiry, mock_resolve, mock_resolve_by_name, mock_send_text
	):
		# BRD C.2.1 -- a mismatch or multiple candidates means "ask the dealer to
		# confirm", never "guess the first one". There's no dealer turn here to
		# offer the candidates for a choice, so it falls to the same generic
		# clarifying reply as "no match at all", rather than silence.
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "Royal"}
		mock_resolve.return_value = None
		mock_resolve_by_name.return_value = {
			"status": "ambiguous",
			"candidates": [{"id": "ROYAL-GLOSSY", "name": "Royal Glossy"}, {"id": "ROYAL-MATT", "name": "Royal Matt"}],
			"total": 2,
		}
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="Royal available?")

		mock_create_inquiry.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["direction"], "Outbound")
		self.assertIn("Royal", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.catalog.api.resolve_item_by_name")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api.classify_message")
	def test_falls_back_to_a_confident_name_match_when_no_dealer_code_matches(
		self, mock_classify, mock_create_inquiry, mock_resolve, mock_resolve_by_name, mock_stock, mock_send_text
	):
		# "do you have <full item name>?" -- a dealer asking by name, not by
		# their own private code, is at least as common in practice.
		mock_classify.return_value = {
			"intent": "availability_check",
			"item_mention": "SVV Matt Lux Diamond Sky 600x1200 GVT",
		}
		mock_resolve.return_value = None
		mock_resolve_by_name.return_value = {
			"status": "matched",
			"item": {"id": "GVT-6013", "name": "SVV Matt Lux Diamond Sky 600x1200 GVT 03 Pcs"},
		}
		mock_create_inquiry.return_value = {"id": "INQ-TEST"}
		mock_stock.return_value = 40.0
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="do you have SVV Matt Lux Diamond Sky 600x1200 GVT ?"
		)

		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=1, source="WhatsApp")
		reply = comms_api.last_message(self.dealer)
		self.assertIn("SVV Matt Lux Diamond Sky 600x1200 GVT 03 Pcs", reply["text"])

	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_nothing_when_the_item_is_not_sellable_for_this_dealer(self, mock_classify, mock_resolve, mock_create_inquiry):
		mock_classify.return_value = {"intent": "availability_check", "item_mention": "GVT 6013"}
		mock_resolve.return_value = {"id": "GVT-6013", "name": "Nordic Oak"}
		mock_create_inquiry.side_effect = frappe.ValidationError("not sellable")

		# Must not raise, and must not send a reply, even though _create_inquiry rejected it.
		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), 1)

	@patch("dms_erp.comms.api.classify_message")
	def test_webhook_still_logs_the_inbound_message_even_if_auto_reply_blows_up(self, mock_classify):
		mock_classify.side_effect = RuntimeError("boom")

		message = comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya")
		self.assertEqual(message["direction"], "Inbound")
		self.assertEqual(message["status"], "Delivered")


class TestCommsFollowUpReply(FrappeTestCase):
	"""_maybe_follow_up_reply's own dependencies (classify_affirmation, the
	alt-item lookup) have their own tests elsewhere (comms.test_intent,
	comms.test_flow_api) -- these verify this module's own orchestration: does
	a reply to our last out-of-stock offer get recognized and answered
	correctly, and does it correctly leave everything else alone."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Follow-Up Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011125")
		cls.item_code = make_item("COMMS-FOLLOWUP-ITEM", "Vitrified")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")

	def _give_an_out_of_stock_offer(self):
		"""Creates a real Inquiry + Inquiry Item row and logs the exact out-of-stock
		offer _maybe_auto_reply itself would have sent, without going through the
		full webhook/classify/resolve pipeline a second time -- that pipeline
		already has its own tests in TestCommsAutoReply."""
		from dms_erp.sales.inquiry_api import _create_inquiry

		inquiry = _create_inquiry(dealer=self.dealer, item=self.item_code, qty=1, source="WhatsApp")
		comms_api._send_message(
			self.dealer,
			"Nordic Oak is currently out of stock. We'll notify you as soon as it's back — let us know if you'd like us to check alternatives.",
			related_type="Inquiry",
			related_reference=inquiry["id"],
		)
		return inquiry

	def _give_an_out_of_stock_offer_without_invitation(self):
		"""Same as above, but the shorter reply _maybe_auto_reply sends when no
		alternative is mapped at all -- a dealer can still ask for one
		unprompted, and that must still be recognized as a follow-up."""
		from dms_erp.sales.inquiry_api import _create_inquiry

		inquiry = _create_inquiry(dealer=self.dealer, item=self.item_code, qty=1, source="WhatsApp")
		comms_api._send_message(
			self.dealer,
			"Nordic Oak is currently out of stock. We'll notify you as soon as it's back.",
			related_type="Inquiry",
			related_reference=inquiry["id"],
		)
		return inquiry

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.flow_api._alt_item_suggestion")
	@patch("dms_erp.catalog.api._get_alt_items")
	@patch("dms_erp.comms.api.classify_affirmation")
	def test_asking_for_an_alternative_unprompted_still_gets_a_real_answer(
		self, mock_affirmation, mock_get_alt, mock_alt_suggestion, mock_send_text
	):
		# No "check alternatives" invitation was ever made (no alt was mapped
		# at the time), but a real one exists by the time the dealer asks on
		# their own -- classify_affirmation is what decides this counts as
		# "yes" (see its own docstring), not any wording we sent.
		self._give_an_out_of_stock_offer_without_invitation()
		mock_affirmation.return_value = "yes"
		mock_get_alt.return_value = ["ALT-CODE"]
		mock_alt_suggestion.return_value = "Nordic Ash (ALT-CODE)"
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="any other alternate items?"
		)

		mock_affirmation.assert_called_once_with("any other alternate items?")
		reply = comms_api.last_message(self.dealer)
		self.assertIn("Nordic Ash (ALT-CODE)", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.flow_api._alt_item_suggestion")
	@patch("dms_erp.catalog.api._get_alt_items")
	@patch("dms_erp.comms.api.classify_affirmation")
	def test_a_non_literal_affirmative_suggests_a_real_alternative(
		self, mock_affirmation, mock_get_alt, mock_alt_suggestion, mock_send_text
	):
		# "proceed" -- the whole point of using the LLM here instead of a fixed
		# yes/no word list.
		self._give_an_out_of_stock_offer()
		mock_affirmation.return_value = "yes"
		mock_get_alt.return_value = ["ALT-CODE"]
		mock_alt_suggestion.return_value = "Nordic Ash (ALT-CODE)"
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="proceed")

		mock_affirmation.assert_called_once_with("proceed")
		mock_get_alt.assert_called_once_with(self.item_code)
		mock_alt_suggestion.assert_called_once_with(self.dealer, {"id": self.item_code, "altItemIds": ["ALT-CODE"]})
		reply = comms_api.last_message(self.dealer)
		self.assertIn("Nordic Ash (ALT-CODE)", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.flow_api._alt_item_suggestion")
	@patch("dms_erp.catalog.api._get_alt_items")
	@patch("dms_erp.comms.api.classify_affirmation")
	def test_no_ready_alternative_falls_back_to_an_honest_message(
		self, mock_affirmation, mock_get_alt, mock_alt_suggestion, mock_send_text
	):
		self._give_an_out_of_stock_offer()
		mock_affirmation.return_value = "yes"
		mock_get_alt.return_value = []
		mock_alt_suggestion.return_value = None
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="haan")

		reply = comms_api.last_message(self.dealer)
		self.assertIn("don't have a ready alternative", reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.flow_api._alt_item_suggestion")
	@patch("dms_erp.catalog.api._get_alt_items")
	@patch("dms_erp.comms.api.classify_affirmation")
	def test_a_hindi_negative_just_acknowledges(self, mock_affirmation, mock_get_alt, mock_alt_suggestion, mock_send_text):
		self._give_an_out_of_stock_offer()
		mock_affirmation.return_value = "no"
		mock_send_text.return_value = True

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="nahi chahiye")

		mock_get_alt.assert_not_called()
		mock_alt_suggestion.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertIn("No problem", reply["text"])

	@patch("dms_erp.comms.api.classify_affirmation")
	@patch("dms_erp.comms.api.classify_message")
	def test_falls_through_to_normal_classification_with_no_prior_offer(self, mock_classify, mock_affirmation):
		# A fresh dealer thread -- nothing for this message to be a reply to.
		fresh_dealer = make_dealer("Comms Follow-Up Dealer Fresh")
		mock_classify.return_value = None

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=fresh_dealer, text="yes")

		mock_affirmation.assert_not_called()  # the cheap check short-circuits first -- no LLM call wasted
		mock_classify.assert_called_once()

	@patch("dms_erp.comms.api.classify_affirmation")
	@patch("dms_erp.comms.api.classify_message")
	def test_falls_through_when_the_previous_message_is_not_an_out_of_stock_offer(self, mock_classify, mock_affirmation):
		comms_api._send_message(
			self.dealer, "Good news — Nordic Oak is back in stock (5 boxes available).", related_type="Inquiry"
		)
		mock_classify.return_value = None

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="yes")

		mock_affirmation.assert_not_called()
		mock_classify.assert_called_once()

	@patch("dms_erp.comms.api.classify_affirmation")
	@patch("dms_erp.comms.api.classify_message")
	def test_an_unclear_llm_answer_falls_through_to_normal_classification(self, mock_classify, mock_affirmation):
		self._give_an_out_of_stock_offer()
		mock_affirmation.return_value = None  # the LLM said "unclear", or wasn't configured at all
		mock_classify.return_value = None

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="kal milte hain")

		mock_affirmation.assert_called_once()
		mock_classify.assert_called_once()


class TestParseSentAt(FrappeTestCase):
	"""Regression coverage for two real bugs found via a live end-to-end test, both on
	the same line: MariaDB's Datetime column rejects an ISO 8601 string outright (a
	SQL error, not a graceful no-op) -- and separately rejects a timezone-*aware*
	datetime just as hard, so parsing alone wasn't the whole fix. whats91 -- like
	WhatsApp Business API generally -- always sends "Z"-suffixed UTC timestamps."""

	def test_returns_now_for_none(self):
		self.assertIsNotNone(comms_api._parse_sent_at(None))

	def test_parses_an_iso_8601_utc_timestamp_as_naive_system_time(self):
		from zoneinfo import ZoneInfo

		from frappe.utils import get_system_timezone

		parsed = comms_api._parse_sent_at("2026-09-26T09:00:00.000Z")

		self.assertIsNone(parsed.tzinfo)  # MariaDB's Datetime column can't store an aware value
		expected = comms_api.get_datetime("2026-09-26T09:00:00.000Z").astimezone(ZoneInfo(get_system_timezone()))
		self.assertEqual(
			(parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute),
			(expected.year, expected.month, expected.day, expected.hour, expected.minute),
		)

	def test_falls_back_to_now_for_an_unparseable_string(self):
		self.assertIsNotNone(comms_api._parse_sent_at("not a real timestamp"))


class TestCommsCategoryInquiry(FrappeTestCase):
	"""comms' "consultative clarifying questions" backlog item -- a vague product
	need with no specific item named gets a clarifying question (category/size/
	finish), and a recognized answer gets a short, real, in-stock matching list
	from the dealer's own catalog, both gated behind WhatsApp Settings'
	category-inquiry toggle (off by default)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Category Inquiry Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011140")

		from dms_erp.catalog.dealer_catalog_api import set_product_visibility

		cls.item = make_item("COMMS-CATEGORY-ITEM", "Vitrified")
		frappe.db.set_value("Item", cls.item, {"custom_size": "600x1200", "custom_finish": "Glossy"})
		set_product_visibility(cls.dealer, cls.item, True)

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 0)

	def _give_a_category_question(self):
		comms_api._send_message(self.dealer, comms_api._category_clarifying_question(self.dealer), related_type="General")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_nothing_when_the_setting_is_off(self, mock_classify, mock_send_text):
		# Off is the default -- same silent fallback as "other" today.
		mock_classify.return_value = {"intent": "category_inquiry", "item_mention": "tiles for my bathroom"}

		comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="need tiles for my bathroom"
		)

		mock_send_text.assert_not_called()
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), 1)

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_asks_a_clarifying_question_with_real_categories_when_enabled(self, mock_classify, mock_send_text):
		mock_classify.return_value = {"intent": "category_inquiry", "item_mention": "tiles for my bathroom"}
		mock_send_text.return_value = True
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 1)

		comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="need tiles for my bathroom"
		)

		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["direction"], "Outbound")
		self.assertIn(comms_api._CATEGORY_INQUIRY_MARKER, reply["text"])
		self.assertIn("Vitrified", reply["text"])

	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_a_recognized_answer_lists_a_real_in_stock_match(self, mock_classify, mock_send_text, mock_stock):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 1)
		self._give_a_category_question()
		mock_send_text.return_value = True
		mock_stock.return_value = 40.0

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="Vitrified, 600x1200, Glossy")

		mock_classify.assert_not_called()  # answered deterministically, never a second LLM call
		reply = comms_api.last_message(self.dealer)
		self.assertIn(self.item, reply["text"])
		self.assertIn("600x1200", reply["text"])
		self.assertNotIn("₹", reply["text"])  # still never a price

	@patch("dms_erp.warehouse.utils.available_to_promise")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_a_recognized_answer_with_no_stock_gives_an_honest_reply(self, mock_classify, mock_send_text, mock_stock):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 1)
		self._give_a_category_question()
		mock_send_text.return_value = True
		mock_stock.return_value = 0.0

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="Vitrified, 600x1200, Glossy")

		mock_classify.assert_not_called()
		reply = comms_api.last_message(self.dealer)
		self.assertIn("don't currently have", reply["text"])
		self.assertNotIn(self.item, reply["text"])

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.catalog.api.resolve_item_mention")
	@patch("dms_erp.comms.api.classify_message")
	def test_falls_through_to_the_normal_pipeline_when_nothing_is_recognized(
		self, mock_classify, mock_resolve, mock_send_text
	):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 1)
		self._give_a_category_question()
		mock_classify.return_value = {"intent": "availability_check", "item_mention": self.item}
		mock_resolve.return_value = {"id": self.item, "name": self.item}
		mock_send_text.return_value = True

		with patch("dms_erp.warehouse.utils.available_to_promise", return_value=40.0), patch(
			"dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-CAT-TEST"}
		):
			comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text=self.item)

		# Named a specific item instead of answering with a category/size/finish --
		# the category follow-up recognizes nothing and falls through, so this
		# message still reaches classify_message exactly like any fresh one.
		mock_classify.assert_called_once_with(self.item)


class TestCommsDiscountPolicy(FrappeTestCase):
	"""comms' "transparent price-policy explanation" backlog item -- client
	decision: explain the real, existing flat discount policy as it stands
	today (never a per-item/per-tier cap), and never let the bot itself
	state, imply, or negotiate an actual discounted number."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Discount Policy Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011150")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_discount_policy_explanation_enabled", 0)

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_does_nothing_when_the_setting_is_off(self, mock_classify, mock_send_text):
		# Off is the default -- same silent fallback as any other unrecognized message.
		mock_classify.return_value = {"intent": "discount_request", "item_mention": None}

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="discount milega kya")

		mock_send_text.assert_not_called()
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), 1)

	@patch("dms_erp.pricing.api.get_dealer_price_list")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_explains_the_real_policy_using_the_dealers_own_price_list_when_enabled(
		self, mock_classify, mock_send_text, mock_price_list
	):
		mock_classify.return_value = {"intent": "discount_request", "item_mention": None}
		mock_send_text.return_value = True
		mock_price_list.return_value = "Master Dealer"
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_discount_policy_explanation_enabled", 1)

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="discount milega kya")

		reply = comms_api.last_message(self.dealer)
		self.assertEqual(reply["direction"], "Outbound")
		self.assertIn("Master Dealer", reply["text"])
		self.assertIn("team review it", reply["text"])

	@patch("dms_erp.pricing.api.get_dealer_price_list")
	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.comms.api.classify_message")
	def test_never_states_an_actual_discount_number(self, mock_classify, mock_send_text, mock_price_list):
		# The whole point -- the LLM/bot must never be the one to say a discounted
		# figure, only explain the policy and defer to a human.
		mock_classify.return_value = {"intent": "discount_request", "item_mention": "GVT-6013"}
		mock_send_text.return_value = True
		mock_price_list.return_value = "Standard Dealer"
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_discount_policy_explanation_enabled", 1)

		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT-6013 pe discount milega kya")

		reply = comms_api.last_message(self.dealer)
		self.assertNotIn("%", reply["text"])
		self.assertNotIn("₹", reply["text"])


REMEMBERED_ITEM = {"id": "GVT-6013", "name": "Nordic Oak"}
DETAILED_ITEM = {
	"id": "GVT-6013",
	"code": "GVT-6013",
	"name": "Nordic Oak",
	"size": "600x600",
	"finish": "Matt",
	"color": "Oak",
	"piecesPerBox": 4,
	"sqftPerBox": 16.0,
	"weightPerBoxKg": 24.5,
	"leadTimeDays": 7,
}


class TestCommsRememberedItem(FrappeTestCase):
	"""A message that names no item ("i need 50 boxes", "show the details of this item") is about the
	item this dealer was last answered about. `_remembered_item` is patched: what these check is what
	the webhook does with it, and that nothing is guessed when there is nothing to refer back to."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Remembered Item Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011124")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def setUp(self):
		# Each test starts a fresh chat: what we last asked a dealer is read back off the thread.
		frappe.db.delete("WhatsApp Message", {"dealer": self.dealer})

	def tearDown(self):
		frappe.set_user("Administrator")

	def _send(self, text):
		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text=text)

	def test_a_quantity_is_read_only_with_a_unit_word(self):
		ask = comms_api._asked_quantity
		self.assertEqual(ask("i need 50 boxes"), 50)
		self.assertEqual(ask("need 50 qty"), 50)
		self.assertEqual(ask("20 Boxes please"), 20)
		self.assertEqual(ask("send 12 pcs"), 12)
		# Not quantities: a bare number, a phone number, a size, a zero.
		self.assertIsNone(ask("50"))
		self.assertIsNone(ask("call me on 9900011123"))
		self.assertIsNone(ask("600x600 tiles"))
		self.assertIsNone(ask("0 boxes"))

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=170.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_a_quantity_with_no_item_is_answered_about_the_remembered_item(
		self, _classify, _remembered, mock_create_inquiry, _stock, _send_text, _affirm
	):
		self._send("i need 50 boxes")

		# The inquiry carries the quantity asked for, not a placeholder 1.
		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=50, source="WhatsApp")
		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("Nordic Oak", reply)
		self.assertIn("50 boxes are available", reply)
		self.assertNotIn("170", reply)
		self.assertIn("*quotation*", reply)
		self.assertNotIn("place order", reply)
		self.assertNotIn("Menu", reply)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=30.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value=None)
	def test_a_quantity_above_the_stock_is_said_to_be_short(
		self, _classify, _remembered, _create_inquiry, _stock, _send_text, _affirm
	):
		# The classifier gave nothing (e.g. unreachable): the quantity alone is enough, it is plain text.
		self._send("need 50 qty")

		reply = comms_api.last_message(self.dealer)["text"]
		# Only here, where it is less than asked, is a number said.
		self.assertIn("only 30 boxes are available", reply)
		self.assertIn("short of the 50", reply)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=170.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": None})
	def test_a_stock_question_about_this_item_is_answered_for_the_remembered_item(
		self, _classify, _remembered, mock_create_inquiry, _stock, _send_text, _affirm
	):
		self._send("is this one available?")

		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=1, source="WhatsApp")
		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("Nordic Oak", reply)
		self.assertIn("Nordic Oak is available", reply)
		self.assertNotIn("170", reply)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_nothing_is_guessed_when_no_item_was_discussed(self, _classify, _remembered, mock_create_inquiry, _affirm):
		before = comms_api.unreplied_inbound_count(self.dealer)

		self._send("i need 50 boxes")

		mock_create_inquiry.assert_not_called()
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), before + 1)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_a_message_that_is_neither_a_stock_question_nor_a_quantity_is_left_alone(
		self, _classify, _remembered, mock_create_inquiry, _affirm
	):
		self._send("thanks bhai")
		self._send("50")

		mock_create_inquiry.assert_not_called()


class TestCommsDetailsAndConfirmOrder(FrappeTestCase):
	"""A request for an item's details, and a dealer saying they confirm or want to place an order, are
	each answered rather than left in silence. What is checked is what the webhook sends; the lookups
	behind them have their own tests."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET
		cls.dealer = make_dealer("Comms Details Confirm Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011125")

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def setUp(self):
		# Each test starts a fresh chat: what we last asked a dealer is read back off the thread.
		frappe.db.delete("WhatsApp Message", {"dealer": self.dealer})

	def tearDown(self):
		frappe.set_user("Administrator")

	def _send(self, text):
		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text=text)

	def test_the_item_code_is_not_repeated_when_it_is_the_name_and_the_series_is_never_shown(self):
		same = {**DETAILED_ITEM, "name": "Tropicana White 600x600", "code": "Tropicana White 600x600", "series": "600X600 Double Charged"}

		text = comms_api._item_details_text(same, 10)

		self.assertEqual(text.splitlines()[0], "Tropicana White 600x600")
		self.assertNotIn("(Tropicana", text)
		self.assertNotIn("Series", text)
		self.assertNotIn("Double Charged", text)

	def test_a_request_for_details_is_recognised(self):
		self.assertTrue(comms_api._wants_details("show the detail of this item"))
		self.assertTrue(comms_api._wants_details("Arido LG 3056 show the details of this item?"))
		self.assertTrue(comms_api._wants_details("send specs"))
		# A question about one attribute of the item asks for its details too...
		self.assertTrue(comms_api._wants_details("what is the size of this item"))
		self.assertTrue(comms_api._wants_details("tell me the finish"))
		# ...but "size" inside an availability question does not.
		self.assertFalse(comms_api._wants_details("do you have 600x600 size"))
		self.assertFalse(comms_api._wants_details("is it available"))
		self.assertFalse(comms_api._wants_details("i need 50 boxes"))

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=170.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.comms.api._remembered_item", return_value=DETAILED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_details_of_this_item_are_given_for_the_remembered_item(
		self, _classify, _remembered, mock_create_inquiry, _stock, _send_text, _affirm
	):
		# "other" from the classifier: the wording alone is enough, so this does not depend on how it reads it.
		self._send("show the detail of this item")

		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=1, source="WhatsApp")
		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("Nordic Oak (GVT-6013)", reply)
		self.assertNotIn("Series", reply)
		self.assertIn("Size: 600x600", reply)
		self.assertIn("Finish: Matt", reply)
		self.assertIn("4 pcs per box", reply)
		# Whether it is available, not how much or in which batches (as in the dealer portal).
		self.assertIn("Available.", reply)
		self.assertNotIn("Batch", reply)
		self.assertNotIn("170", reply)
		self.assertIn("*quotation*", reply)
		self.assertNotIn("place order", reply)
		self.assertNotIn("Menu", reply)
		# Never a price, and not the one-line stock reply.
		self.assertNotIn("₹", reply)
		self.assertNotIn("Good news", reply)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=0.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.catalog.api.resolve_item_mention", return_value=DETAILED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "GVT 6013"})
	def test_details_of_a_named_item_are_given_instead_of_the_stock_line(
		self, _classify, _resolve, _create_inquiry, _stock, _send_text, _affirm
	):
		self._send("GVT 6013 show the details")

		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("Size: 600x600", reply)
		self.assertIn("Currently out of stock. Expected lead time: 7 days.", reply)

	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_confirming_an_order_is_taken_here_not_sent_to_the_menu(self, _classify, _send_text, _affirm, _remembered):
		self._send("i am confirm with order")

		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("Which item would you like to order?", reply)
		self.assertNotIn("Menu", reply)

	@patch("dms_erp.comms.api._order_status_text", return_value="ORDER-STATUS")
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_a_question_about_an_orders_status_is_not_told_to_place_one(self, _classify, _send_text, _affirm, _order):
		self._send("is my order confirmed?")

		reply = comms_api.last_message(self.dealer)["text"]
		self.assertEqual(reply, "ORDER-STATUS")
		self.assertNotIn("Place Order", reply)

	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_a_plain_yes_after_our_invite_to_order_starts_the_order_request(self, _send_text, _classify, _remembered):
		comms_api._send_message(
			self.dealer,
			"Nordic Oak: 50 boxes are available. Reply *place order* to order them, or *quotation* for a quotation.",
			related_type="Inquiry",
			related_reference="INQ-NOPE",
		)
		with patch("dms_erp.comms.api.classify_invite_reply", return_value="order") as asked:
			self._send("arre wahi chahiye mujhe")

		asked.assert_called_once()
		self.assertIn("Which item would you like to order?", comms_api.last_message(self.dealer)["text"])

	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_go_ahead_words_after_our_invite_are_taken_even_with_no_classifier(self, _send_text, _classify, _affirm, _remembered):
		"""A dealer says "place", "proceed", "go ahead", "haan kar do" -- not the exact words we offered."""
		invite = "Nordic Oak: 50 boxes are available. Reply *quotation* to get a quotation for them."
		for text in (
			"place", "proceed", "go ahead", "Go ahead please", "ok book it", "confirm", "haan kar do", "ok", "order this", "order it",
			"take it", "I'll take it", "yes please", "ji haan", "send it", "le lo", "bhej do", "sounds good", "go for it", "pls proceed",
			"chalega", "buy it", "theek hai",
		):
			comms_api._send_message(self.dealer, invite, related_type="General")
			with patch("dms_erp.comms.api._ask_or_note_request") as ask:
				self._send(text)
			# A go-ahead word takes the invitation's meaning; "order this" / "book it" say it is an order.
			self.assertEqual(ask.call_args.args[2], "order" if text in ("ok book it", "order this", "order it") else "quotation", text)
		for text in ("no", "not now", "don't proceed", "cancel", "good morning", "thanks", "send details", "hello"):
			comms_api._send_message(self.dealer, invite, related_type="General")
			with patch("dms_erp.comms.api._ask_or_note_request") as ask:
				self._send(text)
			ask.assert_not_called()

	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_any_other_reply_to_our_invitation_is_read_by_the_classifier_against_our_message(self, _send_text, _classify, _remembered):
		"""No word list to keep extending: "order this" or "bhej do" after "Reply *quotation*" means what the LLM says."""
		invite = "Nordic Oak: 50 boxes are available. Reply *quotation* to get a quotation for them."
		for answer, expected in (("order", "order"), ("quotation", "quotation")):
			comms_api._send_message(self.dealer, invite, related_type="General")
			with (
				patch("dms_erp.comms.api.classify_invite_reply", return_value=answer) as asked,
				patch("dms_erp.comms.api._ask_or_note_request") as ask,
			):
				self._send("arre bas order this wala kar dena")
			self.assertEqual(asked.call_args.args[1], invite)
			self.assertEqual(ask.call_args.args[2], expected)
		# A decline is left alone, and "unclear" falls through to the normal reading of the message.
		for answer in ("no", None):
			comms_api._send_message(self.dealer, invite, related_type="General")
			with (
				patch("dms_erp.comms.api.classify_invite_reply", return_value=answer),
				patch("dms_erp.comms.api._ask_or_note_request") as ask,
			):
				self._send("arre bas rehne do")
			ask.assert_not_called()
		# A go-ahead word that starts a longer sentence is not taken as a plain go-ahead.
		comms_api._send_message(self.dealer, invite, related_type="General")
		with (
			patch("dms_erp.comms.api.classify_invite_reply", return_value=None) as asked,
			patch("dms_erp.comms.api._ask_or_note_request") as ask,
		):
			self._send("ok but what about the discount")
		asked.assert_called_once()
		ask.assert_not_called()

	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_a_wish_to_buy_in_words_the_patterns_do_not_know_is_read_from_the_classifier(self, _send_text, _affirm, _remembered):
		for intent, kind in (("order_request", "order"), ("quotation_request", "quotation")):
			with (
				patch("dms_erp.comms.api.classify_message", return_value={"intent": intent, "item_mention": None}),
				patch("dms_erp.comms.api._ask_or_note_request") as ask,
			):
				self._send("bhai ye wala bhej do")
			self.assertEqual(ask.call_args.args[2], kind, intent)

	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_a_yes_is_not_read_unless_our_last_message_invited_an_order_and_it_is_short(self, _send_text, _classify):
		# Our last message is unrelated to an order: no question is put to the classifier at all.
		comms_api._send_message(self.dealer, "Your delivery is on the way.", related_type="General")
		with patch("dms_erp.comms.api.classify_invite_reply") as asked:
			self._send("yes")
			asked.assert_not_called()

		# After an invite, a long message is not a yes: not put to the classifier either.
		comms_api._send_message(self.dealer, "Let us know if you'd like to confirm the order.", related_type="General")
		with patch("dms_erp.comms.api.classify_invite_reply") as asked:
			self._send("what about the delivery date for the other tiles I asked you last week")
			asked.assert_not_called()


	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_an_order_or_quotation_request_with_no_item_asks_for_the_item(self, _classify, _send_text, _affirm, _remembered):
		for text in ("create order", "please create an order", "i want to place an order", "order karna hai"):
			self._send(text)
			self.assertIn("Which item would you like to order?", comms_api.last_message(self.dealer)["text"], text)
		for text in ("i need quotation", "can you send me a quotation?"):
			self._send(text)
			self.assertIn("Which item would you like a quotation for?", comms_api.last_message(self.dealer)["text"], text)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api._inquiry_status_text", return_value="INQUIRY-STATUS")
	@patch("dms_erp.comms.api._quotation_status_text", return_value="QUOTATION-STATUS")
	@patch("dms_erp.comms.api._order_status_text", return_value="ORDER-STATUS")
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	def test_where_is_my_order_quotation_and_inquiry_are_answered_from_the_dealers_records(
		self, _classify, _order, _quotation, _inquiry, _send_text, _affirm
	):
		for text in ("where is my order", "order status please", "is my order confirmed?", "order kab aayega", "track my order"):
			self._send(text)
			self.assertEqual(comms_api.last_message(self.dealer)["text"], "ORDER-STATUS", text)
		for text in ("where is my quotation", "quotation status", "send me the previous quotation pdf", "quote kab milega"):
			self._send(text)
			self.assertEqual(comms_api.last_message(self.dealer)["text"], "QUOTATION-STATUS", text)
		for text in ("list my inquiries", "what happened to my inquiries", "inquiry status", "my enquiries"):
			self._send(text)
			self.assertEqual(comms_api.last_message(self.dealer)["text"], "INQUIRY-STATUS", text)

	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api.classify_affirmation", return_value="yes")
	def test_a_plain_yes_after_our_invite_to_ask_for_a_quotation_starts_the_quotation_request(
		self, _affirm, _send_text, _classify, _remembered
	):
		comms_api._send_message(
			self.dealer,
			"Nordic Oak: 50 boxes are available. Reply *quotation* to get a quotation for them.",
			related_type="Inquiry",
			related_reference="INQ-NOPE",
		)
		with patch("dms_erp.comms.api._ask_or_note_request") as ask:
			self._send("yes")
		self.assertEqual(ask.call_args.args[2], "quotation")

	@patch("dms_erp.comms.api._whatsapp_auto_reply_send_enabled", return_value=True)
	@patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=0.4)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_a_fraction_of_a_box_is_out_of_stock_not_only_zero_boxes(self, _send_text, _available, _inquiry, _enabled):
		comms_api._send_stock_reply(self.dealer, REMEMBERED_ITEM, "availability_check", qty=8)
		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("out of stock", reply)
		self.assertNotIn("only 0", reply)

	@patch("dms_erp.comms.api._whatsapp_auto_reply_send_enabled", return_value=True)
	@patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=5.0)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_asking_how_many_are_available_is_answered_and_the_same_reply_is_not_looped(
		self, _send_text, _available, _inquiry, _enabled
	):
		for text in ("how many quantity available", "whats available qty?", "stock kitna hai", "how many boxes are there"):
			self.assertTrue(comms_api._asks_stock_count(text), text)
		for text in ("do you have this", "50 boxes", "how much is the price"):
			self.assertFalse(comms_api._asks_stock_count(text), text)

		comms_api._send_stock_reply(self.dealer, REMEMBERED_ITEM, "availability_check", asks_count=True)
		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("don't share stock counts", reply)
		self.assertTrue(reply.endswith("How many boxes do you need?"))  # a bare number next is read as the answer
		self.assertNotIn("5 boxes", reply)

		# The same reply goes out at most STOCK_REPEAT_LIMIT times in a row; after that nothing more is sent.
		for _i in range(comms_api.STOCK_REPEAT_LIMIT + 2):
			comms_api._send_stock_reply(self.dealer, REMEMBERED_ITEM, "availability_check", asks_count=True)
		sent = [
			m for m in frappe.get_all("WhatsApp Message", filters={"dealer": self.dealer, "direction": "Outbound"}, pluck="text")
			if "don't share stock counts" in m
		]
		self.assertEqual(len(sent), comms_api.STOCK_REPEAT_LIMIT)

	@patch("dms_erp.comms.api._quotation_status_text", return_value="QUOTATION-STATUS")
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api._whatsapp_auto_reply_send_enabled", return_value=True)
	def test_a_status_question_the_patterns_miss_is_answered_from_the_classifiers_reading(self, _enabled, _send_text, _status):
		with (
			patch("dms_erp.comms.api.classify_affirmation", return_value=None),
			patch("dms_erp.comms.api.classify_message", return_value={"intent": "quotation_status", "item_mention": None}),
		):
			self._send("mera wo kagaz aaya kya jo maine maanga tha")
		self.assertEqual(comms_api.last_message(self.dealer)["text"], "QUOTATION-STATUS")

	def test_misspelt_key_words_are_put_right_for_the_patterns_only(self):
		self.assertEqual(comms_api._fix_typos("when i will receive my quotaion?"), "when i will receive my quotation?")
		self.assertEqual(comms_api._fix_typos("qoutation staus"), "quotation status")
		# Ordinary words and item names are left as typed.
		for text in ("Nordic Oak 600x600", "do you have older stock", "quota", "hello there"):
			self.assertEqual(comms_api._fix_typos(text), text)

	def test_listing_quotations_shows_a_submitted_one_and_the_requests_still_with_our_team(self):
		"""A later request still being prepared must not hide an earlier quotation Pacific has already submitted."""
		submitted = SimpleNamespace(name="SAL-QTN-X-1", status="Open", valid_till=None, grand_total=15340)
		with (
			patch("dms_erp.comms.api._issued_quotation", return_value=None),
			patch(
				"frappe.get_all",
				side_effect=[[submitted], [SimpleNamespace(name="INQ-X-3")]],
			),
			patch("frappe.db.get_value", side_effect=[SimpleNamespace(item="I", qty=2), "Black Tile"]),
		):
			text = comms_api._quotation_status_text(self.dealer)
		self.assertIn("SAL-QTN-X-1", text)
		self.assertIn("15,340", text)
		self.assertIn("INQ-X-3", text)
		self.assertIn("Black Tile, 2 boxes", text)

	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=170.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	def test_the_reply_asks_the_quantity_and_a_bare_number_after_it_is_the_answer(
		self, _remembered, mock_create_inquiry, _available, _send_text, _classify
	):
		comms_api._send_message(
			self.dealer,
			"Nordic Oak is available. How many boxes do you need?",
			related_type="Inquiry",
			related_reference="INQ-NOPE",
		)

		self._send("50")

		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=50, source="WhatsApp")
		self.assertIn("50 boxes are available", comms_api.last_message(self.dealer)["text"])

	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.sales.inquiry_api._create_inquiry")
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	def test_a_bare_number_not_after_our_question_is_left_alone(self, _remembered, mock_create_inquiry, _send_text, _classify):
		comms_api._send_message(self.dealer, "Your delivery is on the way.", related_type="General")

		self._send("50")

		mock_create_inquiry.assert_not_called()
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), 1)

	def _quotation_flow_patches(self, remembered, inquiry_qty):
		"""The lookups around a quotation request, stubbed; the request itself (`_request_quotation`) is the mock
		the tests then read."""
		return (
			patch("dms_erp.comms.api._remembered_item", return_value=remembered),
			patch("dms_erp.comms.api._open_whatsapp_inquiry", return_value={"inquiry": "INQ-Q", "row_name": "r", "qty": inquiry_qty}),
			patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-Q"}),
			patch("dms_erp.comms.api.classify_affirmation", return_value=None),
			patch("dms_erp.comms.whats91.send_text_message", return_value=True),
			patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None}),
		)

	def test_a_quotation_request_asks_the_quantity_then_records_it_like_the_portal_does(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=1)
		with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
			"dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}
		) as request:
			self._send("i need quotation")
			ask = comms_api.last_message(self.dealer)["text"]
			self.assertEqual(ask, "For the quotation, how many boxes of Nordic Oak do you need?")
			request.assert_not_called()

			self._send("50")

			# The same core the portal's "Ask for quotation" calls, for this dealer and that inquiry.
			request.assert_called_once_with(self.dealer, "INQ-Q")
			reply = comms_api.last_message(self.dealer)["text"]
			self.assertIn("Noted", reply)
			self.assertIn("50 boxes of Nordic Oak", reply)
			self.assertIn("INQ-Q", reply)

	def test_a_quotation_request_with_the_quantity_known_is_recorded_at_once(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=40)
		with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
			"dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}
		) as request:
			self._send("quotation please")

			request.assert_called_once_with(self.dealer, "INQ-Q")
			self.assertIn("40 boxes of Nordic Oak", comms_api.last_message(self.dealer)["text"])

	def test_a_quotation_already_asked_for_is_said_to_be_with_the_team_not_raised_again(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=40)
		with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
			"dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": False}
		):
			self._send("quotation please")

		self.assertIn("already with our team", comms_api.last_message(self.dealer)["text"])

	@patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-Q"})
	@patch("dms_erp.comms.api._open_whatsapp_inquiry", return_value=None)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=40.0)
	@patch("dms_erp.catalog.api.resolve_item_mention", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_with_no_item_yet_the_item_is_asked_then_the_quantity_then_it_is_recorded(
		self, _send_text, _affirm, _remembered, _resolve, _available, _open, _inquiry
	):
		with patch("dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}) as request:
			with patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None}):
				self._send("send me a quote")
			self.assertIn("Which item would you like a quotation for?", comms_api.last_message(self.dealer)["text"])

			# Naming the item now carries on as the quotation, not as a stock question.
			with patch(
				"dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "GVT 6013"}
			):
				self._send("GVT 6013")
			ask = comms_api.last_message(self.dealer)["text"]
			self.assertIn("Nordic Oak is available.", ask)
			self.assertIn("For the quotation, how many boxes of Nordic Oak do you need?", ask)
			request.assert_not_called()

			with patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM), patch(
				"dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None}
			):
				self._send("25 boxes")

			request.assert_called_once_with(self.dealer, "INQ-Q")
			self.assertIn("25 boxes of Nordic Oak", comms_api.last_message(self.dealer)["text"])

	@patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-Q"})
	@patch("dms_erp.comms.api._open_whatsapp_inquiry", return_value=None)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=40.0)
	@patch("dms_erp.catalog.api.resolve_item_mention", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "GVT 6013"})
	def test_a_quotation_asked_with_the_item_and_quantity_in_one_message_is_recorded_at_once(
		self, _classify, _send_text, _affirm, _resolve, _available, _open, _inquiry
	):
		with patch("dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}) as request:
			self._send("quotation for GVT 6013 50 boxes")

		request.assert_called_once_with(self.dealer, "INQ-Q")
		self.assertIn("50 boxes of Nordic Oak", comms_api.last_message(self.dealer)["text"])

	@patch(
		"dms_erp.comms.api.classify_message",
		# As the live classifier read them: the typo is nothing, the clean number "10" an item named "10".
		side_effect=lambda text: {"intent": "availability_check", "item_mention": "10"}
		if text == "10"
		else {"intent": "other", "item_mention": None},
	)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=170.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM)
	def test_a_number_is_the_answer_even_after_a_message_we_could_not_read_and_is_never_looked_up_as_an_item(
		self, _remembered, mock_create_inquiry, _available, _send_text, _classify
	):
		# As seen live: our question, then a typo ("1o") that got no reply, then "10".
		comms_api._send_message(
			self.dealer, "Nordic Oak is available. How many boxes do you need?", related_type="Inquiry", related_reference="INQ-NOPE"
		)
		comms_api.webhook_inbound_message(secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="1o")

		self._send("10")

		mock_create_inquiry.assert_called_once_with(dealer=self.dealer, item="GVT-6013", qty=10, source="WhatsApp")
		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("10 boxes are available", reply)
		self.assertNotIn("exact match", reply)

	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "10"})
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	def test_a_bare_number_the_classifier_calls_an_item_gets_no_clarifying_question(self, _remembered, _send_text, _classify):
		with patch("dms_erp.catalog.api.resolve_item_by_name") as by_name:
			self._send("10")

		by_name.assert_not_called()
		self.assertEqual(comms_api.unreplied_inbound_count(self.dealer), 1)

	def test_an_order_asks_the_quantity_then_raises_the_quotation_first_like_the_portal(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=1)
		with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
			"dms_erp.comms.api._issued_quotation", return_value=None
		), patch("dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}) as request:
			self._send("place order")
			self.assertEqual(comms_api.last_message(self.dealer)["text"], "For the order, how many boxes of Nordic Oak do you need?")
			request.assert_not_called()

			self._send("50")

			# A quotation request, the portal's own: the order is confirmed only after the dealer has seen it.
			request.assert_called_once_with(self.dealer, "INQ-Q")
			reply = comms_api.last_message(self.dealer)["text"]
			self.assertIn("we first raise a quotation for 50 boxes of Nordic Oak", reply)
			self.assertIn("reply *place order* with your PO number", reply)

	def test_an_order_with_the_quantity_known_raises_the_quotation_at_once(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=40)
		with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
			"dms_erp.comms.api._issued_quotation", return_value=None
		), patch("dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}) as request:
			self._send("create order")

			request.assert_called_once_with(self.dealer, "INQ-Q")
			self.assertIn("40 boxes of Nordic Oak", comms_api.last_message(self.dealer)["text"])

	@patch("dms_erp.comms.api._issued_quotation", return_value=None)
	@patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-Q"})
	@patch("dms_erp.comms.api._open_whatsapp_inquiry", return_value=None)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=40.0)
	@patch("dms_erp.catalog.api.resolve_item_mention", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api._remembered_item", return_value=None)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	def test_with_no_item_an_order_asks_the_item_then_the_quantity_then_raises_the_quotation(
		self, _send_text, _affirm, _remembered, _resolve, _available, _open, _inquiry, _issued
	):
		with patch("dms_erp.sales.dealer_portal_api._request_quotation", return_value={"flagged": 1, "first": True}) as request:
			with patch("dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None}):
				self._send("place order")
			self.assertIn("Which item would you like to order?", comms_api.last_message(self.dealer)["text"])

			with patch(
				"dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "GVT 6013"}
			):
				self._send("GVT 6013")
			self.assertIn("For the order, how many boxes of Nordic Oak do you need?", comms_api.last_message(self.dealer)["text"])

			with patch("dms_erp.comms.api._remembered_item", return_value=REMEMBERED_ITEM), patch(
				"dms_erp.comms.api.classify_message", return_value={"intent": "other", "item_mention": None}
			):
				self._send("25 boxes")

			request.assert_called_once_with(self.dealer, "INQ-Q")
			self.assertIn("25 boxes of Nordic Oak", comms_api.last_message(self.dealer)["text"])

	@patch("dms_erp.comms.api._inquiry_for_reply", return_value={"id": "INQ-Q"})
	@patch("dms_erp.comms.api._open_whatsapp_inquiry", return_value=None)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=40.0)
	@patch("dms_erp.catalog.api.resolve_item_mention", return_value=REMEMBERED_ITEM)
	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "GVT 6013"})
	def test_an_item_named_later_is_not_taken_as_the_answer_to_an_old_which_item_question(
		self, _classify, _send_text, _affirm, _resolve, _available, _open, _inquiry
	):
		comms_api._send_message(self.dealer, "Which item would you like to order? Send its name or code.", related_type="General")
		comms_api._send_message(self.dealer, "Something else we said in between.", related_type="General")

		self._send("GVT 6013")

		self.assertEqual(comms_api.last_message(self.dealer)["text"], "Nordic Oak is available. How many boxes do you need?")

	QUOTATION = SimpleNamespace(name="SAL-QTN-2027-00009", grand_total=11800.0, items=[])

	def test_an_order_is_confirmed_with_a_po_number_once_a_quotation_has_been_issued(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=40)
		placed = "Order SAL-ORD-2027-00001 has been placed against your PO PO-4521 from quotation SAL-QTN-2027-00009."
		with patches[0], patches[1], patches[2], patches[3], patches[5], patch(
			"dms_erp.comms.api._issued_quotation", return_value=self.QUOTATION
		), patch("dms_erp.comms.flow_api._accept_whatsapp_quotation", return_value={"message": placed}) as accept, patch(
			"dms_erp.comms.api._whatsapp_auto_reply_send_enabled", return_value=True
		), patch("dms_erp.comms.whats91.send_text_message", return_value=True) as send:
			self._send("confirm order")
			self.assertEqual(
				comms_api.last_message(self.dealer)["text"],
				"To confirm quotation SAL-QTN-2027-00009 (total ₹11,800), please send your PO number.",
			)
			accept.assert_not_called()

			self._send("PO-4521")

			# The Flow's own step places it (credit gate and safe messages included); here its reply is sent for real.
			accept.assert_called_once_with(self.dealer, "SAL-QTN-2027-00009", "PO-4521")
			send.assert_called_with("9900011125", placed)

	def test_declining_or_a_reply_that_is_not_a_po_number_never_places_an_order(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=40)
		with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patch(
			"dms_erp.comms.api._issued_quotation", return_value=self.QUOTATION
		), patch("dms_erp.comms.flow_api._accept_whatsapp_quotation") as accept:
			self._send("place order")
			self._send("cancel")
			self.assertIn("No problem", comms_api.last_message(self.dealer)["text"])

			self._send("place order")
			self._send("let me think about it")  # no digit: not a PO number

			accept.assert_not_called()

	def test_a_yes_after_the_quotation_is_shown_asks_for_the_po_number(self):
		patches = self._quotation_flow_patches(REMEMBERED_ITEM, inquiry_qty=40)
		comms_api._send_message(
			self.dealer,
			"📄 Quotation SAL-QTN-2027-00009\nTotal: ₹11,800\nReply *place order* to place the order against this quotation.",
			related_type="General",
		)
		with patches[0], patches[1], patches[2], patches[4], patches[5], patch(
			"dms_erp.comms.api._issued_quotation", return_value=self.QUOTATION
		), patch("dms_erp.comms.api.classify_affirmation", return_value="yes"):
			self._send("haan")

		self.assertIn("please send your PO number", comms_api.last_message(self.dealer)["text"])

	def test_an_item_named_by_its_own_code_is_not_written_twice_in_the_quotation(self):
		quotation = SimpleNamespace(items=[SimpleNamespace(item_name="ARIDO-3056", item_code="ARIDO-3056")])
		with patch(
			"dms_erp.comms.flow_api._quotation_message", return_value="• ARIDO-3056 (ARIDO-3056) — 10 Box × ₹500 = ₹5,000"
		):
			text = comms_api._quotation_ready_text(quotation)

		self.assertIn("• ARIDO-3056 — 10 Box", text)
		self.assertNotIn("(ARIDO-3056)", text)

	def test_an_issued_quotation_is_shown_with_how_to_confirm_it(self):
		with patch("dms_erp.comms.flow_api._quotation_message", return_value="📄 Quotation SAL-QTN-2027-00009\nTotal: ₹11,800"):
			text = comms_api._quotation_ready_text(self.QUOTATION)

		self.assertIn("Total: ₹11,800", text)
		self.assertTrue(text.endswith("Reply *place order* to place the order against this quotation."))


class TestCommsInquiryReuse(FrappeTestCase):
	"""One conversation about one item is one inquiry: a repeat question, or a quantity said after it,
	reuses the open WhatsApp inquiry instead of adding another."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_purchase()
		setup_warehouse()
		cls.item = make_item("COMMS-REUSE-ITEM", "Vitrified")
		cls.other_item = make_item("COMMS-REUSE-OTHER", "Vitrified")
		cls.dealer = make_dealer("Comms Reuse Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", "9900011126")
		frappe.conf.dms_erp_whatsapp_webhook_secret = TEST_WEBHOOK_SECRET

	@classmethod
	def tearDownClass(cls):
		frappe.conf.pop("dms_erp_whatsapp_webhook_secret", None)
		super().tearDownClass()

	def setUp(self):
		# Each test starts a fresh chat: what we last asked a dealer is read back off the thread, and an inquiry
		# an earlier test left is put outside the reuse window so it cannot be picked up.
		frappe.db.delete("WhatsApp Message", {"dealer": self.dealer})
		frappe.db.sql(
			"update `tabInquiry` set creation = %s where dealer = %s",
			(add_to_date(now_datetime(), hours=-5), self.dealer),
		)

	def tearDown(self):
		frappe.set_user("Administrator")

	def _count(self, item):
		return frappe.db.count("Inquiry Item", {"item": item, "parent": ["in", frappe.get_all("Inquiry", {"dealer": self.dealer}, pluck="name")]})

	def test_a_repeat_question_reuses_the_open_inquiry(self):
		first = comms_api._inquiry_for_reply(self.dealer, self.item, None)
		second = comms_api._inquiry_for_reply(self.dealer, self.item, None)

		self.assertEqual(first["id"], second["id"])
		self.assertEqual(self._count(self.item), 1)

	def test_the_first_quantity_fills_the_placeholder_and_a_different_one_is_a_new_inquiry(self):
		asked = comms_api._inquiry_for_reply(self.dealer, self.item, None)
		said = comms_api._inquiry_for_reply(self.dealer, self.item, 40)
		again = comms_api._inquiry_for_reply(self.dealer, self.item, 40)
		no_qty = comms_api._inquiry_for_reply(self.dealer, self.item, None)

		# "is it there?", then "40", then either again: one inquiry, at 40.
		self.assertEqual({asked["id"], said["id"], again["id"], no_qty["id"]}, {asked["id"]})
		row = frappe.db.get_value("Inquiry Item", {"parent": asked["id"]}, ["qty", "availability_status"], as_dict=True)
		self.assertEqual(row.qty, 40)
		# No stock of this item: the quantity is missed demand, which reorder planning reads.
		self.assertEqual(row.availability_status, "Out of Stock")

		bigger = comms_api._inquiry_for_reply(self.dealer, self.item, 100)
		smaller = comms_api._inquiry_for_reply(self.dealer, self.item, 5)

		# A different quantity is a different request: its own inquiry, and the 40 is not overwritten.
		self.assertEqual(len({asked["id"], bigger["id"], smaller["id"]}), 3)
		self.assertEqual(frappe.db.get_value("Inquiry Item", {"parent": asked["id"]}, "qty"), 40)
		self.assertEqual(frappe.db.get_value("Inquiry Item", {"parent": bigger["id"]}, "qty"), 100)

	def test_an_inquiry_a_quotation_was_asked_for_is_never_changed(self):
		first = comms_api._inquiry_for_reply(self.dealer, self.item, None)
		frappe.db.set_value("Inquiry", first["id"], "dealer_requested_quote", 1)

		second = comms_api._inquiry_for_reply(self.dealer, self.item, 60)

		# Even the placeholder of a quoted inquiry is left as it was (the draft quotation was made from it).
		self.assertNotEqual(first["id"], second["id"])
		self.assertEqual(frappe.db.get_value("Inquiry Item", {"parent": first["id"]}, "qty"), 1)

	def test_another_item_gets_its_own_inquiry(self):
		a = comms_api._inquiry_for_reply(self.dealer, self.item, 1)
		b = comms_api._inquiry_for_reply(self.dealer, self.other_item, 1)

		self.assertNotEqual(a["id"], b["id"])

	def test_an_inquiry_older_than_the_window_is_not_reused(self):
		old = comms_api._inquiry_for_reply(self.dealer, self.item, 1)
		frappe.db.set_value(
			"Inquiry",
			old["id"],
			"creation",
			add_to_date(now_datetime(), minutes=-(comms_api.INQUIRY_REUSE_MINUTES + 30)),
			update_modified=False,
		)

		self.assertNotEqual(comms_api._inquiry_for_reply(self.dealer, self.item, 1)["id"], old["id"])

	def test_the_dealers_inquiries_are_listed_with_where_each_has_got_to(self):
		inquiry = comms_api._inquiry_for_reply(self.dealer, self.item, 30)

		text = comms_api._inquiry_status_text(self.dealer)

		self.assertIn("Here are your latest inquiries:", text)
		self.assertIn(inquiry["id"], text)
		self.assertIn("30 boxes", text)
		self.assertIn("Open", text)
		# Once the dealer has asked for a quotation it says so.
		frappe.db.set_value("Inquiry", inquiry["id"], "dealer_requested_quote", 1)
		self.assertIn("Quotation requested — with our team", comms_api._inquiry_status_text(self.dealer))
		# And a dealer with none is told so.
		self.assertIn("couldn't find any inquiries", comms_api._inquiry_status_text(make_dealer("Comms Reuse Empty Dealer")))

	def test_an_inquiry_from_another_channel_is_not_touched(self):
		phone = inquiry_api.create_inquiry(dealer=self.dealer, item=self.item, qty=10, source="Phone")

		mine = comms_api._inquiry_for_reply(self.dealer, self.item, 30)

		self.assertNotEqual(mine["id"], phone["id"])
		self.assertEqual(frappe.db.get_value("Inquiry Item", {"parent": phone["id"]}, "qty"), 10)

	@patch("dms_erp.comms.api.classify_affirmation", return_value=None)
	@patch("dms_erp.comms.whats91.send_text_message", return_value=True)
	@patch("dms_erp.warehouse.utils.available_to_promise", return_value=40.0)
	@patch("dms_erp.sales.inquiry_api._create_inquiry", return_value={"id": "INQ-TEST"})
	@patch("dms_erp.catalog.api.resolve_item_mention", return_value={"id": "GVT-6013", "name": "Nordic Oak"})
	@patch("dms_erp.comms.api.classify_message", return_value={"intent": "availability_check", "item_mention": "GVT 6013"})
	def test_an_in_stock_item_is_said_to_be_in_stock_not_back_in_stock(
		self, _classify, _resolve, _create, _stock, _send_text, _affirm
	):
		comms_api.webhook_inbound_message(
			secret=TEST_WEBHOOK_SECRET, dealer=self.dealer, text="GVT 6013 stock hai kya"
		)

		reply = comms_api.last_message(self.dealer)["text"]
		self.assertIn("Nordic Oak is available", reply)
		self.assertNotIn("40", reply)
		self.assertNotIn("back in stock", reply)
		self.assertNotIn("Good news", reply)


class TestCommsWordingCoverage(FrappeTestCase):
	"""A dealer is not expected to use one exact word: the same request in other words, a typo-free Hinglish
	version or with the number the other way round has to get the same answer, and ordinary chat must not
	be mistaken for a request. These only read the wording rules; nothing is sent or stored."""

	def _order_kind(self, text):
		return "order" if comms_api._is_order_request(text) else None

	@staticmethod
	def _status_kind(text):
		text = comms_api._fix_typos(text)  # as _maybe_status_reply reads it
		if comms_api._QUOTATION_WHERE_RE.search(text):
			return "quotation status"
		if comms_api._INQUIRY_WHERE_RE.search(text):
			return "inquiry status"
		return "order status" if comms_api._ORDER_WHERE_RE.search(text) else None

	def test_details_are_recognised_in_many_wordings(self):
		for text in (
			"show details", "item details", "details please", "give me details", "full details", "detail of this item",
			"send specifications", "specs", "tell me about this item", "tell me more", "describe this item",
			"about this item", "more info", "information about it", "what is the size", "which finish",
			"what's the finish", "thickness?", "weight of this", "how many pieces in a box", "pieces per box",
			"coverage per box", "sq ft per box", "what is the colour", "kya size hai", "details bhejo", "iski jaankari do",
		):
			with self.subTest(text=text):
				self.assertTrue(comms_api._wants_details(text))
		for text in (
			"is it available", "do you have 600x600 size", "i need 50 boxes", "thanks", "send price", "give me more discount",
			"send more tiles", "what is the price", "how many boxes do you have", "tell me your price", "show me new designs",
		):
			with self.subTest(text=text):
				self.assertFalse(comms_api._wants_details(text))

	def test_a_quantity_is_recognised_either_way_round_and_in_other_unit_words(self):
		for text in (
			"50 boxes", "i need 50 boxes", "need 50 qty", "50 pcs", "50 pieces", "qty 50", "quantity: 50", "50 nos",
			"boxes 50", "50 cartons", "50 ctn", "50 boxes chahiye", "50 box bhej do", "send 50 boxes", "50boxes",
		):
			with self.subTest(text=text):
				self.assertEqual(comms_api._asked_quantity(text), 50)
		for text in ("50", "call 9900011123", "600x600 tiles", "0 boxes", "2026", "room no 5", "box of tiles", "i need boxes"):
			with self.subTest(text=text):
				self.assertIsNone(comms_api._asked_quantity(text))

	def test_an_order_quotation_or_status_request_is_recognised_in_many_wordings(self):
		for text in (
			"confirm order", "i confirm the order", "place order", "place an order", "create order", "make an order",
			"raise order", "book order", "order now", "i want to order", "need to order", "order karna hai", "order karo",
			"order dena hai", "i am confirm with order", "how do i place an order?", "can i place order?", "order confirm kar do",
		):
			with self.subTest(text=text):
				self.assertEqual(self._order_kind(text), "order")
		for text in (
			"quotation", "i need quotation", "send quotation", "give me a quote", "can you send me a quotation?",
			"quotation bhejo", "quote do", "estimate please", "proforma invoice",
		):
			with self.subTest(text=text):
				self.assertTrue(comms_api._is_quotation_request(text))
		for text in (
			"where is my order", "order status", "is my order confirmed?", "track my order", "has my order been dispatched",
			"when will my order arrive", "has the order been received", "order kab aayega", "my order kahan hai", "delivery status",
			"what happened to my order", "any news on my order",
			"list my orders", "show my orders", "my orders", "check my order", "view orders", "list my ordrs",
		):
			with self.subTest(text=text):
				self.assertEqual(self._status_kind(text), "order status")
		for text in (
			"where is my quotation", "quotation status", "send me the previous quotation pdf", "quote kab milega",
			"has the quotation been sent", "quotation update", "what happened to my quotation", "what append to quotations", "any news on the quote",
				"list my quotations", "show my quotes", "my quotations", "check all quotations", "list my quotation",
				"when i will receive my quotaion?", "wher is my qoutation", "quotaion status", "any news on my quotatoin",
		):
			with self.subTest(text=text):
				self.assertEqual(self._status_kind(text), "quotation status")
				self.assertFalse(comms_api._is_quotation_request(text))
		for text in (
			"list my inquiries", "show my enquiries", "what happened to my inquiries", "inquiry status", "my enquiry",
			"check my inquiry", "any update on my enquiries", "pending inquiries", "inquiries kahan hai", "my inqury status", "show my enqiries",
		):
			with self.subTest(text=text):
				self.assertEqual(self._status_kind(text), "inquiry status")
		# Chat that is none of them.
		for text in (
			"i want to enquire about tiles", "raise an inquiry", "new inquiry for 50 boxes", "hello", "thanks for the order", "i need 50 boxes", "order tomorrow", "cancel my order", "give me more discount",
			"what is the price",
		):
			with self.subTest(text=text):
				self.assertIsNone(self._order_kind(text))
				self.assertFalse(comms_api._is_quotation_request(text))
				self.assertIsNone(self._status_kind(text))
