from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.comms import api as comms_api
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

	def tearDown(self):
		frappe.set_user("Administrator")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
		self.assertIn("40", reply["text"])
		# BRD-unrelated, this session's own real finding: _send_message alone never
		# transmitted anything -- _maybe_auto_reply is the one caller that also
		# attempts a real send, and logs "Sent" only once that send actually succeeded.
		mock_send_text.assert_called_once_with("9900011123", reply["text"])
		self.assertEqual(reply["status"], "Sent")

	@patch("dms_erp.comms.whats91.send_text_message")
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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
	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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

	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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

	@patch("dms_erp.warehouse.utils.total_stock_for_item")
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

		with patch("dms_erp.warehouse.utils.total_stock_for_item", return_value=40.0), patch(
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
