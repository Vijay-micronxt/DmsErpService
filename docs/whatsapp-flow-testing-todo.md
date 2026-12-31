# WhatsApp Dealer Portal Flow — Testing TODO

Personal checklist for exercising everything built this session against the real WhatsApp
Flow, before considering BRD C.2.2's automated menu production-ready. Check items off as
you go; the step-by-step click-path for most of these is also in the in-app help panel —
`pacific-tileflow`'s Communications screen → "Testing this flow (QA)" section.

The Flow itself — the whats91 Flow Builder graph this checklist exercises — is version-
controlled at `docs/whatsapp-flows/dealer-portal-pacific.json`, exported from whats91.
Edit that file for structural Flow changes (new menu options, new nodes/edges) and
re-import it into whats91's Flow Builder; this repo's own `dms_erp` code only ever
handles what happens *after* a node calls into it (see `dms_erp/comms/flow_api.py`), not
the menu/node graph itself.

**Importing back into whats91 (paste-based import): minify first.** whats91's import box
takes pasted text, not a file upload, and a large multi-line pretty-printed JSON paste can
come back "unexpected content after top-level value, line 1, col N" even though the file
itself is completely valid JSON (confirmed: same content round-trips fine once minified) —
almost certainly the paste target's own editor mangling the paste (e.g. auto-bracket-
closing firing per line), not a real JSON problem. Minify before pasting:

```bash
python3 -c "import json,sys; json.dump(json.load(open('docs/whatsapp-flows/dealer-portal-pacific.json')), sys.stdout, ensure_ascii=False, separators=(',',':'))" > /tmp/dealer-portal-pacific.min.json
```

Status: nothing below has been verified end-to-end yet except the one partial test noted.

---

## 1. Item Availability & Price ("1. Availability & Price")

- [ ] **In-stock reply** — real item code/name for an item in the test dealer's Dealer
      Catalog with real stock. Confirm size/finish, stock count, and price line.
- [ ] **Price hidden correctly** — same item, dealer with `custom_price_visible` off.
      Confirm no `₹` line appears at all (not a placeholder).
- [x] **Out-of-stock, basic reply** — confirmed: `Royal Glassy (AAS-001) is currently out
      of stock.` came through correctly.
- [ ] **Out-of-stock with lead time + alternative** — item with `Supplier lead time (days)`
      set and a real `Item Alternative` link (catalog-visible + in-stock alternative).
      Confirm both the lead-time line and "You may also consider…" line appear.
      (Blocked earlier by AAS-001's `Variant Of` field — see Products help panel's
      "Setting an alternative item" section for the fix; re-test once cleared.)
- [ ] **Batch-specific reply, single batch** — send a code/name plus a quantity an item's
      largest batch alone covers (e.g. `"105107 20 boxes"`). Confirm the reply names that
      one batch, not a flat total.
- [ ] **Batch-specific reply, combination** — same, but with a quantity no single batch
      covers, for an item split across 2-3 batches. Confirm the reply lists the batch
      combination and the combined total.
- [ ] **Shortfall reply** — quantity larger than every batch combined. Confirm it reports
      the shortfall instead of a broken/empty reply.
- [ ] **No quantity given still works** — plain code/name with no quantity, on an item
      with multiple batches. Confirm it's still the flat total (unchanged behavior).
- [ ] **Multi-item message** — several item codes/names in one message, comma/"and"/Hindi
      "और"-separated (e.g. `"RUSTIC-GREY, Royal Glossy"`). Confirm one reply line per item.
- [ ] **Fuzzy/typo name match** — a slightly misspelled item name with no exact code.
      Confirm it still resolves via the fuzzy fallback.
- [ ] **Hindi/Hinglish sentence** — item name embedded in a full Hindi/Hinglish sentence.
      Confirm it still resolves.
- [ ] **Confirm-don't-guess on ambiguous names (BRD C.2.1)** — with two similarly-named
      items in the test dealer's catalog (e.g. two finishes of the same Series, like
      "Nordic Oak Glossy" / "Nordic Oak Matte"), type just the shared part of the name
      (e.g. "Nordic Oak"). Confirm the reply lists both candidates by name and code and
      asks to retype the exact one — it must never silently pick either.
