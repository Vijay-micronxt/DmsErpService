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

**Do not start building this until:** a real voice note has actually been sent to the
production number and captured in Whats91 Webhook Log, so step 1 is answered from a
real payload rather than guessed from docs.
