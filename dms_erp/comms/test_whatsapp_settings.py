import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.comms import whatsapp_settings

CONF_KEYS = (
	"dms_erp_whats91_auth_token",
	"dms_erp_whats91_otp_template",
	"dms_erp_whatsapp_webhook_secret",
	"dms_erp_whats91_webhook_token",
	"dms_erp_llm_provider",
	"dms_erp_anthropic_api_key",
	"dms_erp_gemini_api_key",
)


class TestWhatsAppSettingsStatus(FrappeTestCase):
	"""get_status() is presence-only (see its own docstring for why) -- these just
	confirm each boolean tracks its matching site_config key or toggle, not that
	any value is echoed back."""

	def tearDown(self):
		for key in CONF_KEYS:
			frappe.conf.pop(key, None)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled", 1)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alt_min_matches", 2)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_credit_heads_up_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_credit_heads_up_show_outstanding_dues", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_discount_policy_explanation_enabled", 0)

	def test_everything_unconfigured(self):
		status = whatsapp_settings.get_status()
		self.assertFalse(status["whats91_configured"])
		self.assertFalse(status["otp_template_configured"])
		self.assertFalse(status["webhook_secret_configured"])
		self.assertFalse(status["webhook_token_configured"])
		self.assertIsNone(status["llm_provider"])
		self.assertFalse(status["llm_configured"])

	def test_whats91_and_webhook_keys_configured(self):
		frappe.conf.dms_erp_whats91_auth_token = "tok"
		frappe.conf.dms_erp_whats91_otp_template = "tmpl"
		frappe.conf.dms_erp_whatsapp_webhook_secret = "sec"
		frappe.conf.dms_erp_whats91_webhook_token = "whtok"

		status = whatsapp_settings.get_status()

		self.assertTrue(status["whats91_configured"])
		self.assertTrue(status["otp_template_configured"])
		self.assertTrue(status["webhook_secret_configured"])
		self.assertTrue(status["webhook_token_configured"])

	def test_llm_provider_set_without_a_matching_key_is_not_configured(self):
		frappe.conf.dms_erp_llm_provider = "anthropic"

		status = whatsapp_settings.get_status()

		self.assertEqual(status["llm_provider"], "anthropic")
		self.assertFalse(status["llm_configured"])

	def test_llm_provider_and_key_both_set_is_configured(self):
		frappe.conf.dms_erp_llm_provider = "gemini"
		frappe.conf.dms_erp_gemini_api_key = "key"

		status = whatsapp_settings.get_status()

		self.assertTrue(status["llm_configured"])

	def test_unknown_provider_is_never_configured_even_with_a_key_set(self):
		# A key for a DIFFERENT provider sitting in site_config must not count.
		frappe.conf.dms_erp_llm_provider = "openai"
		frappe.conf.dms_erp_anthropic_api_key = "key"

		status = whatsapp_settings.get_status()

		self.assertFalse(status["llm_configured"])

	def test_reflects_the_two_toggles(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled", 0)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled", 1)

		status = whatsapp_settings.get_status()

		self.assertFalse(status["auto_reply_enabled"])
		self.assertTrue(status["price_reply_enabled"])

	def test_reflects_the_smart_alternatives_toggle_and_its_threshold(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled", 1)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_smart_alt_min_matches", 3)

		status = whatsapp_settings.get_status()

		self.assertTrue(status["smart_alternatives_enabled"])
		self.assertEqual(status["smart_alt_min_matches"], 3)

	def test_reflects_the_credit_heads_up_toggles(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_credit_heads_up_enabled", 1)
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_credit_heads_up_show_outstanding_dues", 1)

		status = whatsapp_settings.get_status()

		self.assertTrue(status["credit_heads_up_enabled"])
		self.assertTrue(status["credit_heads_up_show_outstanding_dues"])

	def test_reflects_the_category_inquiry_toggle(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled", 1)

		status = whatsapp_settings.get_status()

		self.assertTrue(status["category_inquiry_enabled"])

	def test_reflects_the_reorder_nudge_toggle(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled", 1)

		status = whatsapp_settings.get_status()

		self.assertTrue(status["reorder_nudge_enabled"])

	def test_reflects_the_lead_time_routing_toggle(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled", 1)

		status = whatsapp_settings.get_status()

		self.assertTrue(status["lead_time_routing_enabled"])

	def test_reflects_the_discount_policy_explanation_toggle(self):
		frappe.db.set_single_value("WhatsApp Settings", "whatsapp_discount_policy_explanation_enabled", 1)

		status = whatsapp_settings.get_status()

		self.assertTrue(status["discount_policy_explanation_enabled"])
