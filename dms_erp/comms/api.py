"""WhatsApp-based dealer interaction (BRD §5, and the dealer-facing half of §20).

The real WhatsApp Business API send/receive integration is middleware-side per the
BRD — this module is only the system of record: it logs the thread, lets staff
trigger an outbound send, and exposes a webhook contract for that (not-yet-built)
middleware to post inbound messages and real delivery receipts back. There's no fake
"Delivered after 1.2s" timeout here like the frontend's UI-only simulation — a real
Sent -> Delivered -> Read progression can only come from the actual transport layer.

WhatsApp Message is a genuine custom doctype. Frappe's own Communication doctype is
the nearest built-in and was considered, but its `status` vocabulary (Open/Closed/
Replied — thread-handling state) doesn't model WhatsApp's delivery-receipt states
(Sent/Delivered/Read/Failed), and "WhatsApp" isn't a stock `communication_medium`
option on a doctype shared by unrelated core features — extending it would mean
customizing a widely-used shared doctype rather than modeling Pacific's own,
differently-shaped lifecycle.

`_maybe_auto_reply` (run after every inbound message is logged) is the availability/
price auto-responder: comms.intent.classify_message turns the free text into an
intent + a raw item mention (LLM-based — see that module's own docstring for why not
a keyword dictionary), catalog.api.resolve_item_mention turns that mention into a
real Item (deterministic substring matching, not LLM), and the actual stock figure
is a plain warehouse.utils.total_stock_for_item DB read. Only when every one of those
resolves confidently does a reply go out and an Inquiry get logged (source
"WhatsApp") — anything else (LLM disabled/unsure, no matching item, item not in this
dealer's catalog or no longer sellable) is left inbound-unreplied for a human,
exactly as if this feature didn't exist. Wrapped in its own try/except in the
webhook so a bug or outage in the auto-reply path can never break logging the
inbound message itself, which is this module's actual contract.

This is the one exception to the "middleware-side, not-yet-built" framing above:
`_maybe_auto_reply` also calls comms.whats91.send_text_message for a real send,
since it always fires as an immediate reply to the dealer's own just-received
message (always inside WhatsApp's free-form session window). Every other reply
in this app -- `send_message`, and all of comms.flow_api's much larger bot --
still only ever writes the log row here, with nothing transmitted. A site can
turn that real send back off without touching any of the above (DMS Sales
Settings.whatsapp_auto_reply_send_enabled, on by default -- see
_whatsapp_auto_reply_send_enabled).
"""

import math
import re

import frappe
from frappe import _
from frappe.utils import (
	add_to_date,
	cint,
	get_datetime,
	get_system_timezone,
	getdate,
	now_datetime,
	today,
)

from dms_erp.comms.intent import (
	classify_affirmation,
	classify_invite_reply,
	classify_message,
)
from dms_erp.comms.utils import MESSAGE_TEMPLATES, verify_webhook_secret
from dms_erp.pagination import clamp
from dms_erp.phone_utils import dealer_for_phone

COMMS_WRITE_ROLES = {"DMS Sales", "DMS Management", "System Manager"}
AUTO_REPLY_INTENTS = {"availability_check", "price_check"}


def _parse_sent_at(sent_at):
	"""whats91 (and potentially other middleware) sends ISO 8601 timestamps with a
	"Z"/UTC offset ("2026-06-05T10:30:00.000Z") -- two separate problems, not one:
	(1) MariaDB's Datetime column rejects the raw string outright as a SQL error,
	not a graceful fallback, so any caller-supplied value always goes through
	Frappe's own flexible datetime parser first; (2) that parser preserves the
	timezone as an *aware* datetime, which MariaDB's Datetime column also rejects
	outright (a different SQL error) since the column stores naive values that,
	everywhere else in this app (now_datetime()), mean local system time, not UTC
	-- inserting a bare UTC value here would both fail the insert and, had it not,
	have silently misordered this dealer's inbound messages against their
	outbound ones by the system's UTC offset. So an aware result is converted to
	system-timezone wall-clock time and then stripped to naive to match. Falls
	back to "now" for a genuinely unparseable value rather than losing the whole
	inbound message over a timestamp that couldn't be made sense of -- same
	fail-soft-on-metadata philosophy as clean_indian_mobile/_is_send_successful
	elsewhere in this app."""
	if not sent_at:
		return now_datetime()
	try:
		parsed = get_datetime(sent_at)
	except Exception:
		return now_datetime()
	if parsed.tzinfo is not None:
		from zoneinfo import ZoneInfo

		parsed = parsed.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)
	return parsed


def _assert_can_manage_comms():
	if not set(frappe.get_roles(frappe.session.user)) & COMMS_WRITE_ROLES:
		frappe.throw(_("Only Sales or Management can manage WhatsApp messages."), frappe.PermissionError)


def _serialize(doc) -> dict:
	return {
		"id": doc.name,
		"dealerId": doc.dealer,
		"direction": doc.direction,
		"text": doc.text,
		"status": doc.status,
		"relatedType": doc.related_type,
		"relatedRef": doc.related_reference,
		"sentAt": doc.sent_at,
		"sentBy": doc.sent_by,
	}


def _message_filters(dealer: str) -> dict:
	return {"dealer": dealer}


def list_all_messages(dealer: str) -> list[dict]:
	"""Unpaginated — for internal callers (last_message, unreplied_inbound_count)
	that need the full thread, not a page of it. list_messages (the whitelisted
	endpoint) is the paginated one."""
	filters = _message_filters(dealer)
	names = frappe.get_all("WhatsApp Message", filters=filters, pluck="name", order_by="sent_at asc")
	return [_serialize(frappe.get_doc("WhatsApp Message", name)) for name in names]


