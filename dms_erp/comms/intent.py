"""LLM-based classification for inbound WhatsApp messages — deliberately not a
hand-maintained keyword dictionary. Dealer messages are free-form and often Hinglish/
transliterated ("stock hai kya", "milega kya", "available h?"), and no fixed keyword
list keeps up with real phrasing; an LLM classification call generalizes across
phrasing the way a dictionary never can.

Two classifiers share the same provider dispatch (_call_llm/_call_anthropic/
_call_gemini) and never-raises contract, only their system prompt and expected JSON
shape differ:

  classify_message      -- the main one: free text -> intent + a raw item mention.
                            comms.api._maybe_auto_reply's own entry point. A bare
                            product name/code with no question wording at all
                            ("GVT-6013", no "stock hai kya" attached) still counts
                            as availability_check -- client feedback: going silent
                            on a dealer who only typed a product name is worse than
                            assuming they meant to ask about it. A vague product
                            NEED with no specific item named ("tiles for my
                            bathroom") is its own intent, category_inquiry --
                            comms.api._maybe_auto_reply asks a clarifying question
                            for that one rather than resolving an item, since
                            there's no name/code to resolve at all. Asking for a
                            BETTER price than normal ("discount milega kya") is
                            discount_request, distinct from price_check (which
                            just asks what the price is) -- comms.api replies
                            with the real, flat discount-approval policy for
                            that one, never a negotiated number.
  classify_affirmation  -- a dealer's reply after our own out-of-stock message
                            -> yes/no/unclear. comms.api._maybe_follow_up_reply's
                            entry point: covers both a "yes"/"proceed"/"haan"/etc.
                            answer to our own "check alternatives" offer, and the
                            dealer asking for one unprompted in their own words --
                            same reasoning as classify_message's own: no
                            hardcoded word list keeps up with how dealers
                            actually answer.

Neither classifier answers "is it in stock" or "what's the price" itself, and
classify_affirmation doesn't decide what an alternative item even is -- that always
stays a deterministic DB lookup in comms.api's own auto-reply path (catalog.api.
resolve_item_mention/_get_alt_item + warehouse.utils.total_stock_for_item), the same
way sales.inquiry_api._create_inquiry derives status from real on-hand qty rather
than guessing. A classification mistake here means "the bot didn't understand" (the
message is left inbound-unreplied for a human), never "the bot told a dealer
something confidently wrong" — see _parse_intent_response/_parse_affirmation_response's
strict validation, which refuses anything that doesn't match the expected shape
rather than trying to salvage a partial/malformed response.

Two providers, chosen by `dms_erp_llm_provider` in site_config.json ("anthropic" or
"gemini"; anything else — or missing config for the selected provider — disables
auto-classification and every inbound message just waits for a human, exactly like
before this module existed):

  dms_erp_llm_provider          -- "anthropic" or "gemini"
  dms_erp_anthropic_api_key     -- Anthropic API key
  dms_erp_anthropic_model       -- defaults to "claude-haiku-4-5" (cheap, fast --
                                     classification doesn't need a frontier model)
  dms_erp_gemini_api_key        -- Google AI Studio / Gemini API key
  dms_erp_gemini_model          -- defaults to "gemini-2.5-flash"; verify this is
                                     still a live model id for your account before
                                     relying on it (not verified live in this repo's
                                     dev environment — network access to Google's own
                                     docs was blocked here; Gemini model ids change
                                     more often than Anthropic's, so this is the one
                                     part of this module most likely to need a
                                     site_config update rather than a code change)

Raw HTTP via `requests`, matching comms.whats91's existing pattern — not the
provider SDKs, to avoid adding two more pip dependencies to a Frappe bench for one
small classification call. Both provider calls follow whats91.py's own contract:
never raise, log and return None on any failure (missing config, network error, bad
response, unparseable/invalid JSON) so an LLM outage or misconfiguration never breaks
the inbound webhook — it just quietly stops auto-replying, same as a whats91 outage
never breaks request_otp.
"""

import json

import frappe
import requests

_REQUEST_TIMEOUT_SECONDS = 15

VALID_INTENTS = {
	"availability_check",
	"price_check",
	"category_inquiry",
	"discount_request",
	"order_request",
	"quotation_request",
	"order_status",
	"quotation_status",
	"inquiry_status",
	"other",
}

