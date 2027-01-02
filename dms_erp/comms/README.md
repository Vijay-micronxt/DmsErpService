# Comms

Phase 7: WhatsApp communication hooks. Implemented.

**WhatsApp Message** (`api.py`, `doctype/whatsapp_message`) — a genuine custom
doctype. Frappe's own `Communication` doctype is the nearest built-in and was
considered, but its `status` vocabulary (Open/Closed/Replied — thread-handling
state) doesn't model WhatsApp's delivery-receipt states (Sent/Delivered/Read/
Failed), and "WhatsApp" isn't a stock `communication_medium` option on a doctype
shared by unrelated core features — extending it would mean customizing a
widely-used shared doctype rather than modeling Pacific's own lifecycle.

The real WhatsApp Business API send/receive integration is middleware-side per
the BRD — this module is the system of record only: it logs the thread, lets
staff trigger an outbound send, and exposes a webhook contract
(`webhook_inbound_message`, `webhook_status_update`) for that (not-yet-built)
middleware to post inbound messages and real delivery receipts back. There's no
fake "Delivered after 1.2s" timeout like the frontend's UI-only simulation — a
real status progression can only come from the actual transport layer.

One exception: `_maybe_auto_reply`'s availability/price reply (the only path
that's always a direct, immediate reply to a dealer's own just-received inbound
message, so it's always inside WhatsApp's free-form session window) now sends
for real via `whats91.send_text_message`, logging `Sent`/`Failed` based on the
actual outcome. Every other caller of `_send_message` — staff-triggered sends,
and the rest of the bot engine in `flow_api.py` — is still log-only, waiting on
the middleware above. A site can turn that one real send back off (falling
back to the old log-only behavior, still logged as `Failed`) via **WhatsApp
Settings → Send the Availability/Price Auto-Reply on WhatsApp**, on by
default.

`classify_message` treats a bare item name/code with no question wording at
all (a dealer messaging nothing but "SVV Matt Lux Diamond Sky 600x1200 GVT")
as an `availability_check`, same as an explicit "stock hai kya" — client
feedback, Dec 2026: going silent on a dealer who only typed a product name is
worse than assuming they meant to ask about it.

A message that names no item is read as being about the item this dealer was last told about, for
`LAST_ITEM_MEMORY_MINUTES` (30) after that reply (`_remembered_item`). Nothing is stored for it: every stock
reply is logged against the Inquiry it made, and that Inquiry's line is the item. Only two kinds of message
use it -- a stock/price question ("show the details of this item") and a number followed by a unit word
("i need 50 boxes"; a bare number is never a quantity). The quantity form is answered about that quantity
(available, or short of it), logs the Inquiry at that quantity, and offers only "quotation" -- "place order" is offered for the first time on the quotation itself (an order needs a submitted quotation and a PO number first); a fractional box is not counted (0.4 of a box reads as out of stock, never "only 0 boxes"). Anything else ("yes") is left
alone, and with no recent item nothing is guessed. The window is a constant, not a WhatsApp Settings field: an older "50 boxes" is as likely to be
about something else, and a quantity put on the wrong item is worse than no reply.

Two more messages that used to get silence are answered. A request for an item's details (the wording
`details`/`specs`/`info`, matched directly so it does not depend on how the classifier reads it) gets
`_item_details_text` -- the catalog facts and whether it is available, never a price, a stock count, batches or a bay --
whether the item is named or is the remembered one. A dealer saying they confirm or want to place an order
(`_maybe_confirm_order_reply`) is told how to place it in the Flow, since free text cannot take one: the
explicit wording is matched directly (a question or a status word excludes it), and a plain yes only counts
straight after a reply of ours that invited an order, at most four words, read by `classify_affirmation`
-- so a message after a stock reply does not cost an LLM call just to find out it is not a yes.

