from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.auth import dealer_api
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer

TEST_PHONE = "9900011122"


class TestDealerAuthApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		cls.dealer = make_dealer("OTP Test Dealer")
		# custom_phone is stored normalized (see phone_utils.clean_indian_mobile /
		# sales.dealer_api._clean_phone_or_throw) -- bare 10 digits, exactly as
		# create_dealer/update_dealer would actually store it.
		frappe.db.set_value("Customer", cls.dealer, "custom_phone", TEST_PHONE)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Dealer Login OTP", {"dealer": self.dealer})
		frappe.db.delete("WhatsApp Message", {"dealer": self.dealer})
		user = frappe.db.get_value("User", {"custom_dealer": self.dealer}, "name")
		if user:
			frappe.delete_doc("User", user, force=True, ignore_permissions=True)

	def setUp(self):
		# The code is read from the WhatsApp send itself, as a dealer reads it off their phone: the audit log
		# keeps a note that a code was sent but never the code (every staff user can read that log).
		self.sent_codes = []
		sender = patch.object(dealer_api, "send_otp_template", side_effect=lambda phone, code: self.sent_codes.append(code))
		sender.start()
		self.addCleanup(sender.stop)

	def _latest_otp_code(self) -> str:
		return self.sent_codes[-1]

	def test_the_audit_log_never_carries_the_code(self):
		dealer_api.request_otp(phone=TEST_PHONE)
		code = self._latest_otp_code()
		text = frappe.db.get_value("WhatsApp Message", {"dealer": self.dealer}, "text", order_by="creation desc")
		self.assertTrue(text)  # a note that a code was sent is still kept
		self.assertNotIn(code, text)

	def test_request_otp_creates_otp_and_sends_whatsapp_message(self):
		result = dealer_api.request_otp(phone=TEST_PHONE)
		self.assertEqual(result, {"success": True})
		self.assertTrue(frappe.db.exists("Dealer Login OTP", {"dealer": self.dealer}))
		self.assertTrue(frappe.db.exists("WhatsApp Message", {"dealer": self.dealer, "direction": "Outbound"}))

	def test_request_otp_for_unregistered_phone_says_so_and_sends_nothing(self):
		# counted before/after: other modules' tests can leave WhatsApp Messages behind
		otps, messages = frappe.db.count("Dealer Login OTP"), frappe.db.count("WhatsApp Message")
		with self.assertRaisesRegex(frappe.DoesNotExistError, "isn't registered"):
			dealer_api.request_otp(phone="9999999999")
		self.assertEqual(frappe.db.count("Dealer Login OTP"), otps)
		self.assertEqual(frappe.db.count("WhatsApp Message"), messages)

	def test_request_otp_for_malformed_phone_says_not_registered_and_sends_nothing(self):
		# Compared with before the call, not with zero: a site that has had real logins already holds rows.
		before = frappe.db.count("Dealer Login OTP")
		with self.assertRaises(frappe.DoesNotExistError):
			dealer_api.request_otp(phone="not-a-phone-number")
		self.assertEqual(frappe.db.count("Dealer Login OTP"), before)

	def test_request_otp_matches_the_dealer_regardless_of_how_the_phone_is_formatted(self):
		# The exact bug this normalization fixes: a phone typed with a +91 prefix
		# and spaces must still resolve to the same dealer whose custom_phone is
		# stored as bare digits.
		for variant in ("+91 99000 11122", "0" + TEST_PHONE, "91" + TEST_PHONE, TEST_PHONE):
			frappe.db.delete("Dealer Login OTP", {"dealer": self.dealer})
			frappe.db.delete("WhatsApp Message", {"dealer": self.dealer})
			dealer_api.request_otp(phone=variant)
			self.assertTrue(
				frappe.db.exists("Dealer Login OTP", {"dealer": self.dealer}),
				f"phone variant {variant!r} did not resolve to the dealer",
			)

	def test_request_otp_respects_the_resend_cooldown(self):
		dealer_api.request_otp(phone=TEST_PHONE)
		dealer_api.request_otp(phone=TEST_PHONE)
		self.assertEqual(frappe.db.count("Dealer Login OTP", {"dealer": self.dealer}), 1)
		self.assertEqual(frappe.db.count("WhatsApp Message", {"dealer": self.dealer}), 1)

	def test_verify_otp_success_creates_portal_user_and_issues_tokens(self):
		dealer_api.request_otp(phone=TEST_PHONE)
		code = self._latest_otp_code()

		tokens = dealer_api.verify_otp(phone=TEST_PHONE, otp=code, device_id="dev-1")
		self.assertTrue(tokens["access_token"])
		self.assertTrue(tokens["refresh_token"])
		self.assertEqual(tokens["user"]["dealer"], self.dealer)
		self.assertIn("DMS Dealer", tokens["user"]["roles"])

		user = frappe.db.get_value("User", {"custom_dealer": self.dealer}, "name")
		self.assertIsNotNone(user)
		self.assertIsNotNone(frappe.db.get_value("Dealer Login OTP", {"dealer": self.dealer}, "consumed_at"))

	def test_verify_otp_reuses_the_same_portal_user_on_a_second_login(self):
		dealer_api.request_otp(phone=TEST_PHONE)
		first_tokens = dealer_api.verify_otp(phone=TEST_PHONE, otp=self._latest_otp_code(), device_id="dev-1")

		dealer_api.request_otp(phone=TEST_PHONE)
		second_tokens = dealer_api.verify_otp(phone=TEST_PHONE, otp=self._latest_otp_code(), device_id="dev-2")

		self.assertEqual(first_tokens["user"]["name"], second_tokens["user"]["name"])
		self.assertEqual(frappe.db.count("User", {"custom_dealer": self.dealer}), 1)

	def test_verify_otp_wrong_code_raises_generic_error_and_counts_the_attempt(self):
		dealer_api.request_otp(phone=TEST_PHONE)

		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.verify_otp(phone=TEST_PHONE, otp="000000", device_id="dev-1")

		otp_name = frappe.db.get_value("Dealer Login OTP", {"dealer": self.dealer}, "name")
		self.assertEqual(frappe.db.get_value("Dealer Login OTP", otp_name, "attempts"), 1)

	def test_verify_otp_locks_out_after_max_attempts(self):
		dealer_api.request_otp(phone=TEST_PHONE)

		for _ in range(dealer_api.MAX_OTP_ATTEMPTS):
			with self.assertRaises(frappe.AuthenticationError):
				dealer_api.verify_otp(phone=TEST_PHONE, otp="000000", device_id="dev-1")

		code = self._latest_otp_code()
		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.verify_otp(phone=TEST_PHONE, otp=code, device_id="dev-1")

	def test_verify_otp_for_unknown_phone_raises_the_same_generic_error(self):
		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.verify_otp(phone="+910000000000", otp="123456", device_id="dev-1")

	def test_verify_otp_expired_code_raises(self):
		dealer_api.request_otp(phone=TEST_PHONE)
		otp_name = frappe.db.get_value("Dealer Login OTP", {"dealer": self.dealer}, "name")
		frappe.db.set_value("Dealer Login OTP", otp_name, "expires_at", frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-1))

		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.verify_otp(phone=TEST_PHONE, otp=self._latest_otp_code(), device_id="dev-1")

	def test_verify_otp_cannot_reuse_an_already_consumed_code(self):
		dealer_api.request_otp(phone=TEST_PHONE)
		code = self._latest_otp_code()
		dealer_api.verify_otp(phone=TEST_PHONE, otp=code, device_id="dev-1")

		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.verify_otp(phone=TEST_PHONE, otp=code, device_id="dev-2")