_SYSTEM_PROMPT = (
	"You classify a single inbound WhatsApp message from a tile dealer to a distributor. "
	"Reply with ONLY a JSON object, no other text, matching exactly this shape: "
	'{"intent": "availability_check" | "price_check" | "category_inquiry" | "discount_request" | '
	'"order_request" | "quotation_request" | "order_status" | "quotation_status" | "inquiry_status" | '
	'"other", "item_mention": string or null}. '
	'"availability_check" is any question about whether/how much stock is available, in any '
	'language or transliteration (e.g. Hindi/Hinglish like "stock hai kya", "available h", '
	'"milega kya") -- ALSO classify it as "availability_check" when the message is JUST an item '
	'name, code, or product description with no question wording at all (e.g. "SVV Matt Lux '
	'Diamond Sky 600x1200 GVT", "GVT-6013"): a dealer messaging a distributor with nothing but a '
	'product name is implicitly asking whether it is available, not making idle conversation -- '
	'going silent on a named product is worse than assuming they meant to ask about it. '
	'"order_request" is the dealer wanting to buy / book / go ahead with an order, in ANY wording -- '
	'"place order", "proceed", "go ahead", "book it", "confirm", "send it", "I will take it", "order karo", '
	'"bhej do" -- not a question about an order that already exists (where is it, its status, cancelling it). '
	'"quotation_request" is asking for a quotation / quote / estimate / proforma to be made or sent, in any '
	'wording ("send me a quote", "estimate bhejo"), not asking where an earlier one is. For both, '
	'item_mention is the item named, if any, otherwise null. '
	'"order_status" / "quotation_status" / "inquiry_status" is the dealer asking where an order, quotation or '
	'inquiry they ALREADY made is, when it will come, or what happened to it, in any wording, language or '
	'spelling ("when will I receive my quotaion?", "mera order kab aayega", "any update on my enquiry"); also a '
	'request to list them. It is not a request to make a new one. item_mention is null for these. '
	'"price_check" is asking WHAT the price/rate is. "discount_request" is different: asking for a '
	"BETTER price than whatever they'd normally get -- a discount, a lower rate, negotiating, "
	'"best price", "final price", "kuch kam karo", "discount milega kya", "thoda rate kam karo" -- '
	'classify this even when it\'s phrased as a plain question, and even together with a price_check '
	'in the same message (a dealer asking "price kya hai, aur discount milega?" is discount_request, '
	'not price_check -- the discount ask is the more specific, more actionable classification). '
	'"category_inquiry" is a real product need with NO specific item, series, code or model named at '
	"all -- only a general category, room/usage, or style/size/finish preference (e.g. \"need tiles "
	'for my bathroom", "kuch matte finish me dikhao", "looking for something in 600x600", "any good '
	'options for a kitchen floor") -- the dealer is browsing, not asking about one named product; '
	"don't confuse this with the bare-name case above, which always names an actual product/model. "
	'Use "other" only when no product need is expressed at all (complaints, payment talk, greetings, '
	'unrelated chat) — when a real product IS named, prefer "availability_check" over "other" or '
	'"category_inquiry" even without explicit question wording; when only a vague need is expressed, '
	'prefer "category_inquiry" over "other". item_mention is the exact substring of the message that '
	"names the item/product/code being asked about, copied verbatim and unmodified (also filled in "
	"for discount_request when an item is named, e.g. \"GVT-6013 pe discount milega kya\"), or, for "
	'category_inquiry, the substring describing the category/room/style need (e.g. "tiles for my '
	'bathroom"); null if none of those apply. Only ever return the JSON object, nothing else.'
)


def _parse_intent_response(raw_text: str) -> dict | None:
	"""Strict on purpose — anything that doesn't match the exact expected shape is
	treated as "couldn't classify" (None), not coerced into a best guess."""
	try:
		parsed = json.loads((raw_text or "").strip())
	except ValueError:
		return None
	if not isinstance(parsed, dict):
		return None

	intent = parsed.get("intent")
	if intent not in VALID_INTENTS:
		return None

	item_mention = parsed.get("item_mention")
	if item_mention is not None and not isinstance(item_mention, str):
		return None

	return {"intent": intent, "item_mention": item_mention}


