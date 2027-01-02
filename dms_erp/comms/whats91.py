"""Real WhatsApp delivery, currently for exactly two things: the dealer-portal
OTP (`send_otp_template`, a Meta-channel Authentication *template* send via
https://graph.whats91.com/api/v2/send) and the availability/price auto-reply
(`send_text_message`, a plain free-form *session* message via whats91's
separate https://graph.whats91.com/api/v2/chat endpoint -- template and
free-form text are different whats91 endpoints, not a flag on one call).
Everything else in comms.flow_api's much larger WhatsApp bot (order status,
dues, quotations, etc.) still only ever calls comms.api._send_message, which
stays log-only -- this module is not a general messaging transport for that
engine, only for these two specific, deliberately-chosen paths. comms.api.
_send_message/webhook_* stay the audit-log system of record for every
WhatsApp message (per that module's own docstring) regardless of whether
something here actually delivers it -- this module is called *in addition to*
that log write, not instead of it.

Deliberately independent of the erpnext_enhancements app's own (more general)
whats91 integration and its WhatsApp Settings doctype -- dms_erp must keep
working on any site whether or not that app happens to be installed, so its own
credentials live in site_config.json instead:

  dms_erp_whats91_auth_token   -- the whats91 Meta-channel auth token, shared by
                                   both send_otp_template and send_text_message
  dms_erp_whats91_otp_template -- the Meta-approved Authentication template name
                                   (single {{1}} variable: the OTP code);
                                   send_text_message needs no template name,
                                   since a free-form session message isn't one

Missing config -> both send functions log a warning and return False; neither
ever raises, since their respective callers' own responses must not change
shape just because WhatsApp delivery isn't set up on a given site yet.

`receive_webhook` is the inbound counterpart (https://developers.whats91.com/
webhooks/examples): whats91's own event envelope --
`{"event": ..., "data": {...}}` -- and its own auth (a header token, set on
whats91's dashboard against a webhook pointed at this function), neither of
which match comms.api.webhook_inbound_message's generic contract (a flat
`{secret, phone, text}` body). This translates one into the other rather than
teaching the generic endpoint whats91-specific shapes; point whats91's
dashboard "Endpoint URL" at THIS function
(dms_erp.comms.whats91.receive_webhook), not the generic one. Config:

  dms_erp_whats91_webhook_token  -- must match whats91's dashboard
                                     "Verification Token" field exactly
  dms_erp_whats91_webhook_header -- optional, defaults to
                                     "X-Whats91-Webhook-Token" (whats91's own
                                     default "Verification Header Name") --
                                     only set this if you changed that field
                                     on whats91's side too
  dms_erp_whatsapp_webhook_secret -- the same one webhook_inbound_message
                                      already uses; this module supplies it
                                      internally when calling that function,
                                      it's never exposed to whats91 itself

Every call to `receive_webhook` -- rejected, malformed, or successful -- is
recorded in the "Whats91 Webhook Log" doctype (Comms module, visible in the
desk at /app/whats91-webhook-log) with the raw request body, so "was this
call even received" is answerable directly from that list without needing
to reason about dealer resolution, LLM classification, or site routing at
all -- those are all downstream of, and irrelevant to, whether whats91's
delivery reached this endpoint in the first place.
"""

import frappe
import requests

from dms_erp.phone_utils import clean_indian_mobile

WHATS91_SEND_URL = "https://graph.whats91.com/api/v2/send"
WHATS91_CHAT_URL = "https://graph.whats91.com/api/v2/chat"
_REQUEST_TIMEOUT_SECONDS = 30
WHATS91_WEBHOOK_HEADER_DEFAULT = "X-Whats91-Webhook-Token"


def _is_send_successful(response) -> bool:
	"""whats91 returns the literal word "success" in every response body,
	failures included ({"success": false, ...}) -- the flag has to be read from
	parsed JSON, a substring match on the raw text would treat every error as
	a successful send."""
	if response.status_code != 200:
		return False

	try:
		data = response.json()
	except ValueError:
		return False

	if isinstance(data, list):
		data = data[0] if data else {}
	if not isinstance(data, dict):
		return False

	if "success" in data:
		return bool(data["success"])
	if data.get("error"):
		return False
	if data.get("messages"):
		return True

	return data.get("status") in ("success", "accepted") or data.get("result") == "success"


