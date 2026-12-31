"""WhatsApp Settings' own status dashboard (see that doctype's .js) -- deliberately
separate from the doctype controller, same split warehouse.tally_settings uses for
Tally Sync Settings: the Single doctype itself holds the two toggles, this module
computes what the page shows about them."""

import frappe

from dms_erp.comms import api as comms_api

_LLM_PROVIDERS = ("anthropic", "gemini")


@frappe.whitelist()
def get_status() -> dict:
	"""Presence only, never values -- a Desk status page is not the place to echo
	back an auth token or API key, even to users who already have read access to
	site_config.json by other means. No role check beyond the Desk form's own
	doctype permissions (System Manager / DMS Management) -- same precedent as
	warehouse.tally_settings.recent_log/get_progress, which are also plain
	@frappe.whitelist() returning nothing sensitive."""
	provider = frappe.conf.get("dms_erp_llm_provider")
	llm_key_configured = bool(frappe.conf.get(f"dms_erp_{provider}_api_key")) if provider in _LLM_PROVIDERS else False
	return {
		"whats91_configured": bool(frappe.conf.get("dms_erp_whats91_auth_token")),
		"otp_template_configured": bool(frappe.conf.get("dms_erp_whats91_otp_template")),
		"webhook_secret_configured": bool(frappe.conf.get("dms_erp_whatsapp_webhook_secret")),
		"webhook_token_configured": bool(frappe.conf.get("dms_erp_whats91_webhook_token")),
		"llm_provider": provider,
		"llm_configured": llm_key_configured,
		"auto_reply_enabled": comms_api._whatsapp_auto_reply_send_enabled(),
		"price_reply_enabled": comms_api._whatsapp_price_reply_enabled(),
		"smart_alternatives_enabled": comms_api._whatsapp_smart_alternatives_enabled(),
		"smart_alt_min_matches": comms_api._smart_alt_min_matches(),
		"credit_heads_up_enabled": comms_api._whatsapp_credit_heads_up_enabled(),
		"credit_heads_up_show_outstanding_dues": comms_api._whatsapp_credit_heads_up_show_outstanding_dues(),
		"category_inquiry_enabled": comms_api._whatsapp_category_inquiry_enabled(),
		"reorder_nudge_enabled": comms_api._whatsapp_reorder_nudge_enabled(),
		"lead_time_routing_enabled": comms_api._whatsapp_lead_time_routing_enabled(),
		"discount_policy_explanation_enabled": comms_api._whatsapp_discount_policy_explanation_enabled(),
	}