@frappe.whitelist(methods=["GET"])
def list_messages(dealer: str, search: str | None = None, limit: int = 20, offset: int = 0):
	limit, offset = clamp(limit, offset)
	# WhatsApp Message's own name is a random hash (autoname: hash) — search matches
	# the message text itself instead, since that's what a user would search for.
	filters = _message_filters(dealer)
	if search:
		filters["text"] = ["like", f"%{search}%"]
	total = frappe.db.count("WhatsApp Message", filters=filters)
	names = frappe.get_all(
		"WhatsApp Message", filters=filters, pluck="name", order_by="sent_at asc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": [_serialize(frappe.get_doc("WhatsApp Message", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


_MESSAGE_FIELDS = ["name", "dealer", "direction", "text", "status", "related_type", "related_reference", "sent_at", "sent_by"]


def _serialize_row(row) -> dict:
	"""_serialize for a get_all/SQL row (no Document load): the same keys, so the staff app
	reads one shape whichever endpoint produced the message."""
	return {
		"id": row.name,
		"dealerId": row.dealer,
		"direction": row.direction,
		"text": row.text,
		"status": row.status,
		"relatedType": row.related_type,
		"relatedRef": row.related_reference,
		"sentAt": row.sent_at,
		"sentBy": row.sent_by,
	}


def _assert_staff():
	from dms_erp.auth.api import STAFF_ROLES

	if not set(frappe.get_roles(frappe.session.user)) & set(STAFF_ROLES):
		frappe.throw(_("Only staff can read dealer message threads."), frappe.PermissionError)


@frappe.whitelist(methods=["GET"])
def last_messages_by_dealer() -> list[dict]:
	"""The latest message of every dealer that has one, in one query. The staff app used to
	call list_messages once per dealer (about 395 requests) just to show a last-message line
	and an "unreplied" badge; both come from the last message alone -- a dealer is waiting
	on us exactly when their last message is Inbound -- so a dealer's full thread is only
	fetched (recent_messages) when someone opens it."""
	_assert_staff()
	rows = frappe.db.sql(
		"""
		select m.name, m.dealer, m.direction, m.text, m.status, m.related_type, m.related_reference,
			m.sent_at, m.sent_by
		from `tabWhatsApp Message` m
		join (select dealer, max(sent_at) as last_sent from `tabWhatsApp Message` group by dealer) x
			on x.dealer = m.dealer and x.last_sent = m.sent_at
		order by m.creation asc
		""",
		as_dict=True,
	)
	# Two messages can share the exact same timestamp; keep the one logged last.
	latest = {row.dealer: row for row in rows}
	return [_serialize_row(frappe._dict(row)) for row in latest.values()]


@frappe.whitelist(methods=["GET"])
def recent_messages(dealer: str, limit: int = 50) -> list[dict]:
	"""A dealer's latest `limit` messages, oldest first. list_messages pages from the oldest end,
	so for a dealer with more than a page of history it returned the first messages and never
	the recent ones the panels actually show."""
	_assert_staff()
	limit, _offset = clamp(limit, 0)
	rows = frappe.get_all(
		"WhatsApp Message",
		filters=_message_filters(dealer),
		fields=_MESSAGE_FIELDS,
		order_by="sent_at desc, creation desc",
		limit_page_length=limit,
	)
	return [_serialize_row(row) for row in reversed(rows)]


@frappe.whitelist(methods=["GET"])
def last_message(dealer: str):
	thread = list_all_messages(dealer)
	return thread[-1] if thread else None


@frappe.whitelist(methods=["GET"])
def unreplied_inbound_count(dealer: str) -> int:
	thread = list_all_messages(dealer)
	reversed_thread = list(reversed(thread))
	last_inbound_idx = next((i for i, m in enumerate(reversed_thread) if m["direction"] == "Inbound"), -1)
	if last_inbound_idx == -1:
		return 0
	tail = thread[len(thread) - last_inbound_idx:]
	replied = any(m["direction"] == "Outbound" for m in tail)
	return 0 if replied else 1


@frappe.whitelist(methods=["GET"])
def list_templates():
	return MESSAGE_TEMPLATES


def _send_message(
	dealer: str,
	text: str,
	related_type: str = "General",
	related_reference: str | None = None,
	sent_by: str | None = None,
	status: str = "Sent",
) -> dict:
	"""Unguarded core of send_message -- also called directly by auth.dealer_api's OTP
	delivery, which runs as Guest (no staff session, so _assert_can_manage_comms would
	reject it) and isn't sent "by" any staff user.

	`status` defaults to "Sent" for every existing caller (this is still just the
	audit-log write, per this module's own docstring, regardless of whether anything
	real was actually transmitted). Only _maybe_auto_reply passes a real outcome here
	(via comms.whats91.send_text_message's True/False), since it's the one caller
	that currently has a real send to report on at all."""
	doc = frappe.get_doc(
		{
			"doctype": "WhatsApp Message",
			"dealer": dealer,
			"direction": "Outbound",
			"text": text,
			"status": status,
			"related_type": related_type,
			"related_reference": related_reference,
			"sent_at": now_datetime(),
			"sent_by": sent_by,
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def send_message(dealer: str, text: str, related_type: str = "General", related_reference: str | None = None):
	_assert_can_manage_comms()
	return _send_message(dealer, text, related_type, related_reference, sent_by=frappe.session.user)


@frappe.whitelist(methods=["POST", "PUT"])
def mark_read(message: str):
	_assert_can_manage_comms()

	doc = frappe.get_doc("WhatsApp Message", message)
	doc.status = "Read"
	doc.save(ignore_permissions=True)
	return _serialize(doc)


def _log_inbound_message(
	dealer: str, text: str, related_type: str = "General", related_reference: str | None = None, sent_at=None
) -> dict:
	"""Unguarded core of webhook_inbound_message -- also called directly by
	comms.flow_api, whose Flow-driven callers authenticate as a real Frappe user via
	API key/secret rather than this module's own webhook secret, so they have no
	reason to go through webhook_inbound_message's secret check at all."""
	doc = frappe.get_doc(
		{
			"doctype": "WhatsApp Message",
			"dealer": dealer,
			"direction": "Inbound",
			"text": text,
			"status": "Delivered",  # arrived, not yet marked read by staff — see mark_read
			"related_type": related_type,
			"related_reference": related_reference,
			"sent_at": _parse_sent_at(sent_at),
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook_inbound_message(
	secret: str,
	dealer: str | None = None,
	phone: str | None = None,
	text: str = "",
	related_type: str = "General",
	related_reference: str | None = None,
	sent_at=None,
):
	"""Called by the WhatsApp middleware when a dealer sends a new message.

	Pass either `dealer` (a Customer id, if the caller already resolved it) or
	`phone` (the raw sender number WhatsApp/whats91/whatever flow tool handed it) —
	most callers only ever have the phone, since they have no visibility into this
	app's dealer records, so `phone` is resolved the same normalized way as OTP
	login (phone_utils.dealer_for_phone).

	A `phone` that doesn't resolve to a known dealer is silently ignored -- returns
	None, logs nothing, no Error Log entry. Not a caller error: the WhatsApp
	number this webhook sits behind isn't exclusive to dms_erp (confirmed live --
	the same test number was reused for another project's own testing), so a
	message from an unrecognized sender is routine, not exceptional, and used to
	mean every such message got written to the Whats91 Webhook Log as a failure
	and retried by whats91's own delivery-retry policy for no reason. Neither
	`dealer` nor `phone` given at all is still a caller/middleware bug (a
	malformed request, not a message from a stranger), so that still throws."""
	verify_webhook_secret(secret)

	if not dealer and not phone:
		frappe.throw(_("Either dealer or phone is required."), frappe.ValidationError)
	if not dealer:
		dealer = dealer_for_phone(phone)
	if not dealer:
		return None

	message = _log_inbound_message(dealer, text, related_type, related_reference, sent_at)
	try:
		_maybe_auto_reply(dealer, text)
	except Exception:
		# The auto-reply path is a bonus on top of this webhook's real contract
		# (logging the inbound message, already done above) -- a bug or an LLM/DB
		# error here must never surface as a webhook failure to the caller.
		frappe.log_error(title="WhatsApp auto-reply failed")
	return message


def _whatsapp_auto_reply_send_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_auto_reply_send_enabled defaults to on (Check,
	default "1"), but frappe.db.get_single_value doesn't apply a field's own schema
	default until the settings form has actually been saved once on this site -- it
	just returns None for a never-saved field, which cint() would wrongly read as
	off. Same trap already hit by Tally Sync's own on/off switches (see
	warehouse.tally_settings.DIRECTION_SWITCHES) -- an unset value here must read as
	"on", not "off"."""
	value = frappe.db.get_single_value("WhatsApp Settings", "whatsapp_auto_reply_send_enabled")
	return bool(cint(value)) if value not in (None, "") else True


def _whatsapp_price_reply_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_price_reply_enabled -- unlike the auto-reply send
	toggle above, this defaults OFF: comms.flow_api's own WhatsApp bot
	(get_item_info) has an explicit, dated client rule never to show a real price
	over WhatsApp (Oct 2026 -- price depends on order/delivery details that only
	exist once a quotation is prepared; deliberately overrides even
	Customer.custom_price_visible there). Turning this on is a per-site, opt-in
	departure from that policy for this one LLM-driven path specifically, not a
	reversal of it -- flow_api's own behavior is untouched either way. Because the
	default is off, a never-saved value reading as cint(None) == 0 is already
	correct -- no "unset means on" workaround needed here, unlike the toggle
	above."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_price_reply_enabled")))


def _whatsapp_smart_alternatives_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_smart_alternatives_enabled -- off by default,
	same reasoning as _whatsapp_price_reply_enabled above: this is a deliberate,
	per-site opt-in departure from "only ever suggest the one staff-curated Item
	Alternative link," not a replacement for it -- see catalog.api.
	_suggest_similar_items' own docstring for the attribute-matching it does once
	a site opts in."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_smart_alternatives_enabled")))


def _smart_alt_min_matches() -> int:
	"""WhatsApp Settings.whatsapp_smart_alt_min_matches -- how many shared
	attributes (series/size/finish/base colour) a catalog item must match before
	it's confident enough to suggest. Per-site configurable rather than a number
	picked once in code: a thinly-tagged catalog (fewer items with every
	attribute actually filled in) needs a looser bar than a richly-tagged one.
	Defaults to 2 when unset/invalid -- a never-saved Int field reads back as
	None, same trap _whatsapp_auto_reply_send_enabled's own docstring already
	documents for the Check fields on this same doctype."""
	value = frappe.db.get_single_value("WhatsApp Settings", "whatsapp_smart_alt_min_matches")
	return cint(value) if value not in (None, "") else 2


def _whatsapp_credit_heads_up_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_credit_heads_up_enabled -- off by default, same
	reasoning as the other opt-in toggles on this doctype: an earlier, friendlier
	explanation of an already-existing gate (sales.credit_limit.gate_credit_limit)
	is a deliberate per-site choice to add this copy, not a change to the gate
	itself -- flow_api._accept_whatsapp_quotation still runs that gate exactly as
	before whether or not this is on; this only ever previews what it will find."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_credit_heads_up_enabled")))


def _whatsapp_credit_heads_up_show_outstanding_dues() -> bool:
	"""WhatsApp Settings.whatsapp_credit_heads_up_show_outstanding_dues -- a
	second, separate toggle (also off by default) for whether to volunteer the
	dealer's real outstanding ledger balance (sales.dealer_portal_api.
	_outstanding_for) alongside the credit-limit heads-up above. Deliberately not
	bundled into the first toggle: a client may want committed-order-value
	proximity to the limit surfaced but not want outstanding dues volunteered
	unprompted in the same message -- a more sensitive disclosure than the
	credit-limit math itself."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_credit_heads_up_show_outstanding_dues")))


def _has_smart_alternative(dealer: str, item: dict) -> bool:
	"""Cheap short-circuit for _maybe_auto_reply's out-of-stock branch below,
	deciding only whether to invite the "check alternatives" question at all --
	mirrors item.get("altItemId")'s own role right next to this call, not the
	heavier catalog-visibility/real-stock check flow_api._alt_item_suggestion
	does for the actual answer once a dealer says yes. Only runs the real
	attribute-matching query at all once the configured-link case above has
	already come up empty AND the toggle is on (off by default) -- a site that
	hasn't opted in pays zero extra cost here."""
	if not _whatsapp_smart_alternatives_enabled():
		return False
	from dms_erp.catalog.api import _suggest_similar_items

	return bool(_suggest_similar_items(dealer, item["id"], min_matches=_smart_alt_min_matches(), limit=1))


def _whatsapp_lead_time_routing_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_lead_time_routing_enabled -- off by default,
	same as every other opt-in behavior on this doctype. Gates only the more
	opinionated half of the out-of-stock reply's lead-time handling: whether a
	known wait skips the usual "let us know if you'd like us to check
	alternatives" invitation and names a real in-stock alternative immediately
	instead. Showing the lead time itself (when the Item has one on record) is
	NOT gated by this -- that's pure parity with flow_api.get_item_info's own
	out-of-stock reply, which has always shown it; only routing straight to an
	alternative without asking first is the judgment call this toggle covers."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_lead_time_routing_enabled")))


def _whatsapp_discount_policy_explanation_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_discount_policy_explanation_enabled -- off by
	default, same as every other opt-in behavior on this doctype. Gates whether
	a discount_request classification gets _discount_policy_explanation's reply
	at all, or falls through to today's silent "not in AUTO_REPLY_INTENTS"
	behavior -- see that function's own docstring for why the reply itself can
	never state, imply, or negotiate an actual discounted number."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_discount_policy_explanation_enabled")))


def _discount_policy_explanation(dealer: str) -> str:
	"""comms' "transparent price-policy explanation" backlog item -- client
	decision: explain the real, existing flat policy as it stands today, not
	build a new per-item/per-tier discount-cap structure (a bigger, separate
	change to the pricing model itself, affecting the staff-side quotation
	builder too, not just this one channel -- see approvals.api.
	_discount_approval_threshold_pct's own docstring for why that single
	global number, not a per-item one, is the real current rule: 0% by
	default, i.e. BRD C.7.3's "even a one-rupee change" needs review).

	Deliberately never states, implies, or negotiates an actual discounted
	number -- only explains the policy and defers to a human. There is no
	WhatsApp-side mechanism to self-apply a discount at all today (flow_api.
	create_whatsapp_quotation always prices at markup_pct=0, no discount lever
	in that call), so even quoting the configured threshold value here would
	imply an action this channel can't actually take; the reply stays generic
	on purpose rather than promising something only a staff-built quotation
	can honor.

	Names the dealer's own real price list (pricing.api.get_dealer_price_list --
	their tagged list if staff set one, otherwise their classification tier)
	so the explanation is grounded in their actual rate, not a generic policy
	statement that could apply to anyone."""
	from dms_erp.pricing.api import get_dealer_price_list

	price_list = get_dealer_price_list(dealer)
	return _(
		"Your price is already set under your {0} rate — we don't apply extra discounts over "
		"WhatsApp directly. If you'd like a better rate considered, let us know and we'll have our "
		"team review it."
	).format(price_list)


def _whatsapp_category_inquiry_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_category_inquiry_enabled -- off by default, same
	as every other opt-in behavior on this doctype. classify_message's own prompt
	always recognizes a vague "tiles for my bathroom"-style message as
	category_inquiry regardless of this toggle (see intent.py); this is only
	whether _maybe_auto_reply actually acts on that classification with a
	clarifying question, or lets it fall through to today's silent "not in
	AUTO_REPLY_INTENTS" early return -- a site that hasn't opted in sees zero
	behavior change."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_category_inquiry_enabled")))


# Our own generated text, never dealer input, so string-matching it is safe --
# same convention as _OUT_OF_STOCK_MARKER above.
_CATEGORY_INQUIRY_MARKER = "What kind of tiles are you looking for?"