- [ ] **Confirm-don't-guess on a weak single match** — a badly garbled version of a real
      item's name with no other close item in the catalog. Confirm it still asks to
      confirm rather than silently resolving (a "mismatch," not "not found").
- [ ] **Inquiry side effect** — after any of the above, confirm a new Inquiry (source
      WhatsApp) actually appears in the Inquiries list, not just that the reply text
      looked right.

## 2. Delivery Status ("2. Delivery Status")

- [ ] Real Sales Order number belonging to the test dealer — confirm correct stage/date.
- [ ] A different dealer's order number — confirm it comes back "not found", never reveals
      the other dealer's order or its stage.

## 3. Order Status ("3. Order Status")

- [ ] Same two cases as Delivery Status above (own order vs. cross-dealer rejection).

## 4. Payment Due ("4. Payment Due")

- [ ] Dealer with a real outstanding balance — confirm the amount shown is correct.
- [ ] Dealer with zero outstanding — confirm the "no outstanding dues" wording.

## 5. Recent 5 Orders ("5. Recent 5 Orders")

- [ ] Dealer with several orders — confirm the 5 most recent show with correct stages.
- [ ] Dealer with zero orders — confirm the "no orders yet" wording.

## 6. My Profile

A dedicated node (`n_show_profile` in `docs/whatsapp-flows/dealer-portal-pacific.json`),
not just a bare button on the menu — shows a welcome message, then a `Website` action
button below it. No `dms_erp` call involved either way.

- [ ] Tap **6. My Profile** on the main menu — confirm the welcome message + link button
      show, and the link opens `pd.storenxt.in` (`n_show_profile`'s `action_buttons[0].url`,
      now set — was a bare `"https://"` placeholder before, which whats91's *publish*-time
      validation rejects outright ("website action button URL must be valid") even though
      it imports fine; `n_ask_order_ref` had the same unset placeholder and hit the same
      publish error before its URL was set here too).

## 7. Request More Info / Place Order (after an availability check)

- [ ] **Request More Info** — confirm it raises an Inquiry with the dealer's own typed
      note attached.
- [ ] **Place Order, end to end** — pick an in-stock item, choose a quantity band, enter a
      PO number when asked. Confirm:
  - [ ] A real Sales Order appears in Orders carrying that PO number.
  - [ ] The WhatsApp reply names the new order number.
  - [ ] The correct item carried through (not the button label — this was a real
        production bug, now fixed; don't skip re-verifying it).

---

## Setup gotchas to remember while testing

- Test dealer's WhatsApp number must match `Customer.custom_phone` exactly, or nothing
  resolves at all.
- An item must be in the dealer's **Dealer Catalog** (or have an **Item Dealer Code** for
  that dealer) to resolve at all — separate from being *sellable* in general.