def send_otp_template(phone: str, otp_code: str) -> bool:
	"""Sends the approved Authentication template with `otp_code` as its one
	body variable and as the Copy Code button's payload. Returns False (never
	raises) on any failure -- missing config, an invalid phone, a network error,
	or whats91 reporting the send itself failed -- so a WhatsApp outage never
	breaks request_otp's own response."""
	auth_token = frappe.conf.get("dms_erp_whats91_auth_token")
	template_name = frappe.conf.get("dms_erp_whats91_otp_template")
	if not auth_token or not template_name:
		frappe.logger().warning(
			"whats91 not configured (dms_erp_whats91_auth_token / dms_erp_whats91_otp_template) "
			"-- dealer OTP was not sent over WhatsApp."
		)
		return False

	clean_phone = clean_indian_mobile(phone)
	if not clean_phone:
		frappe.logger().error(f"whats91 OTP send skipped -- invalid phone number: {phone!r}")
		return False

	payload = {
		"authToken": auth_token,
		"receiverId": f"91{clean_phone}",
		"templateName": template_name,
		"parameters": [otp_code],
		"buttonParameters": [otp_code],
	}

	try:
		response = requests.post(
			WHATS91_SEND_URL, json=payload, headers={"Content-Type": "application/json"}, timeout=_REQUEST_TIMEOUT_SECONDS
		)
	except requests.RequestException as e:
		frappe.logger().error(f"whats91 OTP send failed (request error): {e}")
		return False

	if not _is_send_successful(response):
		frappe.logger().error(f"whats91 OTP send failed: HTTP {response.status_code} | {response.text[:500]}")
		return False

	frappe.logger().info(f"whats91 OTP template '{template_name}' sent to {clean_phone}")
	return True


def send_text_message(phone: str, text: str) -> bool:
	"""Sends a plain free-form WhatsApp session message -- the reply half of the
	availability/price auto-reply (comms.api._maybe_auto_reply), which always
	fires as an immediate response to that same dealer's own just-received
	inbound message, so it's always inside WhatsApp's free-form customer-service
	session window (no approved template required, unlike send_otp_template's
	Authentication template -- a business-initiated message outside that window
	would need one, but this never is one). Same never-raises contract as
	send_otp_template: missing config, a bad phone, a network error, or whats91
	reporting failure are all logged and return False, never raised -- a WhatsApp
	outage must never break the webhook that triggered this.

	Not a general-purpose send -- comms.flow_api's much larger bot engine still
	only ever calls comms.api._send_message (log-only); see this module's own
	docstring for why only this one path gets a real send."""
	auth_token = frappe.conf.get("dms_erp_whats91_auth_token")
	if not auth_token:
		frappe.logger().warning("whats91 not configured (dms_erp_whats91_auth_token) -- text message was not sent.")
		return False

	clean_phone = clean_indian_mobile(phone)
	if not clean_phone:
		frappe.logger().error(f"whats91 text send skipped -- invalid phone number: {phone!r}")
		return False

	payload = {"authToken": auth_token, "receiverId": f"91{clean_phone}", "messageText": text}

	try:
		response = requests.post(
			WHATS91_CHAT_URL, json=payload, headers={"Content-Type": "application/json"}, timeout=_REQUEST_TIMEOUT_SECONDS
		)
	except requests.RequestException as e:
		frappe.logger().error(f"whats91 text send failed (request error): {e}")
		return False

	if not _is_send_successful(response):
		frappe.logger().error(f"whats91 text send failed: HTTP {response.status_code} | {response.text[:500]}")
		return False

	frappe.logger().info(f"whats91 text message sent to {clean_phone}")
	return True


def _verify_whats91_webhook_token(received_token: str | None):
	"""whats91 authenticates its own webhook deliveries with a request header (its
	dashboard's "Verification Token" + "Verification Header Name" fields) -- a
	different mechanism from comms.api's generic webhook_*'s body-level `secret`
	param, so it gets its own site_config key rather than overloading that one for
	two different checks against two different callers.

	Takes the already-extracted header value rather than reaching into
	frappe.local.request itself, so it's directly unit-testable with a plain string
	-- same pattern auth.middleware._enforce_dealer_scope uses for the same reason."""
	configured = frappe.conf.get("dms_erp_whats91_webhook_token")
	if not configured:
		frappe.throw("dms_erp_whats91_webhook_token is not configured in site_config.json.")
	if not received_token or received_token != configured:
		frappe.throw("Invalid whats91 webhook token.", frappe.PermissionError)