def _category_clarifying_question(dealer: str) -> str:
	"""The reply to a category_inquiry classification -- asks for a category,
	size, or finish rather than resolving an item (there's no name/code to
	resolve at all). Lists this dealer's own real Item Group names
	(catalog.api._dealer_catalog_vocabulary), never a fixed/global list, so the
	question only ever offers something this dealer can actually order; a dealer
	with no catalog at all gets the same question without a category list to
	offer, rather than a different/degraded message."""
	from dms_erp.catalog.api import _dealer_catalog_vocabulary

	groups = _dealer_catalog_vocabulary(dealer)["groups"]
	question = _CATEGORY_INQUIRY_MARKER
	if groups:
		question += " " + _("We carry: {0}.").format(", ".join(groups[:6]))
	question += " " + _(
		"A category, size (e.g. 600x1200) or finish (e.g. Matte/Glossy) is enough — we'll check what's available."
	)
	return question


def _maybe_category_follow_up(dealer: str, text: str) -> bool:
	"""Handles a dealer's reply to our own category_inquiry clarifying question --
	True when handled (the caller must not also run the normal classify-and-reply
	path on the same message); False otherwise, same contract as
	_maybe_follow_up_reply above, including the same cheap, deterministic
	previous-message check before doing any real work (most inbound messages
	aren't a reply to this question at all).

	Parsing the reply is deliberately NOT a second LLM call: it's matched, as a
	case-insensitive substring, against this dealer's own real catalog
	vocabulary (catalog.api._dealer_catalog_vocabulary) -- a category, size,
	and/or finish actually present in their catalog, never a guess at one that
	isn't. Recognizing nothing at all (e.g. the dealer ignored the question and
	named a specific item instead) returns False, so that message still reaches
	the normal item-resolution pipeline below exactly as any fresh message
	would -- this never swallows a message it can't itself make sense of.

	Recognizing at least one filter runs catalog.api.list_all_products scoped to
	this dealer's own orderable catalog (catalog_for -- same visibility boundary
	as the vocabulary itself), narrowed further in Python by size/finish when
	given, then to only items with real on-hand stock -- never recommending a
	dead end, same posture _suggest_similar_items/_alt_item_suggestion already
	take. Shows up to 5 matches by name/code/size/finish, **never a price**
	(this is still a stock lookup, not a quotation -- same policy as every other
	auto-reply path in this module), and invites naming one specifically for an
	exact answer. No Inquiry is raised here -- no single item was asked about,
	so there's nothing concrete to log one against (status "General", same as
	the unresolved-item clarifying reply elsewhere in this module)."""
	thread = list_all_messages(dealer)
	if len(thread) < 2:
		return False
	previous = thread[-2]
	if previous["direction"] != "Outbound" or _CATEGORY_INQUIRY_MARKER not in previous["text"]:
		return False

	from dms_erp.catalog.api import _dealer_catalog_vocabulary, list_all_products
	from dms_erp.warehouse.utils import available_to_promise

	vocab = _dealer_catalog_vocabulary(dealer)
	lower_text = text.lower()
	matched_group = next((g for g in vocab["groups"] if g.lower() in lower_text), None)
	matched_size = next((s for s in vocab["sizes"] if s.lower() in lower_text), None)
	matched_finish = next((f for f in vocab["finishes"] if f.lower() in lower_text), None)
	if not (matched_group or matched_size or matched_finish):
		return False

	candidates = list_all_products(dealer=dealer, category=matched_group)
	if matched_size:
		candidates = [c for c in candidates if (c.get("size") or "").lower() == matched_size.lower()]
	if matched_finish:
		candidates = [c for c in candidates if (c.get("finish") or "").lower() == matched_finish.lower()]
	in_stock = [c for c in candidates if available_to_promise(c["id"]) > 0]

	if not in_stock:
		reply = _(
			"We don't currently have a matching item in stock for that — could you share an item "
			"code or name, or try a different size/finish?"
		)
	else:
		shown = in_stock[:5]
		lines = [
			f"• {c['name']} ({c['id']})" + (f" — {c.get('size') or '—'}/{c.get('finish') or '—'}" if c.get("size") or c.get("finish") else "")
			for c in shown
		]
		intro = (
			_("Here's what we have:")
			if len(in_stock) <= 5
			else _("We found {0} matching items — here are a few:").format(len(in_stock))
		)
		reply = intro + "\n" + "\n".join(lines) + "\n" + _("Let us know the item code or name and we'll check exact stock for you.")

	_dispatch_auto_reply(dealer, reply, related_type="General")
	return True


# Must match BOTH out-of-stock reply variants below -- with or without the
# "check alternatives" invitation (that part is conditional on an alternative
# actually being mapped) -- a dealer can ask for an alternative on their own
# initiative even when we never invited it. This is our own generated text,
# never dealer input, so string-matching it here is safe.
_OUT_OF_STOCK_MARKER = "is currently out of stock"


def _maybe_follow_up_reply(dealer: str, text: str) -> bool:
	"""Handles a dealer's reply to our own immediately-preceding out-of-stock
	reply -- an explicit agreement to our own "check alternatives" invitation
	when we made one ("yes"/"proceed"/"haan"/"theek hai"/etc.), or the dealer
	asking for one unprompted in their own words ("any other alternate
	items?", "kuch aur option hai kya") -- never a fixed word list (see
	comms.intent.classify_affirmation's own docstring for why: dealers answer
	in far more ways than a plain yes/no, in English, Hindi and Hinglish, the
	same problem classify_message already solves for the main intent). True
	when handled (the caller must not also run the normal classify-and-reply
	path on the same message); False otherwise -- most inbound messages
	aren't a reply to anything and must reach that path unaffected.

	Checks the previous message (cheap, deterministic, no LLM call) before ever
	calling classify_affirmation -- most messages aren't following an
	out-of-stock offer at all, so there's no reason to spend an LLM call finding
	that out. list_all_messages' last entry is this inbound message, just
	logged by _log_inbound_message, so the entry before it is "the previous
	message" -- webhook_inbound_message's flow is strict ping-pong (one inbound
	triggers at most one outbound, synchronously, never interleaved), so that's
	also "our last offer"; a reply arriving after anything else happened in
	between is genuinely ambiguous and must be left alone, not guessed at."""
	thread = list_all_messages(dealer)
	if len(thread) < 2:
		return False
	previous = thread[-2]
	if previous["direction"] != "Outbound" or _OUT_OF_STOCK_MARKER not in previous["text"]:
		return False
	if previous["relatedType"] != "Inquiry" or not previous["relatedRef"]:
		return False

	answer = classify_affirmation(text)
	if not answer:
		return False

	if answer == "no":
		reply = _("No problem — we'll notify you as soon as it's back in stock.")
	else:
		# That Inquiry always has exactly one item (qty=1, single-item
		# _create_inquiry) -- see _maybe_auto_reply's own call site.
		item_code = frappe.db.get_value("Inquiry Item", {"parent": previous["relatedRef"]}, "item")
		if not item_code:
			return False
		from dms_erp.catalog.api import _get_alt_items
		from dms_erp.comms.flow_api import _alt_item_suggestion

		alt = _alt_item_suggestion(dealer, {"id": item_code, "altItemIds": _get_alt_items(item_code)})
		reply = (
			_("You may also consider {0}.").format(alt)
			if alt
			else _(
				"We don't have a ready alternative right now — we'll notify you as soon as the original item is back in stock."
			)
		)

	_dispatch_auto_reply(dealer, reply, related_reference=previous["relatedRef"])
	return True


def _whatsapp_reorder_nudge_enabled() -> bool:
	"""WhatsApp Settings.whatsapp_reorder_nudge_enabled -- off by default, same
	as every other opt-in behavior on this doctype. sales.dealer_portal_api.
	_reorder_nudge_candidate does the real data work; this only gates whether
	_dispatch_auto_reply ever asks it."""
	return bool(cint(frappe.db.get_single_value("WhatsApp Settings", "whatsapp_reorder_nudge_enabled")))


# Fixed, untranslated prefix -- our own generated text, never dealer input, so
# string-matching it for the cooldown check below is safe, same convention as
# every other marker in this module.
_REORDER_NUDGE_MARKER = "By the way, you're usually due to reorder"
_REORDER_NUDGE_COOLDOWN_DAYS = 7


def _maybe_reorder_nudge(dealer: str) -> str | None:
	"""Appended to whatever reply _dispatch_auto_reply is about to send below --
	never a standalone, dealer-uninitiated message. This only ever rides along
	inside the WhatsApp 24-hour customer-service session the dealer's own
	just-received inbound message already opened, so it needs no Meta-approved
	message template the way a genuinely proactive, cold-outbound nudge would
	(see comms/README.md for the full reasoning) -- client's own question that
	prompted this design: "why would a template be needed if the dealer
	started the conversation?" It wouldn't, as long as this never fires
	outside that window, which it structurally can't (there is no scheduled
	job here, only this one call site).

	Off by default. Cooldown: skip if any reorder nudge already went out to
	this dealer in the last _REORDER_NUDGE_COOLDOWN_DAYS days, regardless of
	which item -- checked via the marker on recent outbound messages, not a
	new doctype, same convention as every other deterministic marker check in
	this module. Never more than one nudge line per reply."""
	if not _whatsapp_reorder_nudge_enabled():
		return None

	from frappe.utils import add_days, getdate, today

	cutoff = getdate(add_days(today(), -_REORDER_NUDGE_COOLDOWN_DAYS))
	for message in reversed(list_all_messages(dealer)):
		if message["direction"] != "Outbound":
			continue
		if getdate(message["sentAt"]) < cutoff:
			break
		if _REORDER_NUDGE_MARKER in message["text"]:
			return None

	from dms_erp.sales.dealer_portal_api import _reorder_nudge_candidate

	candidate = _reorder_nudge_candidate(dealer)
	if not candidate:
		return None

	item_name = frappe.db.get_value("Item", candidate["item"], "item_name") or candidate["item"]
	return _REORDER_NUDGE_MARKER + " " + _(
		"{0} — it's been {1} days since your last order, and you typically reorder about every {2} "
		"days. Want to place the usual order?"
	).format(item_name, candidate["daysSinceLast"], candidate["avgIntervalDays"])


REPEAT_WINDOW_MINUTES = 10
STOCK_REPEAT_LIMIT = 2


def _already_sent_count(dealer: str, reply: str, minutes: int = REPEAT_WINDOW_MINUTES) -> int:
	"""How many times this exact text went to the dealer in the last `minutes`."""
	return frappe.db.count(
		"WhatsApp Message",
		{
			"dealer": dealer,
			"direction": "Outbound",
			"text": reply,
			"sent_at": [">=", add_to_date(now_datetime(), minutes=-minutes)],
		},
	)