def _call_anthropic(text: str, api_key: str, model: str, system_prompt: str) -> str | None:
	"""Raw call only -- returns the model's raw text reply, or None for every
	"can't trust this" case (request error, non-200, unexpected response shape).
	Parsing that raw text into a structured result is each caller's own job
	(_parse_intent_response / _parse_affirmation_response) -- shared here because
	the HTTP mechanics are identical across every classifier in this module, only
	the system prompt and the expected JSON shape differ."""
	try:
		response = requests.post(
			"https://api.anthropic.com/v1/messages",
			headers={
				"x-api-key": api_key,
				"anthropic-version": "2023-06-01",
				"content-type": "application/json",
			},
			json={
				"model": model,
				"max_tokens": 200,
				"system": system_prompt,
				"messages": [{"role": "user", "content": text}],
			},
			timeout=_REQUEST_TIMEOUT_SECONDS,
		)
	except requests.RequestException as e:
		frappe.logger().error(f"Anthropic classification failed (request error): {e}")
		return None

	if response.status_code != 200:
		frappe.logger().error(f"Anthropic classification failed: HTTP {response.status_code} | {response.text[:500]}")
		return None

	try:
		body = response.json()
		return next(block["text"] for block in body["content"] if block.get("type") == "text")
	except (ValueError, KeyError, StopIteration):
		frappe.logger().error(f"Anthropic classification: unexpected response shape | {response.text[:500]}")
		return None


def _call_gemini(text: str, api_key: str, model: str, system_prompt: str) -> str | None:
	"""Raw call only -- see _call_anthropic's own docstring for why."""
	try:
		response = requests.post(
			f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
			headers={"x-goog-api-key": api_key, "content-type": "application/json"},
			json={
				"systemInstruction": {"parts": [{"text": system_prompt}]},
				"contents": [{"role": "user", "parts": [{"text": text}]}],
				"generationConfig": {"responseMimeType": "application/json"},
			},
			timeout=_REQUEST_TIMEOUT_SECONDS,
		)
	except requests.RequestException as e:
		frappe.logger().error(f"Gemini classification failed (request error): {e}")
		return None

	if response.status_code != 200:
		frappe.logger().error(f"Gemini classification failed: HTTP {response.status_code} | {response.text[:500]}")
		return None

	try:
		body = response.json()
		return body["candidates"][0]["content"]["parts"][0]["text"]
	except (ValueError, KeyError, IndexError):
		frappe.logger().error(f"Gemini classification: unexpected response shape | {response.text[:500]}")
		return None


def _call_llm(text: str, system_prompt: str) -> str | None:
	"""Shared provider dispatch for every LLM-based classifier in this module --
	same config keys, same never-raises contract, whatever the system prompt.
	Returns the model's raw text, or None for every "can't trust this" case
	(provider not configured, unreachable, bad response shape)."""
	provider = frappe.conf.get("dms_erp_llm_provider")

	if provider == "anthropic":
		api_key = frappe.conf.get("dms_erp_anthropic_api_key")
		if not api_key:
			frappe.logger().warning("dms_erp_llm_provider is 'anthropic' but dms_erp_anthropic_api_key is not configured.")
			return None
		model = frappe.conf.get("dms_erp_anthropic_model") or "claude-haiku-4-5"
		return _call_anthropic(text, api_key, model, system_prompt)

	if provider == "gemini":
		api_key = frappe.conf.get("dms_erp_gemini_api_key")
		if not api_key:
			frappe.logger().warning("dms_erp_llm_provider is 'gemini' but dms_erp_gemini_api_key is not configured.")
			return None
		model = frappe.conf.get("dms_erp_gemini_model") or "gemini-2.5-flash"
		return _call_gemini(text, api_key, model, system_prompt)

	# Not configured at all -- every inbound message just waits for a human, same as
	# before this module existed. Not an error: a site with no LLM key set is a
	# perfectly valid, deliberate configuration.
	return None


def classify_message(text: str) -> dict | None:
	"""Returns {"intent": ..., "item_mention": ...} or None. None covers every "can't
	trust this" case alike — provider not configured, unreachable, or a response we
	couldn't parse/validate — callers must treat it as "leave this message for a
	human", never as "no item mentioned"."""
	if not text or not text.strip():
		return None
	raw_text = _call_llm(text, _SYSTEM_PROMPT)
	return _parse_intent_response(raw_text) if raw_text is not None else None