def _log_webhook_attempt(event, data, raw_body):
	"""Best-effort, unconditional record of every call this endpoint receives --
	deliberately separate from whether the call succeeds, so a wrong token, a
	malformed payload, or a bug three layers deep are all just as visible here as
	a clean success. Never allowed to affect the real webhook's own outcome (see
	_finish_webhook_log) -- a logging bug must never turn a legitimate whats91
	delivery into a failure, and must never mask a real rejection either."""
	try:
		log = frappe.get_doc(
			{
				"doctype": "Whats91 Webhook Log",
				"event": event,
				"phone": (data or {}).get("from"),
				"raw_body": raw_body,
			}
		)
		log.insert(ignore_permissions=True)
		return log
	except Exception:
		return None


def _finish_webhook_log(log, outcome: str, error: str | None = None):
	if not log:
		return
	try:
		log.db_set("outcome", outcome, update_modified=False)
		if error:
			log.db_set("error", error[:140], update_modified=False)
	except Exception:
		pass


@frappe.whitelist(allow_guest=True, methods=["POST"])
def receive_webhook(event: str | None = None, data: dict | None = None, **kwargs):
	"""whats91's own webhook delivery -- see this module's docstring for the event
	envelope and why this exists separately from comms.api.webhook_inbound_message.

	Acknowledges (200) any event this doesn't act on, rather than throwing --
	whats91 retries failed deliveries (see its dashboard's own "Retry failed
	deliveries" setting), and there's no reason to make it retry forever for an
	event we deliberately don't act on yet. Right now that's everything except
	`message.inbound.text`: the message.status.* delivery-receipt events have
	nothing to reconcile against, because dms_erp doesn't yet record whats91's own
	messageId anywhere when it logs an outbound message (comms.api._send_message
	never actually calls whats91 for a general message, only send_otp_template
	does, and only for the OTP template) -- wiring status receipts up is a
	follow-on once outbound sending for general messages exists.

	Sets frappe.response["success"] directly rather than just returning a value --
	Frappe wraps a whitelisted method's return value under a "message" key
	(`{"message": {"success": true}}`), but whats91's own examples show it checking
	for a literal top-level `success` boolean (its error samples are shaped
	`{"success": false, "message": "...", ...}`), so the wrapped shape alone reads
	as a failure to whats91 even though the call succeeded.

	Every call is recorded in "Whats91 Webhook Log" (see that doctype and
	_log_webhook_attempt) regardless of outcome -- built after repeated confusion
	in production over whether whats91's deliveries were even reaching this site
	at all, independent of anything downstream (dealer resolution, site/routing
	mixups, permissions) that might otherwise hide a real inbound message."""
	raw_body = None
	if frappe.local.request is not None:
		try:
			raw_body = frappe.local.request.get_data(as_text=True)
		except Exception:
			raw_body = None

	data = data or {}
	log = _log_webhook_attempt(event, data, raw_body)

	try:
		header_name = frappe.conf.get("dms_erp_whats91_webhook_header") or WHATS91_WEBHOOK_HEADER_DEFAULT
		received_token = frappe.local.request.headers.get(header_name) if frappe.local.request else None
		_verify_whats91_webhook_token(received_token)

		if event == "message.inbound.text":
			phone = data.get("from")
			# whats91's own published docs show `data.text` as a plain string
			# (https://developers.whats91.com/webhooks/samples), but whats91
			# support itself confirmed a real delivery on this account actually
			# nests it as `data.text.body` (their own WhatsApp message id,
			# too, landed at `data.id`, not the documented `data.messageId`) --
			# closer to Meta Cloud API's own raw webhook shape than whats91's
			# documented normalized one. Accepting either shape rather than
			# trusting the docs over a confirmed real payload.
			raw_text = data.get("text")
			text = raw_text.get("body") if isinstance(raw_text, dict) else raw_text
			if not phone or not text:
				frappe.throw("Malformed message.inbound.text payload -- missing 'from' or 'text'.", frappe.ValidationError)

			from dms_erp.comms.api import webhook_inbound_message

			webhook_inbound_message(
				secret=frappe.conf.get("dms_erp_whatsapp_webhook_secret"),
				phone=phone,
				text=text,
				sent_at=data.get("timestamp"),
			)
	except Exception as e:
		_finish_webhook_log(log, "Error", str(e))
		raise

	_finish_webhook_log(log, "Success")
	frappe.local.response["success"] = True
	return {"success": True}