def _dispatch_stock_reply(dealer: str, reply: str, **kwargs) -> None:
	"""A stock reply that is not sent a third time in a row. A dealer who keeps asking something we cannot answer
	("how many are available?" when we only say available or not) got the identical reply every time -- a loop that
	reads as a broken bot. After STOCK_REPEAT_LIMIT of the same text in REPEAT_WINDOW_MINUTES nothing more is sent,
	and the inbound message stays unreplied, which is what puts it in front of staff."""
	if _already_sent_count(dealer, reply) >= STOCK_REPEAT_LIMIT:
		frappe.logger().info(f"auto-reply to {dealer} suppressed: same reply already sent {STOCK_REPEAT_LIMIT} times")
		return
	_dispatch_auto_reply(dealer, reply, **kwargs)


def _dispatch_auto_reply(
	dealer: str, reply: str, related_reference: str | None = None, related_type: str = "Inquiry"
):
	"""The real-send-then-log pair every auto-reply path shares -- see
	_maybe_auto_reply's own docstring for why only this module's auto-reply
	paths get a real send at all. Every call also gets one chance to carry a
	reorder nudge along for the ride (_maybe_reorder_nudge, off by default) --
	a single choke point every reply path already funnels through, so nothing
	about the many call sites above needs to know this exists."""
	from dms_erp.comms.whats91 import send_text_message

	nudge = _maybe_reorder_nudge(dealer)
	if nudge:
		reply = reply + "\n\n" + nudge

	phone = frappe.db.get_value("Customer", dealer, "custom_phone")
	sent = send_text_message(phone, reply) if phone and _whatsapp_auto_reply_send_enabled() else False
	_send_message(dealer, reply, related_type=related_type, related_reference=related_reference, status="Sent" if sent else "Failed")


def _maybe_auto_reply(dealer: str, text: str):
	"""See this module's own docstring for the full reasoning. Every early return
	below means the same thing: "don't guess, leave it for a human" — that's the
	expected, routine outcome for most messages, not a failure.

	Unlike every other _send_message caller (log-only), this one also attempts a
	real send via comms.whats91.send_text_message -- always safe to do here
	specifically, since this always fires as an immediate reply to the dealer's own
	just-received inbound message, so it's always inside WhatsApp's free-form
	session window (see that function's own docstring for why that matters).
	Gated by WhatsApp Settings.whatsapp_auto_reply_send_enabled (default on) --
	per this app's white-label convention, a site can turn the real send back off
	without touching the inquiry/reply logic itself, same as if whats91 were
	unreachable (logged, status Failed).

	A price_check reply only ever includes a real ₹ number when
	WhatsApp Settings.whatsapp_price_reply_enabled is also on (default off --
	see that helper's own docstring for why); off, a price question gets the
	same stock-only reply as an availability_check, plus one line saying price
	depends on order details.

	An out-of-stock reply only invites "let us know if you'd like us to check
	alternatives" when there's actually an alternative to answer it with --
	resolve_item_mention's own altItemId says one is explicitly mapped
	(client request, Dec 2026: don't ask a question with no possible useful
	answer), or, once a site opts into WhatsApp Settings' smart-alternatives
	toggle (off by default), _has_smart_alternative finds a catalog item
	sharing enough attributes to clear its own configured confidence bar --
	see that helper's own docstring for why this check is still cheap for a
	site that hasn't opted in. Either way, the actual catalog-visibility/
	real-stock check (and, for the smart case, the attribute-ranking itself)
	only runs in full via flow_api._alt_item_suggestion once the dealer
	actually says yes, not for deciding whether to invite the question.

	An out-of-stock reply also always shows the item's own leadTimeDays when
	one is on record (parity with flow_api.get_item_info's own out-of-stock
	reply, which already did; the free-text path simply never had), and, once
	a site opts into WhatsApp Settings' lead-time-routing toggle (off by
	default), a KNOWN wait skips the invite-and-wait-for-yes dance above
	entirely and names a real in-stock alternative immediately instead --
	see _whatsapp_lead_time_routing_enabled's own docstring for exactly which
	half of this is gated and which isn't.

	First checks whether this is a reply to our own last out-of-stock offer
	(_maybe_follow_up_reply) before any of the above -- see that function's own
	docstring. Then, once a site opts into WhatsApp Settings' category-inquiry
	toggle (off by default), whether this is a reply to our own clarifying
	question for a vague category need (_maybe_category_follow_up) -- same
	spot, same reasoning, checked before classify_message runs on this message.

	A vague product need with no specific item at all ("tiles for my
	bathroom") classifies as category_inquiry, not other/availability_check --
	see intent.py's own system prompt. With the toggle on, that gets a
	clarifying question (_category_clarifying_question) instead of silence;
	off, it falls through to the same silent "not in AUTO_REPLY_INTENTS" early
	return as before this existed -- zero behavior change by default.

	Asking for a BETTER price than normal ("discount milega kya") classifies
	as discount_request, distinct from price_check -- same opt-in/silent-by-
	default shape as category_inquiry above, via WhatsApp Settings' own
	discount-policy-explanation toggle. _discount_policy_explanation's own
	docstring covers why its reply only ever explains the real, existing flat
	policy and defers to a human -- never a number the LLM stated itself.

	Item resolution tries resolve_item_mention (the dealer's own private code)
	first, then falls back to resolve_item_by_name's "matched" status only
	(a confident single hit by code-substring or fuzzy name match) -- see the
	call site's own comment for why only that one status is trusted here.
	Neither resolving at all no longer means total silence, though: a
	clarifying reply goes out instead (status "General", no Inquiry created,
	since no item was confidently identified to log one against) -- client
	feedback: going silent after classify_message was already confident this
	was a real stock/price question is worse than asking for the exact code."""
	from dms_erp.catalog.display_monitoring import handle_whatsapp_reply

	# An answer to a display reminder is nothing else, so it is taken first.
	if handle_whatsapp_reply(dealer, text):
		return
	if _maybe_follow_up_reply(dealer, text):
		return
	if _whatsapp_category_inquiry_enabled() and _maybe_category_follow_up(dealer, text):
		return
	if _maybe_po_answer(dealer, text):
		return
	if _maybe_status_reply(dealer, text):
		return
	if _maybe_yes_to_order(dealer, text):
		return
	if _maybe_quantity_answer(dealer, text):
		return

	from dms_erp.catalog.api import resolve_item_by_name, resolve_item_mention

	classification = classify_message(text)
	intent = classification["intent"] if classification else None
	if intent in _STATUS_INTENTS:
		# A "where is it" the patterns did not know, in any wording or language.
		_dispatch_auto_reply(dealer, _STATUS_INTENTS[intent](dealer), related_type="General")
		return
	if intent == "category_inquiry":
		if _whatsapp_category_inquiry_enabled():
			_dispatch_auto_reply(dealer, _category_clarifying_question(dealer), related_type="General")
		return
	if intent == "discount_request":
		if _whatsapp_discount_policy_explanation_enabled():
			_dispatch_auto_reply(dealer, _discount_policy_explanation(dealer), related_type="General")
		return
	mention = classification.get("item_mention") if intent in AUTO_REPLY_INTENTS or intent in _REQUEST_INTENTS else None
	if mention and not re.search(r"[A-Za-z]", mention):
		# "10" read as an item name by the classifier: a number, never looked up (or asked about) as an item.
		mention = None
	quotation = _is_quotation_request(text)
	wanted = "quotation" if quotation else ("order" if _is_order_request(text) else None)
	if not wanted:
		# Wordings the patterns above do not know ("proceed", "book it", "bhej do") are read by the classifier.
		wanted = _REQUEST_INTENTS.get(intent)
	if not mention and wanted:
		_ask_or_note_request(dealer, text, wanted)
		return
	if not mention:
		# No item named at all: it may be about the one just discussed ("i need 50 boxes", "show the
		# details of this item"). Nothing to go on otherwise, so the message stays for a human.
		_maybe_reply_about_remembered_item(dealer, text, intent)
		return

	item = resolve_item_mention(dealer, mention)
	if not item:
		# Not every dealer remembers/uses their own private code -- "do you have
		# <full item name>?" is at least as common. resolve_item_by_name's own
		# docstring says it's deliberately NOT meant for this free-text LLM path
		# in general (item_mention is an LLM's own guess at a phrase inside an
		# unprompted sentence, and layering a fuzzy name match on top of that
		# risks compounding two guesses into a confident wrong answer) -- so only
		# its "matched" status (a single, confident hit) is ever used here.
		result = resolve_item_by_name(dealer, mention)
		if result["status"] != "matched":
			# Still never guesses WHICH item this is (ambiguous candidates are
			# never silently picked from, same as before) -- but classify_message
			# was already confident enough that this WAS a stock/price question
			# to not go silent on it too: asking is better than nothing, client
			# feedback that prompted this whole branch.
			reply = _(
				'We couldn\'t find an exact match for "{0}" in our catalog — could you share the item code, '
				"or confirm the full product name, so we can check stock for you?"
			).format(mention)
			_dispatch_auto_reply(dealer, reply, related_type="General")
			return
		item = result["item"]

	# A quotation or order asked for alongside the item ("quotation for X 50 boxes"), or the item sent in answer
	# to our "which item would you like ...?", carries on as that request.
	for_request = wanted or _pending_request(dealer, "item_ask")
	_send_stock_reply(
		dealer,
		item,
		classification["intent"],
		_asked_quantity(text) if for_request else None,
		details=_wants_details(text),
		for_request=for_request,
		asks_count=_asks_stock_count(text),
	)


# "how many are available", "available qty?", "stock kitna hai": a question for the count, which is never given.
_STOCK_COUNT_RE = re.compile(
	r"\bhow\s+(?:many|much)\b[^.?!]*\b(?:available|avail|stock|have|left|there)\b"
	r"|\b(?:available|avail|stock)\s+(?:qty|quantity|boxes|count|kitn\w+)\b"
	r"|\b(?:qty|quantity|boxes|count)\s+(?:available|avail|in\s+stock|left)\b"
	r"|\bkitn\w+\b[^.?!]*\b(?:stock|available|hai|milega)\b|\bstock\s+kitn\w+\b"
	r"|\bwhat(?:'?s|\s+is)\s+(?:the\s+)?(?:available|stock)\s+(?:qty|quantity)\b",
	re.IGNORECASE,
)


def _asks_stock_count(text: str) -> bool:
	return bool(_STOCK_COUNT_RE.search(text or ""))


# Asking where an order / quotation / inquiry is, as the classifier reads it; the answers are _maybe_status_reply's.
_STATUS_INTENTS = {
	"order_status": lambda dealer: _order_status_text(dealer),
	"quotation_status": lambda dealer: _quotation_status_text(dealer),
	"inquiry_status": lambda dealer: _inquiry_status_text(dealer),
}

# What classify_message calls a wish to buy / to get a quote, in whatever words the dealer used.
_REQUEST_INTENTS = {"order_request": "order", "quotation_request": "quotation"}

