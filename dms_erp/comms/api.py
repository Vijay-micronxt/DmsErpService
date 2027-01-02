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

import frappe
from frappe import _
from frappe.utils import cint, get_datetime, get_system_timezone, now_datetime

from dms_erp.comms.intent import classify_affirmation, classify_message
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
	from dms_erp.warehouse.utils import total_stock_for_item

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
	in_stock = [c for c in candidates if total_stock_for_item(c["id"]) > 0]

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

	from dms_erp.catalog.api import resolve_item_by_name, resolve_item_mention
	from dms_erp.sales.inquiry_api import _create_inquiry
	from dms_erp.warehouse.utils import total_stock_for_item

	classification = classify_message(text)
	if not classification:
		return
	if classification["intent"] == "category_inquiry":
		if _whatsapp_category_inquiry_enabled():
			_dispatch_auto_reply(dealer, _category_clarifying_question(dealer), related_type="General")
		return
	if classification["intent"] == "discount_request":
		if _whatsapp_discount_policy_explanation_enabled():
			_dispatch_auto_reply(dealer, _discount_policy_explanation(dealer), related_type="General")
		return
	if classification["intent"] not in AUTO_REPLY_INTENTS:
		return
	mention = classification.get("item_mention")
	if not mention:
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

	try:
		inquiry = _create_inquiry(dealer=dealer, item=item["id"], qty=1, source="WhatsApp")
	except (frappe.PermissionError, frappe.ValidationError):
		# Not in this dealer's assigned catalog, or no longer sellable -- can't
		# confidently auto-reply "yes it's available" here either.
		return

	on_hand = total_stock_for_item(item["id"])
	is_price_check = classification["intent"] == "price_check"
	if on_hand > 0:
		rate = None
		if is_price_check and _whatsapp_price_reply_enabled():
			from dms_erp.pricing.api import get_price_for_dealer

			rate = get_price_for_dealer(item["id"], dealer)

		if rate is not None:
			reply = _(
				"{0} is in stock ({1} boxes available) at ₹{2} per box. Let us know if you'd like to confirm the order."
			).format(item["name"], int(on_hand), f"{rate:,.0f}")
		else:
			reply = _(
				"Good news — {0} is back in stock ({1} boxes available). Let us know if you'd like to confirm the order."
			).format(item["name"], int(on_hand))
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

	_dispatch_auto_reply(dealer, reply, related_reference=inquiry["id"])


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