class TestDealerPasswordAuthApi(FrappeTestCase):
	"""login_with_password / set_my_password -- the second way in, once a dealer
	has both an email on file and a password set. See auth.dealer_api's own module
	docstring for why this exists alongside OTP rather than instead of it."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		cls.dealer = make_dealer("Password Auth Test Dealer")
		frappe.db.set_value("Customer", cls.dealer, "custom_email", "pwtest@pacific.example")

	def tearDown(self):
		frappe.set_user("Administrator")
		user = frappe.db.get_value("User", {"custom_dealer": self.dealer}, "name")
		if user:
			frappe.delete_doc("User", user, force=True, ignore_permissions=True)

	def _sign_in_as_dealer(self) -> str:
		user = dealer_api._dealer_portal_user(self.dealer)
		frappe.set_user(user)
		return user

	def test_set_my_password_then_login_with_password_succeeds(self):
		self._sign_in_as_dealer()
		dealer_api.set_my_password(password="SuperSecret123")
		frappe.set_user("Guest")

		tokens = dealer_api.login_with_password(email="pwtest@pacific.example", password="SuperSecret123", device_id="dev-1")
		self.assertTrue(tokens["access_token"])
		self.assertEqual(tokens["user"]["dealer"], self.dealer)

	def test_login_with_password_wrong_password_raises_generic_error(self):
		self._sign_in_as_dealer()
		dealer_api.set_my_password(password="SuperSecret123")
		frappe.set_user("Guest")

		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.login_with_password(email="pwtest@pacific.example", password="WrongPassword1", device_id="dev-1")

	def test_login_with_password_for_unregistered_email_raises_the_same_generic_error(self):
		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.login_with_password(email="nobody@pacific.example", password="whatever123", device_id="dev-1")

	def test_login_with_password_before_any_password_is_ever_set_raises_the_same_generic_error(self):
		# Email is on file, but no portal user exists yet (never logged in via OTP,
		# never called set_my_password) -- must not leak that distinction either.
		with self.assertRaises(frappe.AuthenticationError):
			dealer_api.login_with_password(email="pwtest@pacific.example", password="whatever123", device_id="dev-1")

	def test_set_my_password_requires_an_email_on_file_first(self):
		no_email_dealer = make_dealer("Password Auth No Email Test Dealer")
		user = dealer_api._dealer_portal_user(no_email_dealer)
		frappe.set_user(user)
		try:
			with self.assertRaises(frappe.ValidationError):
				dealer_api.set_my_password(password="SuperSecret123")
		finally:
			frappe.set_user("Administrator")
			frappe.delete_doc("User", user, force=True, ignore_permissions=True)

	def test_set_my_password_rejects_a_too_short_password(self):
		self._sign_in_as_dealer()
		with self.assertRaises(frappe.ValidationError):
			dealer_api.set_my_password(password="short")

	def test_set_my_password_rejects_a_non_dealer_account(self):
		frappe.set_user("Administrator")
		with self.assertRaises(frappe.PermissionError):
			dealer_api.set_my_password(password="SuperSecret123")

	def test_a_user_made_by_hand_for_the_dealers_software_is_not_the_portal_account(self):
		by_hand = frappe.get_doc(
			{
				"doctype": "User",
				"email": "dealer-software@example.com",
				"first_name": "Dealer Software",
				"send_welcome_email": 0,
				"custom_dealer": self.dealer,
				"roles": [{"role": "DMS Dealer"}],
			}
		).insert(ignore_permissions=True)
		try:
			self.assertIsNone(dealer_api._main_portal_user(self.dealer))
			portal = dealer_api._dealer_portal_user(self.dealer)
			self.assertNotEqual(portal, by_hand.name)
			self.assertEqual(dealer_api._main_portal_user(self.dealer), portal)
			frappe.delete_doc("User", portal, force=True, ignore_permissions=True)
		finally:
			frappe.delete_doc("User", by_hand.name, force=True, ignore_permissions=True)