LAST_ITEM_MEMORY_MINUTES = 30
_QUANTITY_UNITS = r"boxes|box|bxs|qty|quantity|nos|pcs|pc|pieces|piece|units|unit|cartons|carton|ctns|ctn"
# "50 boxes" and "qty 50" / "quantity: 50" -- a dealer writes it either way round.
_QUANTITY_RE = re.compile(
	rf"(?<![\w.])(\d+)\s*(?:{_QUANTITY_UNITS})\b|\b(?:{_QUANTITY_UNITS})\s*[:=\-]?\s*(\d+)\b", re.IGNORECASE
)


def _remembered_item(dealer: str) -> dict | None:
	"""The item this dealer was last answered about, for LAST_ITEM_MEMORY_MINUTES after that answer --
	what "this item" and a bare "50 boxes" refer to. Read off the thread itself: every stock reply is
	logged against the Inquiry it made, and that Inquiry's one line is the item, so nothing new is stored.
	The window is short on purpose: an hour-old "50 boxes" is as likely to be about something else, and
	guessing the wrong item into a quantity is worse than leaving the message for a person."""
	cutoff = add_to_date(now_datetime(), minutes=-LAST_ITEM_MEMORY_MINUTES)
	refs = frappe.get_all(
		"WhatsApp Message",
		filters={
			"dealer": dealer,
			"direction": "Outbound",
			"related_type": "Inquiry",
			"related_reference": ["is", "set"],
			"sent_at": [">=", cutoff],
		},
		pluck="related_reference",
		order_by="sent_at desc",
		limit_page_length=1,
	)
	code = frappe.db.get_value("Inquiry Item", {"parent": refs[0]}, "item") if refs else None
	if not code:
		return None
	from dms_erp.catalog.api import _serialize as serialize_item

	return serialize_item(frappe.get_doc("Item", code))


def _asked_quantity(text: str) -> int | None:
	"""A whole number of boxes the dealer named ("i need 50 boxes", "need 50 qty"). A bare number is
	not read as a quantity: it could as well be part of a code, a date or a phone number."""
	m = _QUANTITY_RE.search(text or "")
	qty = int(m.group(1) or m.group(2)) if m else 0
	return qty if qty > 0 else None


# "details"-type wording, or a question about the item's own attributes ("what is the size of this item"). The
# second form needs a question word: "do you have 600x600 size" is an availability question, not a request for details.
_DETAILS_RE = re.compile(
	# the word itself, in its usual forms and in Hinglish
	r"\b(?:details?|specifications?|specs?|information|info|features?|describe|description|jaankari|jankari|vivaran)\b"
	# "tell me more", "tell me about ...", "about this item"
	r"|\btell\s+(?:me\s+)?(?:more|about)\b|\babout\s+(?:this|that|it|the\s+item)\b|\bmore\s+about\b"
	# an attribute on its own is a request for it
	r"|\b(?:thickness|weight|coverage|sq\.?\s*ft)\b|\b(?:pieces|pcs)\s+(?:per|in)\b"
	# a question about an attribute
	r"|\b(?:what|which|how\s+many|how\s+much|tell|show|give|send|kya|kitna|kitne)\b[^.?!]*\b(?:size|finish|colou?r|packing|design|pieces|pcs)\b"
	r"|\bsize\s+(?:kya|kitna)\b",
	re.IGNORECASE,
)
# "confirm/place/book ... order" either way round. A question ("is my order confirmed?") or a status word is
# a different request and is not answered with how to place one.
_CONFIRM_ORDER_RE = re.compile(
	r"\b(?:confirm\w*|place|book|proceed|create|make|raise|start|generate)\b[^.?!]*\border\b"
	r"|\border\b[^.?!]*\b(?:confirm\w*|place|book|create)\b"
	# "i want to order", "need to order", "order now", "order karna hai", "book it"
	r"|\b(?:want|wanna|like|need|wish|plan)\s+to\s+(?:place\s+|make\s+|book\s+|create\s+)?order\b"
	r"|\border\s+(?:now|karna|karo|kar\s*do|dena|de\s*do|this|it)\b|\b(?:book|order)\s+(?:it|this)\b",
	re.IGNORECASE,
)
# A quotation request. A "?" does not exclude it ("can you send a quotation?" is one); a question about one already
# asked for is _QUOTATION_WHERE_RE's.
_QUOTATION_RE = re.compile(r"\b(?:quotations?|quotes?|estimates?|pro-?forma)\b", re.IGNORECASE)
# Asking where an order or a quotation is ("where is my order", "order kab aayega", "quotation status").
_ORDER_WHERE_RE = re.compile(
	r"\b(?:where|status|track\w*|update|kahan|kab|when|happen\w*|append\w*|news|progress)\b[^.?!]*\border\b"
	r"|\border\b[^.?!]*\b(?:status|track\w*|update|kahan|kab|when|arrive\w*|dispatch\w*|deliver\w*|confirmed|received|ready)\b"
	r"|\b(?:delivery|dispatch)\s+status\b"
	# "list my orders", "show orders", "my orders"
	r"|\b(?:list|show|view|see|check)\b[^.?!]*\borders?\b|\bmy\s+orders\b",
	re.IGNORECASE,
)
_QUOTATION_WHERE_RE = re.compile(
	r"\b(?:list|show|view|see|check)\b[^.?!]*\b(?:quotations|quotes)\b"
	r"|\b(?:list|show|view|see|check)\s+(?:my|all)\s+(?:quotation|quote)\b"
	r"|\bmy\s+(?:quotations|quotes)\b"
	r"|\b(?:where|status|track\w*|update|kahan|kab|when|received|sent|pending|ready|happen\w*|append\w*|news|progress)\b[^.?!]*\b(?:quotations?|quotes?)\b"
	r"|\b(?:quotations?|quotes?)\b[^.?!]*\b(?:status|track\w*|update|kahan|kab|when|ready|received|sent|pending|pdf|copy|previous|last)\b",
	re.IGNORECASE,
)
_INQUIRY_WORDS = r"(?:inquir(?:y|ies)|enquir(?:y|ies))"
_INQUIRY_WHERE_RE = re.compile(
	r"\b(?:list|show|check|view|see|status|where|track\w*|update|kahan|kab|when|happen\w*|append\w*|news|progress|pending|open)\b"
	rf"[^.?!]*\b{_INQUIRY_WORDS}\b"
	rf"|\b{_INQUIRY_WORDS}\b[^.?!]*\b(?:status|track\w*|update|kahan|kab|when|list|pending|open|progress)\b"
	rf"|\bmy\s+{_INQUIRY_WORDS}\b",
	re.IGNORECASE,
)
# Our own questions while a quotation is being asked for; what the next message is read against.
# A quotation and an order are asked for the same way: the item, then the quantity, then it is recorded. The marker
# is a piece of our own question that the next message is read against (nothing is stored).
_REQUEST_TEXT = {
	"quotation": {
		"item_ask": "Which item would you like a quotation for?",
		"qty_ask": "For the quotation, how many boxes of {0} do you need?",
		"qty_marker": "For the quotation, how many boxes",
	},
	"order": {
		"item_ask": "Which item would you like to order?",
		"qty_ask": "For the order, how many boxes of {0} do you need?",
		"qty_marker": "For the order, how many boxes",
	},
}
_ORDER_STATUS_RE = re.compile(
	r"\b(?:status|track\w*|where|when|kab|kahan|confirmed|dispatched|delivered|arrive\w*|received|pending|cancel\w*|delay\w*|eta)\b",
	re.IGNORECASE,
)
# Our own replies that invite an order; a plain "yes" straight after one means "yes, order it".
_ORDER_INVITE_MARKERS = ("confirm the order", "Reply *place order*", "Reply *confirm order*")
_QUOTATION_INVITE_MARKERS = ("Reply *quotation*",)
_MAX_YES_WORDS = 10
_MAX_GO_AHEAD_WORDS = 4  # "ok but what about the discount?" starts with a go-ahead word and is not one
# What an available item's reply ends with, and what a bare number straight after it answers.
_QUANTITY_QUESTION = "How many boxes do you need?"
_BARE_QUANTITY_RE = re.compile(
	rf"\s*(?:(?:{_QUANTITY_UNITS})\s*[:=\-]?\s*)?(\d+)\s*(?:{_QUANTITY_UNITS})?\s*[.!]?\s*", re.IGNORECASE
)


def _wants_details(text: str) -> bool:
	return bool(_DETAILS_RE.search(text or ""))


def _item_details_text(item: dict, available: float) -> str:
	"""What a dealer is told when they ask for an item's details: the facts the catalog holds, and whether it
	is available. Not how much: like the dealer portal, a dealer is not shown the stock count or its batches
	-- only the quantity they ask about is answered (_send_stock_reply). Never a price (client rule, Oct
	2026: price comes with the quotation), and nothing internal such as the bay."""
	# The code only when it says something the name does not: many items are named by their own code, and
	# "X (X)" reads as a mistake. No series either -- it is an internal grouping the dealer has not asked about.
	code = item.get("code")
	lines = [f"{item['name']} ({code})" if code and code != item["name"] else item["name"]]
	spec = [
		f"{label}: {item[key]}"
		for label, key in (("Size", "size"), ("Finish", "finish"), ("Colour", "color"))
		if item.get(key)
	]
	if spec:
		lines.append(" · ".join(spec))
	pack = []
	if item.get("piecesPerBox"):
		pack.append(_("{0} pcs per box").format(int(item["piecesPerBox"])))
	if item.get("sqftPerBox"):
		pack.append(_("{0} sq ft per box").format(f"{item['sqftPerBox']:g}"))
	if item.get("weightPerBoxKg"):
		pack.append(_("{0} kg per box").format(f"{item['weightPerBoxKg']:g}"))
	if pack:
		lines.append(" · ".join(pack))

	if available > 0:
		lines.append(_("Available."))
		lines.append(_("Reply *quotation* to get a quotation for it."))
	else:
		lead_time = item.get("leadTimeDays")
		lines.append(
			_("Currently out of stock.")
			+ (" " + _("Expected lead time: {0} day{1}.").format(int(lead_time), "" if lead_time == 1 else "s") if lead_time else "")
		)
	return "\n".join(lines)


def _previous_outbound_text(dealer: str) -> str | None:
	"""Our message immediately before the dealer's current one (already logged, so it is the newest), or
	None when the thread's previous message was theirs. Two rows only -- not the whole thread."""
	rows = frappe.get_all(
		"WhatsApp Message",
		filters={"dealer": dealer},
		fields=["direction", "text"],
		order_by="sent_at desc",
		limit_page_length=2,
	)
	return rows[1]["text"] if len(rows) == 2 and rows[1]["direction"] == "Outbound" else None