- An **Alternative Item** you're trying to set may fail with *"Not allow to set
  alternative item for the item variants"* — that means ERPNext's own `Variant Of` field
  is set on it (this app never uses ERPNext's native variant system). Clear it under
  `/app/item/<code>` → Variants section first.
- If nothing arrives in Communications after a real WhatsApp message, `/app/whats91-webhook-log`
  won't help (that log is only for the separate free-text path) — check `/app/error-log`
  for a failed call, then check the Flow's own setup on whats91's platform if there's
  nothing there either.

---

## Blocked — hold off until whats91's API is confirmed

**Proactive follow-up reminders (BRD §C.2.6)** — "[Still need] [Received elsewhere]
[Cancel]" nudge sent after an Inquiry sits unresolved past a follow-up window. The
biggest remaining gap, and a genuinely new capability, not an extension of the existing
Dealer Portal Flow: that Flow only ever reacts to a dealer-initiated message; this needs
us to message a dealer first, unprompted.

Three pieces, none of them buildable yet with confidence:

1. **Trigger** — a new scheduled job over unresolved Inquiries (straightforward, same
   pattern as the existing daily jobs in `hooks.py`).
2. **Outbound send** — requires a **Meta-approved WhatsApp template** (proactive
   messages outside the 24-hour customer-service window need one) — a product/business
   step through whats91's dashboard, not code, and has to happen before anything here
   can be tested for real.
3. **Inbound handler for the button tap** — unconfirmed whether whats91 delivers a
   template button-reply through the existing raw webhook
   (`comms.whats91.receive_webhook`) or needs its own small Flow. Don't guess at this —
   this module's own history already includes more than one "per the docs" assumption
   about whats91 that turned out wrong until checked against a real payload.

**Do not start building this until:** the template is submitted and approved by Meta,
and a real test button-tap has been captured (webhook log or otherwise) to confirm which
path it actually arrives through. Revisit this section once that's in hand.

**Voice note input** — today a dealer's voice note gets no reply at all. `comms.whats91.
receive_webhook` only acts on `message.inbound.text`; any other inbound event (voice,
image, document, location) is still recorded in Whats91 Webhook Log — so it's visible
that *something* arrived — but nothing is done with it: no transcription, no `WhatsApp
Message` row, no Inquiry, no reply. It's acknowledged (200) and silently dropped.

Scope, in order of how much new surface each piece needs:

1. **Confirm the real payload shape first** — this module's own history (the
   `message.inbound.text` nested-`data.text.body` surprise, documented above in
   `receive_webhook`'s own comment) is exactly why: don't build against whats91's
   published docs for whatever the voice event is named (`message.inbound.audio`?
   `message.inbound.voice`?) without a captured real delivery to check it against.
2. **New inbound handler in `receive_webhook`** for that event — download the media
   (whats91's payload presumably carries a media URL/id, not the audio inline).
3. **Speech-to-text** — a new provider call. Candidates: feed the audio directly to
   Anthropic/Gemini (both accept audio input — would reuse `intent.py`'s existing
   provider-dispatch/site_config pattern, `dms_erp_llm_provider` etc.) or a dedicated
   STT API. Needs a real decision on cost/config, not just picked by default.
4. **Feed the transcript into the existing pipeline** — once text exists, it's the
   exact same `classify_message` → item-resolution → reply path already built; no new
   reply logic needed, only new *input* plumbing ahead of it.
5. **Failure handling, following this app's own honest-stub convention** — a note that
   fails to transcribe cleanly should fall through to the same "logged, left for a
   human" outcome a `classify_message` failure already gets today, never a guessed reply.
6. **Decide what staff see** — should the WhatsApp Message thread show the transcript
   text itself ("they said: …"), not just a blank audio icon, so a human reviewing an
   unreplied voice note isn't stuck replaying the audio themselves.

**Configurability, following this app's existing white-label convention (`DMS Sales
Settings`/`WhatsApp Settings`, read via `frappe.db.get_single_value(...) or DEFAULT`,
never hardcoded)** — at minimum this needs its own opt-in toggle on **WhatsApp
Settings**, off by default like every other departure from today's behavior added this
session (`whatsapp_price_reply_enabled`), plus its own status row on that page's live
dashboard. Beyond on/off, make configurable whatever this app already treats as
per-site config for the existing text classifier, rather than hardcoding a choice:
the STT provider/model itself (new `dms_erp_*` site_config keys, same shape as
`dms_erp_llm_provider`/`dms_erp_anthropic_model`/`dms_erp_gemini_model` — a client may
already have a preferred/cheaper STT vendor, or none configured at all, same
"missing config → feature quietly stays off, never breaks the webhook" contract those
keys already have), and a max-audio-length/size cutoff (so one long voice note can't
run up STT cost unexpectedly — mirrors why `dms_erp_anthropic_model` defaults to a
cheap model for classification, not a frontier one).

**Do not start building this until:** a real voice note has actually been sent to the
production number and captured in Whats91 Webhook Log, so step 1 is answered from a
real payload rather than guessed from docs.

**Image/photo input** — same dead end as voice notes today: `receive_webhook` only acts
on `message.inbound.text`, so a dealer-sent photo is logged in Whats91 Webhook Log and
otherwise silently dropped — no reply, no Inquiry. But unlike voice notes, this one is
explicitly in the BRD, as two genuinely different capabilities, not one:

1. **Item identification from a photo of the item/code (BRD C.2.1/C.2.2)** — "often
   quoting a code or sending an image" is in the BRD's own description of how dealers
   already message today, and C.2.1 explicitly includes "a product image" alongside the
   dealer's own code and the company code as valid ways to identify an item — scoped to
   items the dealer has actually been issued a sample of, same ~85-90% confidence target
   and "mismatch or multiple candidates → ask, never guess" rule the text fuzzy-match
   (`resolve_item_by_name`) already follows for a typo. This is the one closest to
   something we'd build next, since the confirm-don't-guess contract it needs already
   exists in this codebase for text — an image match would plug into the exact same
   "matched" vs. "ambiguous" vs. "none" shape, just with a vision-capable model/API
   doing the classification step instead of `difflib`.
2. **Customer PO OCR & product matching (BRD C.12.4)** — a photo/scan of a dealer's PO
   document (not a product photo) read via OCR/AI to extract PO number, items and
   quantities, with the same auto-match-at-confidence / confirm-on-ambiguity rule. This
   is a different pipeline from (1): different model task (document OCR, not product
   image matching), different consumer (an actual PO→Sales Order flow, not an Inquiry).
   Don't conflate the two just because both arrive as "a dealer sent an image."
3. **Wave 2 assisted visual search (BRD C.12.5)** — "dealer sends an image, system
   suggests similar/alternative products by colour, finish, pattern, tone, size, design
   family" — explicitly Wave 2 in the BRD itself, not Wave 1 scope, and the BRD's own
   caveat applies: "accuracy depends on image quality and tagging; an enterprise-grade
   accuracy guarantee is not in scope." Do not fold this into (1) — "identify the exact
   item in this photo" and "find me something that looks like this" are different
   problems with different failure tolerances (the first must refuse to guess; the
   second is inherently a ranked-suggestion feature).

Shared plumbing need, same as voice: `receive_webhook` needs a handler for whatever
image-bearing inbound event whats91 actually sends (confirm the real payload shape
before building, same lesson as the voice-note item above and as `message.inbound.text`'s
own documented-vs-real-payload surprise) and a way to fetch the media itself from
whats91's media URL/id.

**Configurability** — each of (1)/(2)/(3) is a separate opt-in toggle on **WhatsApp
Settings**, off by default, with its own status row, same convention as every other
feature added there this session (`whatsapp_price_reply_enabled` and the voice-note
toggle above) — a client may want item-photo lookup without PO-OCR, or neither, and
(3) is a whole separate product decision from (1)/(2) regardless. The vision/OCR
provider and model are their own `dms_erp_*` site_config keys too, not hardcoded to
one vendor — same `dms_erp_llm_provider`-shaped pattern, since C.2.1's image match and
C.12.4's OCR may end up on different providers/models entirely (a vision-capable chat
model vs. a dedicated OCR API), and a client with neither configured should see the
feature quietly stay off, never a broken webhook. The confidence bar itself
(~85-90% per BRD C.2.1/C.12.4) should also be a configurable threshold, not a hardcoded
constant the way `_CONFIDENT_MATCH_RATIO`/`_AMBIGUOUS_MATCH_GAP` are for text today —
image/OCR confidence scoring behaves differently enough from `difflib` ratios that a
fixed number picked once in code is unlikely to be right for every client's catalog
photography/document quality.

**Do not start building (1) or (2) until:** a real image has been sent to the production
number and captured in Whats91 Webhook Log to confirm the event name and payload shape.
**Do not start (3) at all until (1) is built, proven, and the client explicitly asks for
Wave 2** — the BRD itself scopes it separately and later.

## Consultant-like dealer conversation behaviors

Client direction: the WhatsApp bot should feel more like "almost a sales consultant,"
not just a rigid Q&A/menu bot. The load-bearing constraint on every item below: this
app's whole existing posture is "answer from real data, ask rather than guess the
moment confidence runs out" (no raw price without a quotation, never silently pick an
ambiguous item, honest zero over a fabricated number) — a sales-consultant *persona*
where the LLM freely recommends/negotiates/improvises would cut directly against that,
on the one channel that reaches a dealer directly. So every item here is scoped as a
**specific, bounded behavior backed by real data already in this app**, not a general
"be more conversational" instruction to the model. Two are scoped out in full below;
the rest are headline-only until picked up next:

- Consultative clarifying questions for a vague, category-level request — **BUILT**.
  `classify_message` gained a `category_inquiry` intent for a need with no specific
  item named at all ("tiles for my bathroom"). `comms.api._category_clarifying_question`
  asks for a category/size/finish, listing this dealer's own real Item Group names
  (`catalog.api._dealer_catalog_vocabulary`); `_maybe_category_follow_up` recognizes an
  answer deterministically (substring match against real catalog values, never a second
  LLM call) and replies with up to 5 real, in-stock matches (`catalog.api.
  list_all_products`), never a price. Recognizing nothing falls through to the normal
  item-resolution pipeline, so a dealer who names a specific item instead still gets
  answered normally. Gated behind **WhatsApp Settings → Ask a Clarifying Question on a
  Vague Product Need** (off by default). Deliberately dropped "budget" from the
  original sketch above — this app never shows a real price over WhatsApp by default
  (the same Oct-2026 policy as everywhere else in this module), so asking about budget
  when the reply can't act on price wouldn't be honest. See `comms/README.md`'s own
  paragraph for the full behavior and `docs/qa-usecase-testcase-guide.md`'s
  TC-CRM-05j/05k/05l/05m for the manual QA cases.
- Purchase-history-aware reorder nudges — **BUILT**. `sales.dealer_portal_api.
  _reorder_nudge_candidate` derives a dealer's own reorder cadence per item from their
  real Sales Order history (never a fixed number, never claimed from a single past
  order), and picks the single item most overdue relative to its own cadence.
  `comms.api._dispatch_auto_reply` — the one choke point every auto-reply path already
  shares — gives every reply one chance to carry that nudge along, gated behind
  **WhatsApp Settings → Nudge a Dealer When They're Due to Reorder** (off by default)
  plus a cooldown so it never repeats on every message. Client's own question mid-scope
  ("why would a template be needed if the dealer started the conversation?") turned out
  to be the key insight that made this buildable *now*, unlike the still-blocked
  proactive-reminders item just above: this never sends a standalone, dealer-
  uninitiated message — it only ever rides along inside the 24-hour session the
  dealer's own inbound message already opened, so no Meta template is needed at all, as
  long as it structurally never fires outside that window (there is no scheduled job
  here, only the one call site inside `_dispatch_auto_reply`). See `comms/README.md`'s
  own paragraph for the full behavior and `docs/qa-usecase-testcase-guide.md`'s
  TC-WA-16q/16r/16s for the manual QA cases, including the cooldown and the
  never-a-cold-message check.
- Lead-time-aware routing for an urgent need — **BUILT**. Turned out to split into
  two parts: (1) the free-text out-of-stock reply now always shows the item's own
  `leadTimeDays` when set — pure parity with `flow_api.get_item_info`'s own reply,
  which already did this; no toggle needed, no judgment call, just a gap that was
  never closed when the free-text path was built. (2) Once a site opts into
  **WhatsApp Settings → Route Straight to an Alternative When an Item Has a Known
  Wait** (off by default), a *known* wait skips the usual invite-and-wait-for-yes
  dance and names a real in-stock alternative immediately in the same reply — reusing
  `flow_api._alt_item_suggestion` exactly as-is (staff-curated link first, the smart
  attribute match from the item above as its fallback), never a second lookup
  mechanism. No urgency-detection NLU needed at all — "a known lead time exists" is
  itself the concrete, real signal this routes on, not anything inferred from the
  dealer's own wording. See `comms/README.md`'s own paragraph for the full behavior
  and `docs/qa-usecase-testcase-guide.md`'s TC-CRM-05n/05o/05p for the manual QA
  cases.
- Transparent price-policy explanation when a dealer asks for a better rate —
  **BUILT**. `classify_message` gained a `discount_request` intent, distinct from
  `price_check` (asking what the price IS vs. asking for a BETTER one). Once a site
  opts in, `comms.api._discount_policy_explanation` names the dealer's own real price
  list/tier (`pricing.api.get_dealer_price_list`) and explains the real, existing flat
  policy — any discount beyond it needs a quick review by Pacific's team — never a ₹
  or % figure stated, implied, or negotiated by the bot itself. Client decision, Dec
  2026: explain today's actual flat policy (`approvals.api.
  _discount_approval_threshold_pct`, one global number, 0% by default) rather than
  design a new per-item/per-tier discount-cap structure first — that's a bigger,
  separate change to the pricing model itself (affecting the staff-side quotation
  builder too), not something to fold into this one WhatsApp-facing explanation. Off
  by default behind its own WhatsApp Settings toggle. See `comms/README.md`'s own
  paragraph for the full behavior and `docs/qa-usecase-testcase-guide.md`'s
  TC-CRM-05q/05r for the manual QA cases.
- Batch/quantity guidance explained in plain language, not just listed —
  **BUILT**. `flow_api.get_item_info`'s `describe()` now explains the *why* ("to
  cover your order, we'll combine Batch A030 + Batch B012", "spread across 2
  batches") instead of a bare concatenated list with no framing. Pure phrasing, as
  scoped — `suggest_batch_combination`/`all_batches` already returned every number
  said; nothing about which batches get chosen or how much they hold changed, so
  it needed no WhatsApp Settings toggle, unlike every other item on this list. See
  `comms/README.md`'s own paragraph and `docs/qa-usecase-testcase-guide.md`'s
  TC-WA-02/TC-WA-08 (updated in place, not new rows, since the behavior itself
  didn't change) for the exact new wording.
- Side-by-side comparison of two named items ("X or Y, which one") — not built; same
  `Item` fields `_serialize` already exposes (size/finish/price/stock), laid out
  together instead of one at a time.
- Quotation-expiry nudge ("your quotation lapses soon, confirm now?") — not built;
  overlaps with the already-backlogged proactive follow-up reminders item above
  (BRD §C.2.6) and is blocked on the same thing: a Meta-approved template for any
  WhatsApp message we send unprompted, outside the 24-hour customer-service window.

Explicitly **not** on this list: a general "goes well with this" cross-sell (floor tile
+ matching trim/adhesive) — there's no such relationship modeled in the catalog today,
only the single 1:1 `Item Alternative` link. That's a data-modeling project before it's
a bot-behavior project, and isn't scoped here until the catalog itself grows that
relationship.

### Smarter alternative suggestions (beyond the single configured Item Alternative) — BUILT

Built: `catalog.api._suggest_similar_items` ranks other catalog-visible, in-stock
items by how many of `custom_series_ref`/`custom_size`/`custom_finish`/
`custom_base_colour` they share with an out-of-stock item, as the fallback once
`_get_alt_item` finds no staff-curated `Item Alternative` link at all. Wired into
`flow_api._alt_item_suggestion` (so both `flow_api.get_item_info` and
`comms.api._maybe_follow_up_reply`'s "yes" answer get it for free) and into
`comms.api._maybe_auto_reply`'s out-of-stock invitation decision
(`_has_smart_alternative`). Gated behind **WhatsApp Settings → Suggest
Catalog-Matched Alternatives When None Is Configured** (off by default) and
**Minimum Matching Attributes for a Smart Alternative Suggestion** (default 2 of 4,
configurable per the open question below). A staff-curated link always wins over a
smart match — this never second-guesses a human's own explicit choice. See
`comms/README.md`'s out-of-stock paragraph for the full behavior, and
`docs/qa-usecase-testcase-guide.md`'s TC-CRM-05g/05h/05i for the manual QA cases.

Still open, now that it's live: confirming with the client how loose a suggestion is
actually welcome in practice (e.g. does "same series, different colour" read as
helpful, or does it need "same series, same size, same finish" to feel right?) — the
default of 2 shared attributes is a reasonable starting guess, not a client-confirmed
number; revisit once real dealer reactions come in, by adjusting the per-site
threshold rather than the code.

### Credit/outstanding-aware order heads-up — BUILT

Built: `flow_api._credit_heads_up(dealer, additional_value)` previews
`sales.credit_limit.gate_credit_limit`'s own already-computed projected-value check
(`committed_order_value(dealer) + additional_value` against `get_credit_limit(dealer)`)
and, when it would cross, appends a plain-language "Heads up: this would bring your
committed orders to ₹X, over your approved credit limit of ₹Y..." line to
`create_whatsapp_quotation`'s own quotation message — using the quotation's exact
`grand_total`, not an estimate, since it's already fully priced by that point. Never a
second/different gating decision: `_accept_whatsapp_quotation` still runs the real
gate exactly as before, on or off. Gated behind **WhatsApp Settings → Warn Before a
WhatsApp Order Would Need Credit Approval** (off by default) plus a second, separate
toggle, **Also Mention Outstanding Dues in the Heads-Up** (also off by default), for
whether to volunteer the dealer's real outstanding ledger balance
(`dealer_portal_api._outstanding_for`) alongside it — the two figures are always
labeled distinctly, never merged into one. See `comms/README.md`'s quotation
paragraph for the full behavior, and `docs/qa-usecase-testcase-guide.md`'s
TC-WA-16n/16o/16p for the manual QA cases.

The wording below (used as the actual built copy) hasn't had a dedicated client
sign-off round — worth confirming it reads as a heads-up, not a threat, once real
dealers see it, and adjusting the copy in `flow_api._credit_heads_up` if not; nothing
about the gate itself would need to change either way.

---

Below is this item's original scope-out, kept for the reasoning it captures:

Today the credit-limit check (`sales.credit_limit.gate_credit_limit`) already runs at
order-creation time, on every order-creating path except the dealer portal's own
self-service order (`dealer_portal_api.convert_to_order` — deliberately excluded; see
`sales/credit_limit.py`'s own docstring for why). It compares
`committed_order_value(dealer)` — the sum of this dealer's own *submitted Sales
Order* `grand_total`s — plus the new order's estimated value, against
`get_credit_limit(dealer)` (Customer → Customer Group → Company default fallback,
mirroring ERPNext's own chain). Over the limit queues for Management approval instead
of creating the order outright; a dealer with no limit configured at all is never
gated. **This is a different number from outstanding dues** — `_outstanding_for`
(real ledger balance via `finance.ledger.party_balances`, already surfaced to a dealer
via `flow_api.get_outstanding_due`) is unpaid invoices, not committed-but-unbilled
order value; the two are related but not interchangeable, and this feature must not
conflate them in what it tells a dealer.

**Scope**: when a dealer is partway through placing a WhatsApp order (the existing
`create_whatsapp_quotation`/`create_dealer_opportunity` flow) and the order they're
building would actually trigger the credit-limit gate, say so *before* they reach the
PO-number step and get an opaque "this needs approval" — e.g. "Heads up: this order
would bring your committed orders to ₹X, close to/over your ₹Y limit — it may need a
quick review before we can confirm it," optionally mentioning the separate real
outstanding-dues figure alongside it (two distinct, both real numbers, each labeled for
what it actually is — never merged into one). This is explaining an existing, already-
computed real gate earlier and in plainer language, not adding any new gating logic or
limit math — `gate_credit_limit`'s own projected-value computation is exactly what
gets surfaced, just before the PO-number ask instead of only after.

**Where it plugs in**: `flow_api.create_whatsapp_quotation`/`create_dealer_opportunity`
already have the dealer, the item, and the resolved quantity in hand before the
quotation is built — `committed_order_value(dealer)` and `get_credit_limit(dealer)` are
both cheap reads that can run right there, no new data dependency. The actual order
creation still goes through `gate_credit_limit` exactly as today; this only adds an
earlier, friendlier heads-up, never a second/different decision about whether to gate.

**Configurability**: its own **WhatsApp Settings** toggle, off by default. Whether to
mention the outstanding-dues figure alongside the credit-limit heads-up should be a
second, separate toggle — a client may be fine surfacing committed-order-value
proximity to the limit but not want outstanding dues volunteered unprompted in the
same message (that's arguably a collections-sensitive disclosure, a different
judgment call than the credit-limit math itself).

**Do not start building this until:** confirming the exact wording with the client —
BRD C.11's own approval-queue message is already carefully worded for the *rejection*
case; a proactive *heads-up before* that point is new copy that didn't exist before,
and "this might need approval" language needs to not read as a threat or a hard no when
the order may, in fact, still go through automatically (a dealer with no limit
configured, or comfortably under it, never needed this message in the first place —
only the actually-close-to-the-edge case does, and the wording should make that clear).
