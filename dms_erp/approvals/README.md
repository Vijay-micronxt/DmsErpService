# Approvals

BRD §C.11: six "audit-locked, authorized user only" override triggers. A generic
queue/ledger doctype (`Approval Request`) plus three whitelisted endpoints, rather
than Frappe's native Workflow doctype -- each trigger needs a computed business
gate (credit-limit math, price comparisons, channel auto-classification) that's
simpler to express as a Python guard than as a declarative Workflow transition
condition. See `api.py`'s own module docstring for the exact contract.

## The six triggers (BRD C.11)

1. Credit-limit exceedance
2. Overdue outstanding
3. Any pricing override (even ₹1)
4. Any discount over the default price list
5. Amendment or cancellation of a submitted sales/purchase document
6. Retail-vs-bulk classification override

Five are wired today:

- **#6 (Channel Override)**: `sales.order_channel.gate_channel_override`, called
  from `quotation_api.create_quotation` and `order_api.create_order` whenever an
  explicit `channel` differs from `auto_classify_channel`'s own answer. Gates a
  document's own *creation* (`approvals.api.gate_document_creation`) -- there's
  no `reference_name` yet at gate time.
- **#5 (Amend Or Cancel Submitted Document)**: `approvals.api.
  gate_authorized_action`, called from `quotation_api.add_quotation_line`/
  `remove_quotation_line`/`update_quotation_line_qty` (the amend cycle) and
  `order_api.advance_order_stage`'s move to "Cancelled". Gates an action on a
  document that *already exists*, so `reference_name` is always known upfront
  (though the amend cycle replaces the document with a new one on success --
  `gate_authorized_action` re-points `reference_name` at whatever the action
  actually returns, not the pre-action name).
- **#4 (Discount Over Price List)**: `approvals.api.
  gate_discount_over_price_list`, called from `quotation_api.create_quotation`
  and `order_api.create_order` whenever any line's `discount_percentage`
  exceeds `DMS Sales Settings.discount_approval_threshold_pct` (a Single
  doctype field, default 0). BRD C.7.3 sets no threshold for Pacific ("even a
  one-rupee change"), hence the 0 default, but this app is white-labeled --
  a different client's own rule may be looser (e.g. 5%), and that's a config
  change (edit the Single doctype), never a code change. Gates creation, same
  as #6, and the two compose: an authorized caller doing both in one call gets
  an audit record for each (see quotation_api.create_quotation's nested
  `_create_after_discount_gate`).
- **#1 (Credit Limit Exceeded)**: `sales.credit_limit.gate_credit_limit`, called
  from `order_api.create_order` and `comms.flow_api.create_dealer_opportunity`
  (WhatsApp order-placement -- both a pre-creation *estimate* of the new
  order's value, since real per-line pricing happens later) and
  `quotation_api.convert_to_order` (the Quotation's own `grand_total` is exact,
  since it's already priced and submitted) whenever the dealer's committed
  Sales Order value plus this order's own value would exceed their configured
  `Customer Credit Limit` -- the same order-value approximation
  `dashboard.api._credit_exposure_alerts` already uses (this app posts no Sales
  Invoice, so it's an honest stand-in for true receivables, not the real
  thing). A dealer with no credit limit configured is never gated at all.

**#3 (Pricing Override)** is wired since 26 Oct 2026, when Pacific asked for staff to be able to type the
final rate. A quotation or order line may carry `rate` instead of `discount_percentage` (not both; it must be
above zero). `gate_discount_over_price_list` gates both levers in one request: any typed rate makes it a
"Pricing Override" (BRD C.7.3: even a one-rupee change), otherwise a discount over the threshold is
"Discount Over Price List". The line keeps `price_list_rate`, so the override stays visible against the
dealer's real price.

**#2 (Overdue Outstanding) is not wired at all, and can't be with a gate alone.**
Unlike #3, this isn't a missing field but a missing *subsystem*: "overdue"
means an invoice past its due date and still unpaid, and this app posts no
Sales Invoice or Payment Entry (see `dashboard.api`'s own honest
`outstandingReceivables: 0`). A real #2 needs AR tracking built first.

**Cancel and amend** (`dms_erp.document_api`) is the other #5 caller: Quotation, Sales Order, Delivery
Note, Sales Invoice, Purchase Order, Purchase Receipt, Purchase Invoice and Payment Entry. `cancel_document` and `submit_amendment` go
through `gate_authorized_action` (payload actions of the same names, replayed from
`document_api.APPROVAL_ACTIONS`). Making and editing the amendment draft is not gated, since a draft has
no effect; submitting it is. A cancel is refused, naming them, while submitted documents hang off the
target — there is no "cancel all". The older stage-only `advance_order_stage(..., "Cancelled")` is still
what the dealer portal raises; it leaves the order submitted, so such an order can then be cancelled for
real and amended.

**Version diff for #5** (`api.preview_approval`): before vs after for a still-Pending
amend/cancel request, built from the live document without changing it — for a quotation
edit, `quotation_api.preview_amend` re-prices the would-be lines exactly as the amend
will, so Management sees real after-amounts. Decided requests get no preview: the
document has moved on, so a "before" read today would be wrong.

## How a trigger plugs in

1. At the call site that can produce the override, detect it and either:
   - run the action immediately when the caller already holds the trigger's
     authorized role, logging an auto-approved `Approval Request` for audit
     (`raise_approval_request(..., status="Approved", decided_by=..., decided_at=...)`
     -- or just call `gate_authorized_action` (gates an action on a document
     that already exists) or `gate_document_creation` (gates a document's own
     creation), which already do this), or
   - queue a Pending one instead of running the action
     (`raise_approval_request(...)`, then return `{"approvalRequired": True,
     "approval": {...}}` to the caller rather than the normal result).
2. Add one entry to `APPLIERS` keyed by `trigger_type`: a function that takes the
   decided `Approval Request` doc, replays the original call from `doc.payload`,
   and returns `{"doctype": ..., "name": ...}` so `decide_approval` can stamp
   `reference_doctype`/`reference_name` once the action actually happens. When a
   `trigger_type` covers more than one possible action on the same
   `reference_doctype` (trigger #5's three Quotation actions, or trigger #1's
   direct-order-vs-Quotation-conversion), pass `gate_authorized_action`'s or
   `gate_document_creation`'s `applier_action` to record which one to replay --
   see `_apply_amend_or_cancel` / `_apply_credit_limit_exceeded`.

`gate_authorized_action` keeps one Pending request per document, action and line
(`_refuse_if_already_pending`): a repeat is refused with "already waiting for
approval" instead of queued again. Creation gates are not covered -- there is no
document yet to key them on.

No new doctype, no new endpoints -- `list_pending_approvals`/`get_approval`/
`decide_approval` and the `Approval Request` list view work for every trigger
type as soon as it's raised.

## Bay Size Change (not a BRD C.11 trigger)

A saved bay's length, width and height change only with two signatures (PRD s.3): the person asking, then the
owner. `warehouse.bay_api.update_bay` finds the sizes that really differ from what is saved (0.5 mm tolerance, so a
feet/mm round trip is not a change) and sends them through `gate_authorized_action`: Management's change applies
at once and is logged as auto-approved, anyone else raises a Pending request with a required reason and the bay
keeps its sizes. The rest of the patch saves immediately, and the gap, margins and clearance are never locked.
`_change_bay_sizes` is the unguarded core the applier replays, so capacity is worked out again from the bay's sizes
as they are at approval. One request can wait per bay. ERP Desk saves go through `on_warehouse_validate`, which
refuses a size change from anyone but Management (logged from `on_warehouse_update`); the bay sheet refuses it
for non-Management with a pointer to Bay Master, since a sheet has no reason column. `preview_approval` returns the
sizes and capacity before and after. A bay that has no size yet (made before sizes existed) can be given them.

## Who can do what

- Raising a request has no role gate of its own -- each trigger's own call site
  already gates who can attempt the underlying action (e.g.
  `quotation_api.QUOTATION_WRITE_ROLES`).
- Deciding one (`decide_approval`) is `DMS Management`/`System Manager` only
  (`DECIDE_ROLES`) -- the same "authorized user" bar every one of the six
  triggers sets.

## ERP Desk

Desk acts on documents directly, so trigger #5 is also enforced by `dms_erp/desk_rules.py` (doc_events):
only Management can cancel, or submit an amendment, with Desk's own buttons, and doing so is logged here.
Others use Request Cancel / Send for Approval (`public/js/dms_documents.js`), which call `document_api`.

An Approval Request can only be raised by `raise_approval_request` and decided by `decide_approval`:
editing the status by hand used to mark it Approved without running anything.