_AFFIRMATION_SYSTEM_PROMPT = (
	"You read a single WhatsApp reply from a tile dealer, sent right after a distributor "
	"told them an item is out of stock (and sometimes separately offered to check for an "
	"alternative item). Reply with ONLY a JSON object, no other text, matching exactly this "
	'shape: {"answer": "yes" | "no" | "unclear"}. "yes" covers two cases: (1) a clear '
	'affirmative to the distributor\'s own offer, in any language or transliteration (e.g. '
	'"yes", "ok", "sure", "proceed", "go ahead", "haan", "theek hai", "sahi hai"), and (2) '
	"the dealer asking on their own, in their own words, whether any alternative/other item "
	'is available, even if the distributor never explicitly offered one (e.g. "any other '
	'alternate items?", "kuch aur option hai kya", "do you have something else?", "what else '
	'is available?"). "no" covers any clear negative or decline, in any language (e.g. "no", '
	'"nahi", "mat karo", "rehne do", "not needed"). Use "unclear" for anything else -- a '
	"different, unrelated question, a greeting, a complaint, something ambiguous -- when in "
	'doubt, prefer "unclear" rather than guessing. Only ever return the JSON object, nothing '
	"else."
)


def _parse_affirmation_response(raw_text: str) -> str | None:
	try:
		parsed = json.loads((raw_text or "").strip())
	except ValueError:
		return None
	if not isinstance(parsed, dict):
		return None
	answer = parsed.get("answer")
	return answer if answer in ("yes", "no") else None


def classify_affirmation(text: str) -> str | None:
	"""Classifies a dealer's reply after our own out-of-stock message as wanting
	an alternative, not wanting one, or neither -- used by comms.api.
	_maybe_follow_up_reply. Covers both an explicit "yes"/"proceed"/"haan"/
	"theek hai"/etc. answer to our own "check alternatives" offer, and the
	dealer asking for one unprompted in their own words ("any other alternate
	items?", "kuch aur option hai kya") -- both read as "yes" here, since
	either way the dealer wants the same thing checked. Deliberately not a
	hardcoded word list: dealers reply in English, Hindi, Hinglish, and with
	far more phrasings than a plain yes/no -- a fixed list can never keep up,
	the same reasoning this module's own docstring already gives for not
	using a keyword dictionary for the main intent classification either.
	Returns "yes"/"no"/None (never raises) -- None covers "not configured",
	"unreachable", "doesn't parse", and a genuine "unclear" answer alike, since
	a caller must treat all of those as "don't guess" the same way."""
	if not text or not text.strip():
		return None
	raw_text = _call_llm(text, _AFFIRMATION_SYSTEM_PROMPT)
	return _parse_affirmation_response(raw_text) if raw_text is not None else None


_INVITE_REPLY_SYSTEM_PROMPT = (
	"A tile distributor just sent a dealer a WhatsApp message, and the dealer has replied. You are given both, as "
	'"Our message: ..." and "Dealer reply: ...". Reply with ONLY a JSON object, no other text, exactly this shape: '
	'{"answer": "order" | "quotation" | "no" | "unclear"}. '
	'"order" -- the dealer wants to go ahead and buy / place the order, in ANY wording or language ("order this", '
	'"book it", "send it", "I\'ll take it", "proceed", "place", "haan kar do", "bhej do"). If our message showed a '
	"quotation and offered to place the order against it, any agreement is \"order\". "
	'"quotation" -- the dealer wants a quotation / quote / price document made or sent. If our message only offered '
	'a quotation, any agreement ("yes", "ok", "go ahead") is "quotation". '
	'"no" -- they decline or want to stop, in any wording. '
	'"unclear" -- anything else: a new question, another item, a complaint, chat. When in doubt use "unclear" '
	"rather than guessing. Only ever return the JSON object, nothing else."
)


def classify_invite_reply(text: str, our_message: str) -> str | None:
	"""What a dealer's reply means, read against the message of ours it answers: "order", "quotation" or "no"
	(None for unclear, and for every "can't trust this" case, as with the other classifiers). It replaces a list
	of accepted words: a dealer answering "Reply *quotation*..." can say "order this", "bhej do" or something
	nobody thought of, and the meaning comes from our own message plus theirs."""
	if not text or not text.strip() or not our_message:
		return None
	raw_text = _call_llm(f"Our message: {our_message}\nDealer reply: {text}", _INVITE_REPLY_SYSTEM_PROMPT)
	try:
		answer = json.loads((raw_text or "").strip()).get("answer")
	except (ValueError, AttributeError):
		return None
	return answer if answer in ("order", "quotation", "no") else None
