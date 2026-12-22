from html import escape
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_months, today

from dms_erp.catalog import display_monitoring, sample_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.comms import api as comms_api
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.warehouse import allocation_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_bay,
	make_dealer,
	make_item,
	make_supplier,
)

SETTINGS = "DMS Catalog Settings"


def _picture() -> bytes:
	from io import BytesIO

	from PIL import Image

	out = BytesIO()
	Image.new("RGB", (4, 4), "white").save(out, format="PNG")
	return out.getvalue()


class _FakeUpload:
	filename = "display.png"
	mimetype = "image/png"

	def __init__(self, content=None):
		data = _picture() if content is None else content
		self.stream = SimpleNamespace(read=lambda: data)


class TestDisplayMonitoring(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_warehouse()
		cls.supplier = make_supplier("Display Monitoring Supplier")
		cls.dealer = make_dealer("Display Monitoring Dealer")
		frappe.db.set_value("Customer", cls.dealer, {"custom_email": "dealer@display.test", "custom_phone": "9876543210"})
		cls.item = make_item("DISPLAY-MON-ITEM", "Vitrified")
		pricing_api.ensure_price_record(cls.item, cls.supplier, 400, 25, "2026-08-01")
		make_bay("DISPLAY-MAIN-01", bay_type="main", categories=["Vitrified"])
		allocation_api.create_allocation(
			item=cls.item,
			batch_no="DISPLAY-BATCH-1",
			total_qty=200,
			lines=[{"bay": "DISPLAY-MAIN-01", "qty": 200}],
			supplier=cls.supplier,
		)

	def setUp(self):
		self._set(months="3, 6, 12", email=1, whatsapp=1)
		self.mails = []
		patcher = patch.object(frappe, "sendmail", lambda **kwargs: self.mails.append(kwargs))
		patcher.start()
		self.addCleanup(patcher.stop)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.local.request = None

	def _set(self, months="3, 6, 12", email=1, whatsapp=1):
		frappe.db.set_single_value(SETTINGS, "display_reminder_months", months)
		frappe.db.set_single_value(SETTINGS, "display_reminder_by_email", email)
		frappe.db.set_single_value(SETTINGS, "display_reminder_by_whatsapp", whatsapp)

	def _slip(self, age_months=4, dealer=None):
		request = sample_api.create_sample_request(item=self.item, dealer=dealer or self.dealer, qty=1)
		approved = sample_api.approve_sample_request(request["id"], approve=True)
		slip = sample_api.issue_sample(approved["id"], bay="DISPLAY-MAIN-01", batch_no="DISPLAY-BATCH-1")["placement"]["id"]
		frappe.db.set_value("Display Placement Slip", slip, "placement_date", add_months(today(), -age_months))
		return slip

	def _only(self, slip):
		"""Other tests' slips are in the database too; park them so a count means this one."""
		frappe.db.set_value(
			"Display Placement Slip", {"name": ["!=", slip], "status": "Active"}, "status", "Removed"
		)

	def _responses(self, slip):
		return frappe.get_all("Sample Display Reconciliation", filters={"placement_slip": slip}, fields=["response", "responded_via", "action"])

	# -- the list of months -----------------------------------------------------------------------

	def test_months_are_read_from_the_setting(self):
		self.assertEqual(display_monitoring.parse_months("12, 3 ,6"), (3, 6, 12))
		self._set(months="2, 5")
		self.assertEqual(display_monitoring.reminder_months(), (2, 5))

	def test_a_bad_list_is_refused_when_saved_and_ignored_by_the_job(self):
		for bad in ("", "three", "0", "61", "3, 3", "1,2,3,4,5,6,7", "3.5"):
			with self.assertRaises(ValueError, msg=bad):
				display_monitoring.parse_months(bad)
		doc = frappe.get_doc(SETTINGS)
		doc.display_reminder_months = "soon"
		with self.assertRaises(frappe.ValidationError):
			doc.validate()
		self._set(months="soon")  # reached the database some other way
		self.assertEqual(display_monitoring.reminder_months(), (3, 6, 12))

	def test_the_reminder_follows_the_configured_months(self):
		slip = self._slip(age_months=0)
		self._only(slip)
		frappe.db.set_value("Display Placement Slip", slip, "placement_date", add_days(add_months(today(), -2), -3))
		self.assertEqual(sample_api.send_display_monitoring_reminders(), 0)  # about 2 months: 3 is not reached
		self._set(months="2, 5")
		self.assertEqual(sample_api.send_display_monitoring_reminders(), 1)
		self.assertEqual(frappe.db.get_value("Display Placement Slip", slip, "last_reminder_interval_months"), 2)
		self.assertEqual(sample_api.send_display_monitoring_reminders(), 0)  # once per interval

	# -- the two channels --------------------------------------------------------------------------

	def test_both_channels_by_default(self):
		slip = self._slip()
		self._only(slip)
		self.assertEqual(sample_api.send_display_monitoring_reminders(), 1)
		self.assertTrue(frappe.db.exists("WhatsApp Message", {"related_type": "Display Placement Slip", "related_reference": slip}))
		self.assertEqual(len(self.mails), 1)
		mail = self.mails[0]
		self.assertEqual(mail["recipients"], ["dealer@display.test"])
		self.assertIn(escape(display_monitoring.status_link(slip, 3)), mail["message"])

	def test_email_can_be_switched_off(self):
		slip = self._slip()
		self._only(slip)
		self._set(email=0, whatsapp=1)
		sample_api.send_display_monitoring_reminders()
		self.assertEqual(self.mails, [])
		self.assertTrue(frappe.db.exists("WhatsApp Message", {"related_reference": slip}))

	def test_whatsapp_can_be_switched_off(self):
		slip = self._slip()
		self._only(slip)
		self._set(email=1, whatsapp=0)
		sample_api.send_display_monitoring_reminders()
		self.assertEqual(len(self.mails), 1)
		self.assertFalse(frappe.db.exists("WhatsApp Message", {"related_reference": slip}))

	def test_both_off_sends_nothing_and_marks_nothing(self):
		slip = self._slip()
		self._only(slip)
		self._set(email=0, whatsapp=0)
		self.assertEqual(sample_api.send_display_monitoring_reminders(), 0)
		self.assertFalse(frappe.db.get_value("Display Placement Slip", slip, "last_reminder_sent"))

	def test_a_dealer_with_no_email_still_gets_the_whatsapp_reminder(self):
		slip = self._slip()
		self._only(slip)
		frappe.db.set_value("Customer", self.dealer, "custom_email", None)
		try:
			self.assertEqual(sample_api.send_display_monitoring_reminders(), 1)
		finally:
			frappe.db.set_value("Customer", self.dealer, "custom_email", "dealer@display.test")
		self.assertEqual(self.mails, [])

	def test_a_mail_that_cannot_be_queued_does_not_stop_the_job(self):
		slip = self._slip()
		self._only(slip)
		with patch.object(frappe, "sendmail", side_effect=frappe.ValidationError("bad address")):
			self.assertEqual(sample_api.send_display_monitoring_reminders(), 1)
		self.assertEqual(frappe.db.get_value("Display Placement Slip", slip, "last_reminder_interval_months"), 3)

	# -- answering by e-mail -----------------------------------------------------------------------

	def _reminded(self):
		slip = self._slip()
		self._only(slip)
		sample_api.send_display_monitoring_reminders()
		return slip, frappe.db.get_value("Display Placement Slip", slip, "last_reminder_interval_months")

	def test_opening_the_link_records_nothing(self):
		slip, interval = self._reminded()
		sig = display_monitoring._sign(slip, interval)
		frappe.set_user("Guest")
		display_monitoring.display_status_page(slip, interval, sig)
		self.assertEqual(self._responses(slip), [])  # a mail scanner opening the link must not answer for the dealer
		self.assertEqual(frappe.local.response.get("http_status_code"), 200)
		self.assertIn("Still displayed", frappe.local.message)

	def test_pressing_a_button_records_the_answer_once(self):
		slip, interval = self._reminded()
		sig = display_monitoring._sign(slip, interval)
		frappe.set_user("Guest")
		display_monitoring.submit_display_status(slip, interval, sig, "removed")
		self.assertEqual(self._responses(slip), [{"response": "Removed", "responded_via": "Email", "action": "Pullback"}])
		self.assertEqual(frappe.db.get_value("Display Placement Slip", slip, "status"), "Removed")
		display_monitoring.submit_display_status(slip, interval, sig, "still_displayed")
		self.assertEqual(len(self._responses(slip)), 1)

	def test_a_wrong_signature_or_an_old_link_records_nothing(self):
		slip, interval = self._reminded()
		frappe.set_user("Guest")
		display_monitoring.submit_display_status(slip, interval, "0" * 40, "removed")
		self.assertEqual(self._responses(slip), [])
		other = display_monitoring._sign(slip, interval + 3)  # signed for a later reminder, not this one
		display_monitoring.submit_display_status(slip, interval, other, "removed")
		self.assertEqual(self._responses(slip), [])
		# the next reminder replaces the link
		frappe.db.set_value("Display Placement Slip", slip, "last_reminder_interval_months", interval + 3)
		display_monitoring.submit_display_status(slip, interval, display_monitoring._sign(slip, interval), "removed")
		self.assertEqual(self._responses(slip), [])

	def test_an_answer_that_is_not_one_of_the_three_records_nothing(self):
		slip, interval = self._reminded()
		display_monitoring.submit_display_status(slip, interval, display_monitoring._sign(slip, interval), "delete everything")
		self.assertEqual(self._responses(slip), [])

	# -- answering on WhatsApp -------------------------------------------------------------------------

	def test_a_whatsapp_reply_of_the_words_is_the_answer(self):
		for text, expected in (
			("REMOVED", "Removed"),
			("Still displayed", "Still Displayed"),
			("LOOSE/NOT SHOWN", "Loose Not Shown"),
			("Loose / not shown", "Loose Not Shown"),
		):
			slip, _interval = self._reminded()
			with patch.object(comms_api, "_dispatch_auto_reply") as reply:
				self.assertTrue(display_monitoring.handle_whatsapp_reply(self.dealer, text), text)
			self.assertEqual(self._responses(slip)[0]["response"], expected)
			self.assertEqual(self._responses(slip)[0]["responded_via"], "WhatsApp")
			self.assertIn("Thank you", reply.call_args.args[1])

	def test_other_messages_are_left_alone(self):
		slip, _interval = self._reminded()
		for text in ("I removed the old one and want 20 boxes of CRM-20", "hello", "price of DISPLAY-MON-ITEM?", ""):
			self.assertFalse(display_monitoring.handle_whatsapp_reply(self.dealer, text), text)
		self.assertEqual(self._responses(slip), [])

	def test_a_word_with_nothing_asked_is_left_alone(self):
		slip = self._slip(age_months=0)  # no reminder sent
		self._only(slip)
		self.assertFalse(display_monitoring.handle_whatsapp_reply(self.dealer, "REMOVED"))
		self.assertEqual(self._responses(slip), [])

	def test_with_several_displays_waiting_the_latest_reminder_takes_the_answer(self):
		older, _i = self._reminded()
		frappe.db.set_value("Display Placement Slip", older, "last_reminder_sent", add_days(today(), -5))
		newer = self._slip()
		sample_api.send_display_monitoring_reminders()
		with patch.object(comms_api, "_dispatch_auto_reply") as reply:
			display_monitoring.handle_whatsapp_reply(self.dealer, "removed")
		self.assertEqual(len(self._responses(newer)), 1)
		self.assertEqual(self._responses(older), [])
		self.assertIn("1 more", reply.call_args.args[1])

	def test_the_inbound_message_path_hands_the_answer_to_this_before_anything_else(self):
		slip, _interval = self._reminded()
		with patch.object(comms_api, "_dispatch_auto_reply"), patch.object(comms_api, "classify_message") as classify:
			comms_api._maybe_auto_reply(self.dealer, "removed")
		classify.assert_not_called()
		self.assertEqual(self._responses(slip)[0]["response"], "Removed")

	# -- the photo -----------------------------------------------------------------------------------------

	def test_a_photo_can_be_added_to_a_slip(self):
		slip = self._slip(age_months=0)
		frappe.local.request = SimpleNamespace(files={"file": _FakeUpload()}, host="localhost", headers={})
		result = sample_api.attach_placement_photo(slip)
		self.assertTrue(result["photo"].startswith("/files/"))
		self.assertEqual(frappe.db.get_value("Display Placement Slip", slip, "photo"), result["photo"])

	def test_only_a_picture_under_the_limit_is_accepted(self):
		slip = self._slip(age_months=0)
		not_a_picture = _FakeUpload(content=b"%PDF-1.4 this is a document, not a picture")
		for upload in (not_a_picture, _FakeUpload(content=b""), _FakeUpload(content=b"x" * (sample_api.MAX_PHOTO_BYTES + 1))):
			frappe.local.request = SimpleNamespace(files={"file": upload}, host="localhost", headers={})
			with self.assertRaises(frappe.ValidationError):
				sample_api.attach_placement_photo(slip)
		frappe.local.request = SimpleNamespace(files={}, host="localhost", headers={})
		with self.assertRaises(frappe.ValidationError):
			sample_api.attach_placement_photo(slip)
		self.assertFalse(frappe.db.get_value("Display Placement Slip", slip, "photo"))