# The few words the wording patterns hang on. A dealer (or a speech recogniser) writes "quotaion", "qoutation",
# "inqury": close enough to be read as the word meant, and only these words are ever corrected.
_KEY_WORDS = (
	"quotation", "quotations", "quote", "quotes", "inquiry", "inquiries", "enquiry", "enquiries", "order", "orders",
	"estimate", "status", "track", "dispatch", "delivery", "where", "when",
)


def _fix_typos(text: str) -> str:
	"""`text` with a misspelt key word put right ("when will i receive my quotaion?" -> "... quotation?"), for the
	wording patterns only -- never for item names, which are looked up as typed. Without it one dropped letter
	turned a status question into silence. difflib, so no list of misspellings to keep."""
	from difflib import get_close_matches

	def fix(match):
		word = match.group(0)
		if len(word) < 4 or word.lower() in _KEY_WORDS:
			return word
		close = get_close_matches(word.lower(), _KEY_WORDS, n=1, cutoff=0.84)
		return close[0] if close else word

	return re.sub(r"[A-Za-z]+", fix, text or "")


def _is_order_request(text: str) -> bool:
	text = _fix_typos(text)
	return bool(_CONFIRM_ORDER_RE.search(text or "")) and not _ORDER_STATUS_RE.search(text or "")


# Plain go-ahead words, taken as they are (no LLM needed). Add a wording here when it turns up in a real chat; a
# reply that is not listed is still understood, by classify_invite_reply. Only ever matched at the start of a
# short reply (_MAX_GO_AHEAD_WORDS), and never a bare "good"/"send"/"thanks", which start other sentences too.
_GO_AHEAD_WORDS = (
	# English
	r"yes|yeah|yep|yup|y|ya|yess+|ok+|okay|okk+|k|kk|sure|surely|certainly|absolutely|definitely|fine|alright|all\s*right"
	r"|proceed|go\s*ahead|goahead|go\s*on|go\s*for\s*it|lets?\s*go|let'?s\s*do\s*it|do\s*it|carry\s*on|continue"
	r"|place(?:\s+(?:it|this|the))?|confirm\w*|book(?:\s+(?:it|this))?|order(?:\s+(?:it|this|now|them))?"
	r"|buy(?:\s+(?:it|this|now))?|purchase(?:\s+(?:it|this))?|take\s+it|i(?:'ll|\s*will)\s+take(?:\s+(?:it|this))?"
	r"|send\s+(?:it|the\s+(?:order|quote|quotation))|accept\w*|approve\w*|agree\w*|sounds\s+good|perfect|done|correct"
	# Hindi / Hinglish
	r"|haan+|han|ha|hanji|haan\s*ji|ji\s*haan|ji|jee|theek(?:\s*hai)?|thik(?:\s*hai)?|sahi(?:\s*hai)?|bilkul|pakka"
	r"|kar\s*do|kardo|kar\s*dijiye|kar\s*dena|karo|chalo|chalega|ho\s*jaye|ho\s*jaega|bhej\s*do|bhejdo|bhejo|bhej\s*dijiye"
	r"|le\s*lo|le\s*lenge|lena\s*hai|order\s*(?:karo|kardo|kar\s*do|kar\s*dena)"
)
_GO_AHEAD_RE = re.compile(rf"^\W*(?:(?:yes|ok|okay|ji|haan|please|pls)\W+)*(?:{_GO_AHEAD_WORDS})\b", re.IGNORECASE)
_REFUSAL_RE = re.compile(r"\b(?:no|not|don'?t|dont|nahi|nahin|mat|cancel|stop|later)\b", re.IGNORECASE)


def _maybe_yes_to_order(dealer: str, text: str) -> bool:
	"""A reply to an invitation of ours ("Reply *quotation* ...", "Reply *place order* ...") is read for what it
	means, not matched against the words we offered. The plain go-ahead words are taken as they are -- they need
	no LLM, so they work when it is unreachable -- and any other short reply goes to classify_invite_reply, which
	sees our message next to theirs: "order this", "bhej do" or a wording nobody listed. Only a short reply counts,
	so that a new question after our reply (another item, say) is not put to the LLM twice. True when handled."""
	previous = _previous_outbound_text(dealer)
	if not previous:
		return False
	invites_order = any(marker in previous for marker in _ORDER_INVITE_MARKERS)
	invites_quotation = any(marker in previous for marker in _QUOTATION_INVITE_MARKERS)
	if not (invites_order or invites_quotation) or len(text.split()) > _MAX_YES_WORDS:
		return False
	kind = "order" if invites_order or _is_order_request(text) else "quotation"
	if len(text.split()) <= _MAX_GO_AHEAD_WORDS and _GO_AHEAD_RE.search(text) and not _REFUSAL_RE.search(text):
		_ask_or_note_request(dealer, text, kind)
		return True
	answer = classify_invite_reply(text, previous)
	if answer == "no":
		return True
	if answer in ("order", "quotation"):
		_ask_or_note_request(dealer, text, answer)
		return True
	return False


ASKED_QUESTION_MINUTES = 10


def _last_outbound_text(dealer: str, minutes: int = ASKED_QUESTION_MINUTES) -> str | None:
	"""Our newest message to this dealer within `minutes`, whatever they have sent since. What a bare number is an
	answer to is the last thing we asked, not only the very last message of the thread: a typo we could not read
	("1o") used to sit in between and leave the correct "10" after it looking like an item name."""
	rows = frappe.get_all(
		"WhatsApp Message",
		filters={"dealer": dealer, "direction": "Outbound", "sent_at": [">=", add_to_date(now_datetime(), minutes=-minutes)]},
		pluck="text",
		order_by="sent_at desc",
		limit_page_length=1,
	)
	return rows[0] if rows else None


def _pending_request(dealer: str, key: str) -> str | None:
	""""quotation" or "order" when our last question (within ASKED_QUESTION_MINUTES) was one of that request's
	`key` ("item_ask" / "qty_marker"), else None."""
	# A quantity may be answered a few messages on (a typo we could not read can sit in between); "which item?" is
	# only answered by the very next message -- an item named later is a new question, not the answer to it.
	last = _previous_outbound_text(dealer) if key == "item_ask" else _last_outbound_text(dealer)
	if not last:
		return None
	return next((kind for kind, texts in _REQUEST_TEXT.items() if texts[key] in last), None)


def _is_quotation_request(text: str) -> bool:
	text = _fix_typos(text)
	return bool(_QUOTATION_RE.search(text or "")) and not _QUOTATION_WHERE_RE.search(text or "")


_PO_MARKER = "please send your PO number"
_QUOTATION_NAME_RE = re.compile(r"quotation\s+([A-Za-z0-9][A-Za-z0-9\-]*\d)")
_DECLINE_RE = re.compile(r"^\s*(?:no|nahi|nahin|cancel|not now|later|stop)\b", re.IGNORECASE)


def _issued_quotation(dealer: str, item: str | None = None):
	"""The dealer's newest quotation that Pacific has submitted and that can still be confirmed (open, in date),
	for `item` when one is named -- an old quotation for something else is not the one "place order" now means.
	A draft is staff work in progress and never counts."""
	from frappe.utils import getdate

	rows = frappe.get_all(
		"Quotation",
		filters={"quotation_to": "Customer", "party_name": dealer, "docstatus": 1, "status": ["in", ["Open", "Replied"]]},
		fields=["name", "valid_till"],
		order_by="creation desc",
		limit_page_length=10,
	)
	for row in rows:
		if row.valid_till and getdate(row.valid_till) < getdate(today()):
			continue
		if item and not frappe.db.exists("Quotation Item", {"parent": row.name, "item_code": item}):
			continue
		return frappe.get_doc("Quotation", row.name)
	return None


def _ask_po_number(dealer: str, quotation) -> None:
	_dispatch_auto_reply(
		dealer,
		_("To confirm quotation {0} (total ₹{1}), {2}.").format(quotation.name, f"{quotation.grand_total:,.0f}", _(_PO_MARKER)),
		related_type="General",
	)


def _maybe_po_answer(dealer: str, text: str) -> bool:
	"""The dealer's reply to "...please send your PO number" is the PO number, and confirms that quotation as an
	order -- the same step the Flow's PO question takes (flow_api._accept_whatsapp_quotation: the credit limit
	gate, and nothing raw from ERPNext reaching the dealer). Only the very next message counts, and a PO number
	has a digit in it: "no" or "cancel" is not one, so declining cannot create an order. True when handled."""
	previous = _previous_outbound_text(dealer)
	match = _QUOTATION_NAME_RE.search(previous or "") if previous and _PO_MARKER in previous else None
	if not match:
		return False
	po = (text or "").strip()
	if _DECLINE_RE.match(po):
		_dispatch_auto_reply(
			dealer, _("No problem — quotation {0} stays as it is until it expires.").format(match.group(1)), related_type="General"
		)
		return True
	if not (2 <= len(po) <= 40 and any(c.isdigit() for c in po) and len(po.split()) <= 4):
		return False
	_confirm_quotation_with_po(dealer, match.group(1), po)
	return True


def _confirm_quotation_with_po(dealer: str, quotation: str, po: str) -> None:
	"""Places the order from the quotation the dealer has seen. The Flow's own function does the work and logs its
	reply for the Flow (which sends it itself); here that reply is sent for real, and the log entry marked Failed
	if it could not be."""
	from dms_erp.comms.flow_api import _accept_whatsapp_quotation
	from dms_erp.comms.whats91 import send_text_message

	result = _accept_whatsapp_quotation(dealer, quotation, po)
	phone = frappe.db.get_value("Customer", dealer, "custom_phone")
	sent = bool(phone) and _whatsapp_auto_reply_send_enabled() and send_text_message(phone, result["message"])
	if not sent:
		last = last_message(dealer)
		if last and last["direction"] == "Outbound":
			frappe.db.set_value("WhatsApp Message", last["id"], "status", "Failed")


def _order_status_text(dealer: str) -> str:
	"""The dealer's own latest orders and where each is, in the one vocabulary this app uses for order and
	delivery alike (custom_fulfillment_stage). A draft is staff work in progress and never shown."""
	from frappe.utils import formatdate

	rows = frappe.get_all(
		"Sales Order",
		filters={"customer": dealer, "docstatus": ["!=", 0]},
		fields=["name", "custom_fulfillment_stage", "transaction_date", "docstatus"],
		order_by="creation desc",
		limit_page_length=3,
	)
	if not rows:
		return _("We couldn't find any orders on your account yet. To start one, send the item name and ask for a *quotation*.")
	lines = [
		f"• {row.name} — {_('Cancelled') if row.docstatus == 2 else row.custom_fulfillment_stage or _('Confirmed')}"
		f" ({_('placed')} {formatdate(row.transaction_date, 'dd MMM')})"
		for row in rows
	]
	return (
		_("Here is where your latest order(s) stand:")
		+ "\n"
		+ "\n".join(lines)
	)