A stock reply is logged against the dealer's still-open WhatsApp inquiry for that item from the last
`INQUIRY_REUSE_MINUTES` (60), not a new one each time (`_inquiry_for_reply`): one conversation used to leave
five inquiries (and five Opportunities) for one question. The same question again, or one that names no
quantity, is the same inquiry; the first quantity the dealer gives fills in the placeholder of 1 that "is it
there?" left (and re-works its availability status, which reorder planning reads as missed demand); a
different quantity is a different request and gets its own inquiry, so an earlier one is never overwritten. An
inquiry a quotation was asked for is never changed: its draft quotation was made from it. Only a single-line
inquiry this channel made is touched. The reply for an item in stock now
says "is available": "back in stock" claimed a restock that had not happened (the staff-sent
"Item available" template, which really is one, keeps it).

Free-text stock replies say only whether an item is available, never how many -- like the dealer portal,
and from the same figure (`warehouse.utils.available_to_promise`: damaged and display stock and boxes held for
other dealers' open orders taken off). A number appears only when it is less than the quantity the dealer
named ("only 30 boxes are available -- short of the 50 you asked for"). The Flow's item lookup
(`flow_api.get_item_info`) still lists batches with their quantities, as the client asked for it.

"Where is my order" and "where is my quotation" (and the same in other words) are answered from the dealer's
own records (`_maybe_status_reply`): the latest three orders with their stage -- the one vocabulary this app
uses for order and delivery -- and, for a quotation, the newer of one still being prepared for them and the
latest issued one. A draft (staff work in progress) is never shown. "List my inquiries" / "what happened to
my enquiries" (`_inquiry_status_text`) lists the latest five with a plain stage each -- open (and whether it can be
supplied), quotation requested, quotation ready, ordered, closed; asking to make an enquiry is not asking about
one, and gets no list.

