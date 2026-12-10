import re
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils.password import update_password

from dms_erp.auth import api, staff_otp

USER = "otp.staff@test.example"
PASSWORD = "Otp-Test-Pass-91!"


class TestStaffLoginOtp(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("User", USER):
			user = frappe.get_doc({"doctype": "User", "email": USER, "first_name": "Otp", "send_welcome_email": 0})
			user.insert(ignore_permissions=True)
			user.add_roles("DMS Sales")
		update_password(USER, PASSWORD)

	def setUp(self):
		frappe.cache.delete_value("dms_login_otp_sent:" + USER)
		self.mails = []
		mail = patch.object(frappe, "sendmail", lambda **kwargs: self.mails.append(kwargs))
		required = patch.object(staff_otp, "is_required", lambda user: True)
		for p in (mail, required):
			p.start()
			self.addCleanup(p.stop)

	def _code(self):
		return re.search(r"<b>(\d{6})</b>", self.mails[-1]["message"]).group(1)

	def test_password_alone_gives_no_tokens_and_the_code_does(self):
		first = api.login(USER, PASSWORD, "device-1")
		self.assertTrue(first["otpRequired"])
		self.assertNotIn("access_token", first)
		done = api.verify_login_otp(first["challenge"], self._code(), "device-1")
		self.assertIn("access_token", done)
		# A used code cannot be used again.
		self.assertRaises(frappe.AuthenticationError, api.verify_login_otp, first["challenge"], self._code(), "device-1")

	def test_the_code_works_only_on_the_device_that_gave_the_password(self):
		first = api.login(USER, PASSWORD, "device-1")
		self.assertRaises(frappe.AuthenticationError, api.verify_login_otp, first["challenge"], self._code(), "device-2")

	def test_too_many_wrong_codes_end_the_sign_in(self):
		first = api.login(USER, PASSWORD, "device-1")
		code = self._code()
		wrong = "000000" if code != "000000" else "111111"
		with patch.object(staff_otp, "get_login_attempt_tracker"):
			for _try in range(staff_otp.MAX_ATTEMPTS):
				self.assertRaises(frappe.AuthenticationError, api.verify_login_otp, first["challenge"], wrong, "device-1")
			# Even the right code is refused now.
			self.assertRaises(frappe.AuthenticationError, api.verify_login_otp, first["challenge"], code, "device-1")

	def test_a_new_code_has_to_wait(self):
		first = api.login(USER, PASSWORD, "device-1")
		self.assertRaises(frappe.ValidationError, api.resend_login_otp, first["challenge"], "device-1")