def _quotation_status_text(dealer: str) -> str:
	"""All of the dealer's quotations in one answer: the one they can confirm now shown in full, any other issued
	ones as a line each, and the requests still being prepared. Showing only the newest thing hid a submitted
	quotation whenever a later request was still with our team (a real chat: "list my quotations" answered
	"already with our team" while SAL-QTN-2027-00004 sat submitted). A draft is staff work in progress and is
	never shown."""
	from frappe.utils import formatdate

	ready = _issued_quotation(dealer)
	# Only quotations still worth acting on (or just ordered): one that ran out months ago is history, and listed as
	# "Open" it read as something the dealer could still confirm.
	issued = [
		quote
		for quote in frappe.get_all(
			"Quotation",
			filters={"quotation_to": "Customer", "party_name": dealer, "docstatus": 1, "status": ["in", ["Open", "Replied", "Ordered"]]},
			fields=["name", "status", "valid_till", "grand_total"],
			order_by="creation desc",
			limit_page_length=10,
		)
		if quote.status == "Ordered" or not quote.valid_till or getdate(quote.valid_till) >= getdate(today())
	][:4]
	asked = frappe.get_all(
		"Inquiry",
		filters={
			"dealer": dealer,
			"dealer_requested_quote": 1,
			"linked_quotation": ["is", "not set"],
			"status": ["not in", ["Converted to Order", "Rejected", "Closed", "Mapped to PO"]],
			"dealer_requested_quote_at": [">=", add_to_date(now_datetime(), days=-30)],
		},
		fields=["name"],
		order_by="dealer_requested_quote_at desc",
		limit_page_length=3,
	)
	if not issued and not asked:
		return _("We don't have a quotation request from you yet. Send *quotation* with the item and the number of boxes and we'll raise it.")

	parts = []
	if ready:
		parts.append(_quotation_ready_text(ready))
	others = []
	for quote in issued:
		if ready and quote.name == ready.name:
			continue
		valid = f", {_('valid till')} {formatdate(quote.valid_till, 'dd MMM')}" if quote.valid_till else ""
		others.append(f"• {quote.name} — ₹{quote.grand_total or 0:,.0f} ({_(quote.status or 'Open')}{valid})")
	if others:
		parts.append((_("Other quotations:") if ready else _("Your quotations:")) + "\n" + "\n".join(others))
	if asked:
		waiting = []
		for row in asked:
			line = frappe.db.get_value("Inquiry Item", {"parent": row.name}, ["item", "qty"], as_dict=True)
			label = (frappe.db.get_value("Item", line.item, "item_name") or line.item) if line and line.item else ""
			waiting.append(f"• {row.name}" + (f" — {label}, {int(line.qty or 0)} boxes" if label else ""))
		parts.append(_("Still with our team — we'll share these as soon as they are ready:") + "\n" + "\n".join(waiting))
	return "\n\n".join(parts)


def _inquiry_status_text(dealer: str) -> str:
	"""The dealer's latest inquiries, each with where it has got to in plain words. A portal, phone or WhatsApp
	inquiry alike: they are all the dealer's own."""
	from frappe.utils import formatdate

	rows = frappe.get_all(
		"Inquiry",
		filters={"dealer": dealer},
		fields=["name", "status", "date", "dealer_requested_quote", "linked_quotation", "linked_sales_order"],
		order_by="creation desc",
		limit_page_length=5,
	)
	if not rows:
		return _("We couldn't find any inquiries on your account yet. Send an item name to ask about it.")
	names = [row.name for row in rows]
	lines_by_inquiry: dict[str, list] = {}
	for line in frappe.get_all(
		"Inquiry Item",
		filters={"parent": ["in", names]},
		fields=["parent", "item", "custom_requested_style", "qty", "availability_status"],
		order_by="idx asc",
	):
		lines_by_inquiry.setdefault(line.parent, []).append(line)
	submitted = frappe.get_all(
		"Quotation",
		filters={"name": ["in", [r.linked_quotation for r in rows if r.linked_quotation] or [""]], "docstatus": 1},
		fields=["name", "valid_till"],
	)
	# An expired quotation cannot be confirmed, so its inquiry is not "Quotation ready".
	expired = {q.name for q in submitted if q.valid_till and getdate(q.valid_till) < getdate(today())}
	issued = {q.name for q in submitted} - expired
	out = []
	for row in rows:
		lines = lines_by_inquiry.get(row.name, [])
		first = lines[0] if lines else None
		what = ""
		if first:
			name = (frappe.get_cached_value("Item", first.item, "item_name") if first.item else first.custom_requested_style) or first.item
			what = f"{name}, {int(first.qty or 0)} boxes" + (f" {_('and')} {len(lines) - 1} {_('more')}" if len(lines) > 1 else "")
		if row.linked_sales_order or row.status == "Converted to Order":
			stage = _("Ordered") + (f" ({row.linked_sales_order})" if row.linked_sales_order else "")
		elif row.linked_quotation and row.linked_quotation in issued:
			stage = _("Quotation ready — reply *place order*")
		elif row.linked_quotation in expired:
			stage = _("Quotation expired — ask again for a new one")
		elif row.dealer_requested_quote:
			stage = _("Quotation requested — with our team")
		elif row.status in ("Rejected", "Closed", "Mapped to PO"):
			stage = _("Closed")
		else:
			stage = _("Open") + (f" ({_(first.availability_status)})" if first and first.availability_status else "")
		out.append(f"• {row.name} — {what} — {stage} ({formatdate(row.date, 'dd MMM')})")
	return _("Here are your latest inquiries:") + "\n" + "\n".join(out)


def _maybe_status_reply(dealer: str, text: str) -> bool:
	""""Where is my order / quotation / inquiry" (and the same in other words) is answered from the dealer's own
	records rather than left in silence. A quotation is checked first, then an inquiry: a message naming one is not
	about an order. True when handled."""
	text = _fix_typos(text)
	if _QUOTATION_WHERE_RE.search(text or ""):
		reply = _quotation_status_text(dealer)
	elif _INQUIRY_WHERE_RE.search(text or ""):
		reply = _inquiry_status_text(dealer)
	elif _ORDER_WHERE_RE.search(text or ""):
		reply = _order_status_text(dealer)
	else:
		return False
	_dispatch_auto_reply(dealer, reply, related_type="General")
	return True


def _quotation_ready_text(doc) -> str:
	"""An issued quotation as the chat shows it (the Flow's own message), and how to go on."""
	from dms_erp.comms.flow_api import _quotation_message

	text = _quotation_message(doc)
	for row in doc.items:
		# The Flow's message writes "name (code)"; for an item named by its own code that reads "X (X)".
		if (row.item_name or row.item_code) == row.item_code:
			text = text.replace(f"{row.item_code} ({row.item_code})", row.item_code)
	return text + "\n" + _("Reply *place order* to place the order against this quotation.")


def _note_quotation(dealer: str, item: dict, qty: float, inquiry: str, for_order: bool = False) -> str:
	"""Records a quotation request the way the dealer portal's "Ask for quotation" does (the inquiry is flagged,
	and Accounts get a draft quotation and a notice -- dealer_portal_api._request_quotation is that one core) and
	returns what the dealer is told. For an order the same request is made, and the dealer is told the order is
	confirmed once they have seen the quotation. Never says anything about price or stock until there is one."""
	from dms_erp.sales.dealer_portal_api import _request_quotation

	linked = frappe.db.get_value("Inquiry", inquiry, "linked_quotation")
	if linked:
		quotation = frappe.get_doc("Quotation", linked)
		if quotation.docstatus == 1 and quotation.status in ("Open", "Replied"):
			return _quotation_ready_text(quotation)
		return _("A quotation for {0} is already prepared. You can open it under Quotes in your dealer portal.").format(
			item["name"]
		)
	try:
		result = _request_quotation(dealer, inquiry)
	except (frappe.PermissionError, frappe.ValidationError):
		return _("We couldn't raise a quotation for that item here. Please contact us and we'll help.")
	after = " " + _("Once our team has shared it and you have seen it, reply *place order* with your PO number.") if for_order else ""
	if not result.get("first"):
		return (
			_("Your quotation request for {0} is already with our team (ref {1}). We'll share it as soon as it is ready.").format(
				item["name"], inquiry
			)
			+ after
		)
	if for_order:
		return (
			_("Noted — to place your order we first raise a quotation for {0} boxes of {1} (ref {2}).").format(
				int(qty), item["name"], inquiry
			)
			+ after
		)
	return _(
		"Noted — your quotation request for {0} boxes of {1} is with our team (ref {2}). We'll prepare it and share it with you."
	).format(int(qty), item["name"], inquiry)


_CANNOT_RAISE = {
	"quotation": "We couldn't raise a quotation for that item here. Please contact us and we'll help.",
	"order": "We couldn't take an order for that item here. Please contact us and we'll help.",
}


def _note_request(kind: str, dealer: str, item: dict, qty: float, inquiry: str) -> str:
	"""An order starts as a quotation, exactly as on the dealer portal: a draft for Pacific to review and
	submit, and the dealer confirms the order only after seeing it (_maybe_po_answer)."""
	return _note_quotation(dealer, item, qty, inquiry, for_order=(kind == "order"))


def _ask_or_note_request(dealer: str, text: str, kind: str) -> None:
	"""A quotation or order asked for with no item named in the message. With an item just discussed and a
	quantity (said now, or on its inquiry) it is recorded straight away; missing the quantity, that is asked; with
	no item at all, the item is asked. The answers come back through _maybe_quantity_answer /
	_maybe_reply_about_remembered_item (the quantity) and the normal item path (the item)."""
	texts = _REQUEST_TEXT[kind]
	item = _remembered_item(dealer)
	if kind == "order":
		issued = _issued_quotation(dealer, item["id"] if item else None)
		if issued:
			_ask_po_number(dealer, issued)
			return
	if not item:
		_dispatch_auto_reply(
			dealer, _(texts["item_ask"]) + " " + _("Send its name or code, and the number of boxes."), related_type="General"
		)
		return
	try:
		inquiry = _inquiry_for_reply(dealer, item["id"], _asked_quantity(text))
	except (frappe.PermissionError, frappe.ValidationError):
		_dispatch_auto_reply(dealer, _(_CANNOT_RAISE[kind]), related_type="General")
		return
	qty = _asked_quantity(text) or (_open_whatsapp_inquiry(dealer, item["id"]) or {}).get("qty") or 1
	if qty > 1:
		_dispatch_auto_reply(dealer, _note_request(kind, dealer, item, qty, inquiry["id"]), related_reference=inquiry["id"])
	else:
		_dispatch_auto_reply(dealer, _(texts["qty_ask"]).format(item["name"]), related_reference=inquiry["id"])