A quotation is asked for in the chat the way the dealer portal asks for one: `sales.dealer_portal_api.
_request_quotation`, the unguarded core split out of the portal's `request_quotation` so both record it by the
same steps (the inquiry is flagged, Accounts get a draft quotation and a notice). What is missing is asked first
-- the item ("Which item would you like a quotation for?"), then the quantity ("For the quotation, how many
boxes of X do you need?") -- each question is read back off our own last message, so no state is stored. The
request reuses the chat's open WhatsApp inquiry (`_inquiry_for_reply`), so a quotation never adds a second one.

An order asked for in the chat ("place order", "create order", "order karna hai") follows the dealer
portal: it starts as a quotation request (`_request_quotation`, above), so Pacific gets a DRAFT quotation in
the ERP to review and submit, and the dealer is told to reply *place order* once they have seen it. Once
Pacific has submitted it, "where is my quotation" shows it in full (the Flow's own `_quotation_message`), and
*place order* (`_issued_quotation` finds the dealer's newest open, in-date quotation -- for the item being
discussed when there is one) asks for the PO number. The very next message, if it has a digit in it, is taken
as the PO number and places the order through `flow_api._accept_whatsapp_quotation` -- the Flow's own PO
step, so the credit-limit gate and the rule that nothing raw from ERPNext reaches a dealer are the same; here
its reply is also really sent (the Flow leaves that to whats91). "cancel" or anything without a digit creates
nothing. Nothing these replies say sends the dealer to the Flow's Menu, which is the Flow's own business and
may not be running.

Item resolution tries `catalog.api.resolve_item_mention` first (the dealer's
own private code), then falls back to `resolve_item_by_name`'s `"matched"`
status only (a confident single hit by code-substring or fuzzy name match) —
"do you have `<full item name>`?" is at least as common as typing a private
code. Never its `"ambiguous"` candidates list, though, unlike `flow_api.
get_item_info`'s own use of the same function: there, a close-but-not-
confident match can ask the dealer to confirm/retype on their next turn; here
there's no such turn to ask it on. But once `classify_message` was already
confident enough to call this a real stock/price question, failing to resolve
the item (no match, or only an ambiguous one) no longer means total silence —
a short clarifying reply goes out instead, asking for the item code or the
full product name (status `"General"`, no Inquiry created — there's no
confidently-identified item to log one against). Same client feedback as
above: asking is better than nothing.

A message with no specific item/code/model named at all, only a general
category, room/usage, or style/size/finish need ("tiles for my bathroom",
"kuch matte finish me dikhao") — `classify_message`'s own `category_inquiry`
intent, distinct from a bare item name (which still counts as
`availability_check` above) — gets its own treatment once a site opts into
**WhatsApp Settings → Ask a Clarifying Question on a Vague Product Need**
(off by default; falls through to today's silent "not in AUTO_REPLY_INTENTS"
behavior when off). `_category_clarifying_question` asks for a category,
size or finish, listing this dealer's own real Item Group names
(`catalog.api._dealer_catalog_vocabulary` — never a fixed/global list, so it
only ever offers something this dealer can actually order). A reply
mentioning any of this dealer's own real categories/sizes/finishes
(`_maybe_category_follow_up`, checked the same cheap-marker way
`_maybe_follow_up_reply` checks for an out-of-stock answer, and deliberately
not a second LLM call — matched as a plain substring against real catalog
values, never guessed) gets a short list of real, in-stock matching items
(`catalog.api.list_all_products`, scoped to this dealer's own catalog) —
still **never a price** (same policy as every other auto-reply path here),
and never more than 5 at once. Recognizing nothing in the reply at all (the
dealer named a specific item instead of answering the question) falls
through to the normal item-resolution pipeline for that same message, exactly
as a fresh one — this never swallows a message it can't make sense of.

A dealer asking for a **better** price than normal ("discount milega kya",
"best price do") — `classify_message`'s own `discount_request` intent,
distinct from `price_check` (which just asks what the price *is*) — gets its
own reply once a site opts into **WhatsApp Settings → Explain the Discount
Policy When a Dealer Asks for a Better Rate** (off by default; same silent
fallback as any other unrecognized message when off).
`_discount_policy_explanation` names the dealer's own real price list/tier
(`pricing.api.get_dealer_price_list`) and explains the real, existing flat
policy — any discount beyond their own rate needs a quick review by Pacific's
team (`approvals.api._discount_approval_threshold_pct`, 0% by default: BRD
C.7.3's "even a one-rupee change" needs approval) — **never a number the bot
states, implies, or negotiates itself**. Client decision, Dec 2026: explain
today's actual flat policy, not design a new per-item/per-tier discount-cap
structure first — that would be a bigger change to the pricing model itself
(affecting the staff-side quotation builder too), separate from this one
WhatsApp-facing explanation. The reply also never cites the configured
threshold number itself, since there's no WhatsApp-side mechanism to
self-apply a discount at all today (`flow_api.create_whatsapp_quotation`
always prices at `markup_pct=0`, no discount lever in that call) — quoting a
percentage here would imply an action this channel can't actually take.

`flow_api.get_item_info`'s own in-stock reply explains batch/quantity
guidance in plain language rather than just concatenating a list — "Batch
A030 alone covers your 20 boxes" instead of a bare "we suggest Batch A030
(25)", and "to cover your order, we'll combine Batch A030 + Batch B012"
instead of listing them with no framing at all, same reasoning for why a
multi-batch answer reads like an answer to the dealer's own question rather
than a warehouse picking slip. Pure phrasing — `suggest_batch_combination`/
`all_batches` already returned every number this says; nothing about which
batches get chosen or how much they hold changed, so this needed no
WhatsApp Settings toggle either.

A `price_check` reply never includes an actual ₹ number by default — same
policy `flow_api.get_item_info`'s own WhatsApp bot already enforces (price
depends on order/delivery details that only exist once a quotation is
prepared). **WhatsApp Settings → Include a Real Price in the Price
Auto-Reply** (off by default) is a deliberate, per-site, opt-in departure from
that policy for this one LLM-driven path specifically — `flow_api.py`'s own
behavior is untouched either way. On, an in-stock `price_check` reply
includes the dealer's own tiered/approved rate (`pricing.api.
get_price_for_dealer`, the same function `quotation_api`/`dealer_catalog_api`
already use) when one is published; otherwise it falls back to the same
acknowledgment-only wording as off.

The out-of-stock reply only invites "...let us know if you'd like us to
check alternatives." when there's actually an alternative to answer it with
— `resolve_item_mention`'s own `altItemId` says one is explicitly mapped
(client request, Dec 2026: don't ask a question with no possible useful
answer), or, once a site opts into **WhatsApp Settings → Suggest
Catalog-Matched Alternatives When None Is Configured** (off by default),
`catalog.api._suggest_similar_items` finds another item in the dealer's own
catalog sharing enough attributes (Series, size, finish, base colour — how
many is itself a configurable threshold, **Minimum Matching Attributes for a
Smart Alternative Suggestion**, default 2 of 4) with the out-of-stock one.
Deterministic attribute matching, the same spirit as `resolve_item_by_name`'s
own fuzzy name matching — never an LLM guessing at "looks similar" (that's
the separate, later BRD C.12.5 Wave 2 visual-similarity feature, not this
one). A staff-curated `Item Alternative` link, when one exists, always wins
over an attribute-matched guess — this never second-guesses a human's own
explicit choice; the smart match is purely the fallback for when no such
link exists at all. Either way, the full catalog-visibility/real-stock check
(and, for the smart case, the attribute ranking itself) only runs via
`flow_api._alt_item_suggestion` once the dealer actually says yes, not for
deciding whether to invite the question — `comms.api._has_smart_alternative`
is a cheap-as-possible short-circuit for that decision (zero extra cost at
all when the toggle is off, which is the default).

The out-of-stock reply also always shows the item's own `leadTimeDays` when
one is on record — pure parity with `flow_api.get_item_info`'s own
out-of-stock reply, which has always shown this; the free-text path simply
never had it, no toggle needed for just surfacing real data that already
exists. Going further — once a site opts into **WhatsApp Settings → Route
Straight to an Alternative When an Item Has a Known Wait** (off by default)
— a *known* wait is treated as a concrete reason to skip the
invite-and-wait-for-yes dance above entirely: the alternative (same
staff-curated-link-first, smart-match-fallback lookup, reused as-is via
`flow_api._alt_item_suggestion`) is named immediately in the very same
message — "X is currently out of stock. Expected lead time: 14 days. Y is in
stock now and a close match — want that instead?" — rather than making a
dealer who may need it urgently wait through a second round-trip just to
learn the name. With no lead time on record (an unknown wait), today's
ask-first behavior is unchanged either way, since there's no concrete time
cost yet to justify skipping it.

A dealer's reply after that out-of-stock message is recognized and answered
by `_maybe_follow_up_reply`, checked first, before any of the above —
`intent.classify_affirmation` (not a fixed word list, for the same reason
`classify_message` isn't one) classifies the reply, but only once a cheap,
deterministic check already confirms the immediately-preceding message was
an out-of-stock reply at all (`_OUT_OF_STOCK_MARKER`, present whether or not
the "check alternatives" invitation was actually made — so a reply never
gets treated as a follow-up to a message that doesn't exist, but it isn't
limited to replies to a question we actually asked either). "Yes" covers a
clear "yes"/"proceed"/"haan"/"theek hai" answer to our own invitation **and**
the dealer asking for an alternative entirely unprompted, in their own words
("any other alternate items?") — both get a real alternative item when one
exists (reusing `flow_api._alt_item_suggestion`/`catalog.api._get_alt_item`
as-is); "no" just gets a short acknowledgment. A reply to anything else — an
in-stock offer, an older message with something
else in between — is left alone, not guessed at; this is strict ping-pong
(one inbound triggers at most one outbound), so "the previous message" and
"our last offer" are the same thing here.

**WhatsApp Settings** (`doctype/whatsapp_settings`, Single) replaces the old
home for the auto-reply toggle (it used to live on `DMS Sales Settings`,
unrelated to everything else there) and also shows live status underneath:
which `site_config.json` keys are actually set (whats91 token, OTP template,
webhook secret/token, LLM provider+key — presence only, never the values
themselves) and what each feature is doing right now (dealer identification,
dealer-specific availability, dealer-specific price, plus forward-looking
"Planned" rows for logistics/delivery status). `comms/whatsapp_settings.py`
computes that status; the doctype's own `.js` renders it, same split
`warehouse/tally_settings.py` uses for Tally Sync Settings' dashboard.

`flow_api.create_whatsapp_quotation`'s own chat quotation can carry an extra
line once a site opts into **WhatsApp Settings → Warn Before a WhatsApp Order
Would Need Credit Approval** (off by default): "Heads up: this would bring
your committed orders to ₹X, over your approved credit limit of ₹Y..." —
explaining `sales.credit_limit.gate_credit_limit`'s own existing
projected-value check *before* the dealer gives a PO number and finds out
only after trying to confirm. It's purely an earlier explanation, never a
second decision — `_accept_whatsapp_quotation` still runs the real
`gate_credit_limit` gate exactly as before, on or off. Committed order value
(what that gate actually checks) and real outstanding ledger dues
(`dealer_portal_api._outstanding_for`, the same figure `get_outstanding_due`
already shows a dealer) are two different numbers, never merged into one —
mentioning the dues figure alongside the heads-up is its own separate toggle
(**Also Mention Outstanding Dues in the Heads-Up**, also off by default), a
more sensitive disclosure than the credit-limit math itself.

`_dispatch_auto_reply` — the one choke point every auto-reply path above
already funnels through — also gives every reply one chance to carry a
**reorder nudge** along for the ride, once a site opts into **WhatsApp
Settings → Nudge a Dealer When They're Due to Reorder** (off by default):
"By the way, you're usually due to reorder {item} — it's been N days since
your last order, and you typically reorder about every M days..."
`sales.dealer_portal_api._reorder_nudge_candidate` derives that cadence
purely from the dealer's own real Sales Order history — never a fixed or
assumed number, and never claimed from a single past order (at least 2 real
past orders of the same item, at roughly the same spacing, before any
pattern is trusted at all) — and picks the single item most overdue
*relative to its own cadence* (a slow mover 1.1× overdue loses to a fast
mover 1.5× overdue, even though the slow mover's raw day-count is bigger).
**This is never a cold, proactive WhatsApp message** — it only ever rides
along inside the 24-hour customer-service session the dealer's own
just-received inbound message already opened, so it needs no Meta-approved
message template the way the (separate, still-blocked) proactive
unresolved-inquiry reminders would; there is no scheduled job behind this,
only this one call site, so it structurally cannot fire outside that window.
A short cooldown (`_REORDER_NUDGE_COOLDOWN_DAYS`, checked the same
marker-on-recent-messages way every other deterministic check in this module
works) keeps it from repeating on every single message.

The webhook endpoints are `allow_guest` (no staff JWT — middleware isn't a
logged-in user) but gated behind a shared secret in `site_config.json`
(`dms_erp_whatsapp_webhook_secret`), the same pattern as Phase 0's JWT signing
keys. That's a placeholder, not the real auth scheme — swap it for whatever the
actual middleware integration ends up using (Meta's verify-token handshake, an
HMAC signature, an IP allowlist) once that's built; leaving these endpoints open
to any anonymous caller wasn't an option.

`webhook_inbound_message`'s own sender check is separate from that secret: a
`phone` that doesn't resolve to a known dealer is silently ignored (no record,
no error), not rejected. The WhatsApp number behind this webhook isn't
exclusive to dms_erp — a shared test number has carried another project's
traffic too — so an unrecognized sender is routine, not a problem to raise.

Message templates are a static list (`utils.py`), same as the frontend — not a
doctype, since nothing here needs them editable without a deploy yet.

Sales/Management send messages and mark inbound ones read; everyone reads.

### Asking for the count, and not looping

A dealer who asks "how many are available?" is told we say available or not and do not share counts, and to give the
number of boxes they need -- not handed the bare "How many boxes do you need?" again as if the question had not been
asked. Separately, a stock reply is never sent more than `STOCK_REPEAT_LIMIT` (2) times in `REPEAT_WINDOW_MINUTES`
(10): after that `_dispatch_stock_reply` sends nothing and the inbound message stays unreplied, which is what shows it
to staff. A hand-off message was rejected: any outbound counts as "replied" and would hide the message from them.