def _answer_request_quantity(dealer: str, item: dict, qty: int, kind: str) -> None:
	"""The quantity asked for by our "For the quotation/order, how many boxes..." -- recorded, not answered with stock."""
	try:
		inquiry = _inquiry_for_reply(dealer, item["id"], qty)
	except (frappe.PermissionError, frappe.ValidationError):
		_dispatch_auto_reply(dealer, _(_CANNOT_RAISE[kind]), related_type="General")
		return
	_dispatch_auto_reply(dealer, _note_request(kind, dealer, item, qty, inquiry["id"]), related_reference=inquiry["id"])


def _maybe_quantity_answer(dealer: str, text: str) -> bool:
	"""A bare number ("50") straight after our "How many boxes do you need?" is the answer to it, for the item
	just discussed. Only then: a bare number on its own is never read as a quantity (it may be a code, a date
	or a phone number). True when handled."""
	m = _BARE_QUANTITY_RE.fullmatch(text or "")
	qty = int(m.group(1)) if m else 0
	if qty <= 0:
		return False
	previous = _last_outbound_text(dealer)
	kind = _pending_request(dealer, "qty_marker")
	if not previous or (_QUANTITY_QUESTION not in previous and not kind):
		return False
	item = _remembered_item(dealer)
	if not item:
		return False
	if kind:
		_answer_request_quantity(dealer, item, qty, kind)
	else:
		_send_stock_reply(dealer, item, None, qty)
	return True


def _maybe_reply_about_remembered_item(dealer: str, text: str, intent: str | None) -> None:
	"""A message naming no item, answered about the item this dealer was last told about. Only three kinds
	of message qualify -- a stock/price question, a request for details ("show the details of this item")
	and a quantity ("i need 50 boxes"); anything else is left alone, as before."""
	qty = _asked_quantity(text)
	details = _wants_details(text)
	if intent not in AUTO_REPLY_INTENTS and not qty and not details:
		return
	item = _remembered_item(dealer)
	if not item:
		return
	kind = _pending_request(dealer, "qty_marker") if qty else None
	if kind:
		# The number answers our "For the quotation/order, how many boxes...": recorded as the request.
		_answer_request_quantity(dealer, item, qty, kind)
		return
	_send_stock_reply(dealer, item, intent, qty, details=details, asks_count=_asks_stock_count(text))


INQUIRY_REUSE_MINUTES = 60


def _open_whatsapp_inquiry(dealer: str, item: str) -> dict | None:
	"""The reusable inquiry _inquiry_for_reply would reuse ({inquiry, row_name, qty}), or None."""
	cutoff = add_to_date(now_datetime(), minutes=-INQUIRY_REUSE_MINUTES)
	rows = frappe.db.sql(
		"""
		select i.name as inquiry, ii.name as row_name, ii.qty as qty, i.dealer_requested_quote as quote_requested
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where i.dealer = %(dealer)s and i.source = 'WhatsApp' and i.status = 'Open'
			and ii.item = %(item)s and ii.damaged_stock = 0 and i.creation >= %(cutoff)s
			and (select count(*) from `tabInquiry Item` other where other.parent = i.name) = 1
		order by i.creation desc
		limit 1
		""",
		{"dealer": dealer, "item": item, "cutoff": cutoff},
		as_dict=True,
	)
	return rows[0] if rows else None


def _inquiry_for_reply(dealer: str, item: str, qty: float | None = None) -> dict:
	"""The Inquiry a stock reply is logged against. `qty` is what the dealer said, or None when they did not.

	- The same question again, or one that names no quantity, is the same inquiry (from the last
	  INQUIRY_REUSE_MINUTES): one conversation used to leave five for one item, each also mirrored to an
	  Opportunity, and staff had to read them to find it was one question.
	- The first quantity the dealer gives fills in the placeholder of 1 that "is it there?" left on it.
	- A different quantity is a different request and gets its own inquiry. Overwriting made the inquiry say
	  100 while the draft quotation made for it still said 40 (and lost the 40 altogether); once a quotation has
	  been asked for, an inquiry is never changed.

	Only a single-line inquiry this channel made is reused: a portal or phone inquiry, or one with other items
	on it, is not ours to change. Past the hour it is a new question and gets its own."""
	from dms_erp.sales.inquiry_api import _create_inquiry
	from dms_erp.warehouse.utils import total_stock_for_item

	existing = _open_whatsapp_inquiry(dealer, item)
	have = (existing.qty or 0) if existing else 0
	if existing and (qty is None or have == qty):
		return {"id": existing.inquiry}
	if existing and have <= 1 and not existing.quote_requested and qty and qty > 1:
		on_hand = total_stock_for_item(item)
		status = "Out of Stock" if on_hand <= 0 else "Available" if on_hand >= qty else "Partially Available"
		frappe.db.set_value("Inquiry Item", existing.row_name, {"qty": qty, "availability_status": status})
		return {"id": existing.inquiry}
	return _create_inquiry(dealer=dealer, item=item, qty=qty or 1, source="WhatsApp")


def _send_stock_reply(
	dealer: str,
	item: dict,
	intent: str | None,
	qty: int | None = None,
	details: bool = False,
	for_request: str | None = None,
	asks_count: bool = False,
) -> None:
	"""The stock reply for a resolved item, and the Inquiry it logs -- shared by a message that names the
	item and one that refers back to it. `qty` is set only when the dealer named a quantity; `details`
	when they asked for the item's details, which is answered with those instead of the one-line stock
	figure. Details still log the Inquiry: it is what lets a following "i need 50 boxes" find the item."""
	from dms_erp.warehouse.utils import available_to_promise

	try:
		inquiry = _inquiry_for_reply(dealer, item["id"], qty)
	except (frappe.PermissionError, frappe.ValidationError):
		# Not in this dealer's assigned catalog, or no longer sellable -- can't
		# confidently auto-reply "yes it's available" here either.
		return

	# The dealer portal's own figure (damaged and display stock, and boxes held for other dealers' open
	# orders, taken off), and only said as available or not -- plus how many when that is less than they asked.
	# Whole boxes only: 0.4 of a box is not on offer, and counting it as "available" produced "only 0 boxes".
	available = math.floor(available_to_promise(item["id"]))
	if for_request:
		if qty:
			_dispatch_stock_reply(
				dealer, _note_request(for_request, dealer, item, qty, inquiry["id"]), related_reference=inquiry["id"]
			)
		else:
			state = _("{0} is available.") if available > 0 else _("{0} is currently out of stock.")
			_dispatch_stock_reply(
				dealer,
				state.format(item["name"]) + " " + _(_REQUEST_TEXT[for_request]["qty_ask"]).format(item["name"]),
				related_reference=inquiry["id"],
			)
		return
	if details and not qty:
		_dispatch_stock_reply(dealer, _item_details_text(item, available), related_reference=inquiry["id"])
		return
	is_price_check = intent == "price_check"
	if available > 0:
		rate = None
		if is_price_check and _whatsapp_price_reply_enabled():
			from dms_erp.pricing.api import get_price_for_dealer

			rate = get_price_for_dealer(item["id"], dealer)

		if qty:
			# The dealer named a quantity (said about the item just discussed), so the answer is about
			# that quantity. Free text cannot take an order, hence the pointer. Rounded down: a box that
			# is not fully there is not offered.
			if available >= qty:
				reply = _("{0}: {1} boxes are available. Reply *quotation* to get a quotation for them.").format(
					item["name"], int(qty)
				)
			else:
				reply = _(
					"{0}: only {1} boxes are available — short of the {2} boxes you asked for. Reply *quotation* for a quotation for what is available."
				).format(item["name"], int(available), int(qty))
		elif rate is not None:
			reply = _("{0} is available at ₹{1} per box. {2}").format(item["name"], f"{rate:,.0f}", _("How many boxes do you need?"))
		elif asks_count:
			# "how many are available?" -- we say available or not, never the count, so say that instead of
			# repeating the bare question as though it had not been asked.
			# Ends on the quantity question itself: that is what a bare "50" sent next is read against.
			reply = _("{0} is available. We don't share stock counts here, but we'll confirm that much is available. {1}").format(
				item["name"], _QUANTITY_QUESTION
			)
		else:
			reply = _("{0} is available. {1}").format(item["name"], _("How many boxes do you need?"))
			if is_price_check:
				reply += " " + _("Price depends on order details — let us know and we'll share a quotation.")
	else:
		lead_time = item.get("leadTimeDays")
		# Parity with flow_api.get_item_info's own out-of-stock reply, which has
		# always shown this -- the free-text path simply never did. Pure data
		# surfacing, no judgment call, so unlike everything else below it needs
		# no WhatsApp Settings toggle.
		lead_time_line = (
			" " + _("Expected lead time: {0} day{1}.").format(int(lead_time), "" if lead_time == 1 else "s")
			if lead_time
			else ""
		)

		if lead_time and _whatsapp_lead_time_routing_enabled():
			# A known wait is a concrete reason to route to a faster option right
			# away rather than making the dealer ask first and wait a second
			# round-trip for the name -- see flow_api._alt_item_suggestion's own
			# docstring for the matching/visibility/stock checks this reuses
			# as-is (staff-curated link first, smart match as its fallback).
			from dms_erp.comms.flow_api import _alt_item_suggestion

			alt = _alt_item_suggestion(dealer, item)
			if alt:
				reply = _(
					"{0} is currently out of stock.{1} {2} is in stock now and a close match — want that instead?"
				).format(item["name"], lead_time_line, alt)
			else:
				reply = _("{0} is currently out of stock.{1} We'll notify you as soon as it's back.").format(
					item["name"], lead_time_line
				)
		elif item.get("altItemId") or _has_smart_alternative(dealer, item):
			# Only invite the question when there's actually an alternative to
			# answer it with -- a staff-curated Item Alternative link, or (once a
			# site opts into WhatsApp Settings' smart-alternatives toggle) a
			# catalog item sharing enough attributes to clear its own configured
			# confidence bar; see _has_smart_alternative's own docstring. A dealer
			# can still ask for one unprompted even without this invitation --
			# _maybe_follow_up_reply's own _OUT_OF_STOCK_MARKER matches every
			# variant here, since all three share the "is currently out of stock"
			# wording.
			reply = _(
				"{0} is currently out of stock.{1} We'll notify you as soon as it's back — let us know if you'd "
				"like us to check alternatives."
			).format(item["name"], lead_time_line)
		else:
			reply = _("{0} is currently out of stock.{1} We'll notify you as soon as it's back.").format(
				item["name"], lead_time_line
			)

	_dispatch_stock_reply(dealer, reply, related_reference=inquiry["id"])


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook_status_update(secret: str, message: str, status: str):
	"""Called by the WhatsApp middleware with a real delivery receipt for an outbound
	message (Sent -> Delivered -> Read, or Failed)."""
	verify_webhook_secret(secret)

	doc = frappe.get_doc("WhatsApp Message", message)
	if doc.direction != "Outbound":
		frappe.throw(_("Delivery receipts only apply to outbound messages."), frappe.ValidationError)

	doc.status = status
	doc.save(ignore_permissions=True)
	return _serialize(doc)
