# Sales

Phase 5: Inquiries, Quotations, Orders, Picking. Implemented.

A new module — not part of the module list Phase 0 bootstrapped, since the original
plan didn't allocate one for this phase. Added here, matching the frontend's own
domain boundary (Inquiries/Quotations/Orders/Picking are one connected flow).

- **Inquiry** (`inquiry_api.py`, `doctype/inquiry`) — a genuine custom doctype; no
  ERPNext equivalent for "logged demand, not yet a sales document" with Pacific's
  exact 10-state status lifecycle. Unlike most other frontend `api/*.ts` modules,
  `pacific-tileflow`'s inquiries are still static read-only seed data with no
  create/update wired up client-side — this module builds the real, mutable backend
  the BRD describes; the frontend needs its own follow-up work to call it.
  `create_inquiry` (Phase 14) used to enforce the same catalog gate `create_quotation`
  always has — dealer-assigned visibility and current sellability. ISS-2026-00644
  dropped the assigned-visibility half for inquiries specifically: a dealer can now
  inquire on an item Purchase hasn't assigned to them yet (that's the point of
  "inquire-only" on an unassigned item — see catalog/README.md's
  `browsable_catalog_for`); only ordering it still requires assignment, further down
  the funnel at the Quotation/Order step. A Pulled Back item is still rejected here
  either way. `item` itself is no longer always required (ISS-2026-00636 / MOM 3.6,
  "Custom Style") — a free-text `requested_style` can be given instead, for a design
  that isn't in the item master at all (comms.flow_api's new
  `create_custom_style_inquiry`, the WhatsApp menu's "Custom Style" option, is the
  only caller today). Deliberately not an ERPNext Opportunity and not a placeholder
  Item record — every item-shaped step of `_create_inquiry` (sellability, duplicate
  check, stock-derived status, the Opportunity mirror) is skipped for one of these;
  `dealer_portal_api.convert_to_order` rejects converting one to an order outright,
  since there's no real item to build a Sales Order line from.
- **Several phone numbers per dealer** (client requirement 8.9) — `Customer.custom_additional_phones` (child
  table `Dealer Phone`), edited via `update_dealer`'s `additionalPhones`. `phone_utils.dealer_for_phone` checks the
  main number first, then these, so OTP login and WhatsApp accept any of them. A number already used by another
  active dealer is refused: one number must resolve to exactly one dealer.
- **Customer Group create** uses the Selling Settings default group as parent only when it is itself a group
  (its parent otherwise) — a leaf default made ERPNext refuse every new group.
- **Dealer portal sign-in prompt** — `my_profile` returns `hasPassword` (same `__Auth`
  check as `_portal_status_for`, but for the session's own user). The portal uses it
  to offer an email + password after every OTP sign-in until one is set (Pacific's ask,
  Oct 2026), via the existing `update_my_email` and `auth.dealer_api.set_my_password`;
  `auth.dealer_api.login_with_password` is the sign-in side.
- **Dealer portal: enquiry → (quotation or direct) → order** (`dealer_portal_api.py`) —
  a dealer enquires (several items at once via `raise_inquiries`: one Inquiry per
  item, all sharing `request_group`; the portal's `list_my_enquiries`/`get_my_enquiry`
  hand them back as ONE enquiry per group, paged by enquiry, with a status that reads
  "Mixed" when the items differ), then has two ways to an order, offered side by side
  again as of 2 Nov 2026 (client request, reverting most of the way to BRD C.13.1's
  original "if in stock, convert the enquiry to an order" wording): `convert_to_order`
  straight from an in-stock, orderable enquiry (their own PO number + dispatch date,
  same call for both the single-item and multi-item flows — the frontend loops it once
  per Inquiry id for a multi-item enquiry, since the endpoint itself only ever builds
  one order from one inquiry's lines, so a multi-item enquiry converts to one order per
  item, not one combined order), or `accept_quotation` once staff build one (the
  Quotation Builder submits immediately, so the quotation is visible to the dealer the
  moment it exists) via `list_my_quotations`/`get_my_quotation` (a dealer-safe shape —
  no markup %, channel or purchase cost). Between Oct and 2 Nov 2026 `convert_to_order`
  was pulled from the portal UI entirely (kept callable server-side) on a "no quotation
  is being sent to dealers before order confirmation" issue — see that function's own
  docstring for why both paths are live again. Price **does** show now (client
  reversal, same 2 Nov 2026 round): `CatalogItem.price`/`Inquiry.price` resolve this
  dealer's own tier/override rate via `get_price_for_dealer`, same chain Quotation/Order
  already use; `Customer.custom_price_visible` still exists as a field but isn't read by
  this module. The catalog splits into `scope="assigned"` / `"other"`
  for the portal's two sections, and `list_my_invoices`/`get_my_invoice` expose the
  dealer's own Sales Invoices (opening-balance and proforma entries left out). The
  DMS Dealer role has no DocPerm on any ERPNext doctype, so the order-building call
  runs through `_run_as_system` after this module's own checks — `convert_to_order`
  needed the same, and had been failing with a permission error without it.
  WhatsApp's Place Order now follows the same rule: after the
  quantity and note the bot shows a quotation (`flow_api.create_whatsapp_quotation` — a real
  Quotation at the dealer's tier rate, no markup, GST/freight stated as extra, plus an Inquiry for
  the quantity) and the PO step then confirms *that* quotation (`create_dealer_opportunity` with
  `quotation_id`). A Flow that predates this step never sets `quotation_id` and still takes the
  old direct-order path, so an un-updated live bot keeps working until it's re-imported.
- **Quotation** (`quotation_api.py`) — ERPNext's native `Quotation` doctype,
  submitted immediately on creation (no draft step, same pattern as Phase 4's
  Purchase Order). Custom fields only for the retail markup % and freight (BRD
  §7.6) — freight stays a plain field rather than wired into Sales Taxes and
  Charges, since that needs a GL account this app can't assume exists on every
  site. Every line's rate is computed server-side from the approved dealer price
  (never client-supplied), and every item must be in the dealer's assigned catalog
  and currently sellable — real gates, not just report-time checks (Phase 11 closed
  the sellability half: `is_visible` alone doesn't catch an item pulled back after
  being assigned visible). Line editing (`add_quotation_line`/`remove_quotation_line`/
  `update_quotation_line_qty`, Phase 12) goes through ERPNext's standard cancel +
  amend cycle rather than mutating a submitted document in place — every line's rate
  is rebuilt from the current approved price on every edit, and the quotation's `id`
  changes each time, same as amending any other submitted ERPNext document.
  `update_quotation_status` (Phase 14) only supports setting `Lost` — every other
  status is a side effect of create/amend/`convert_to_order`, not something a
  caller sets directly — via ERPNext's own `declare_enquiry_lost`, the native way
  this doctype supports a manual post-submit status change. `custom_delivery_pincode`
  (ISS-2026-00633, free text) plus `suggest_transport_rate` and the **Transport
  Rate Zone** doctype give the Quotation Builder a freight *suggestion* — never an
  enforced rate. Each zone is a pincode range (from/to), an optional vehicle type
  and a rate Per Trip, Per Kg (× the quote's weight) or Per Km (× a distance stored
  on the zone — no maps/distance API is integrated); ranges may not overlap for the
  same vehicle type. Every zone covering the pincode comes back as an option; none
  covering it returns `None`, not a guess. The master is empty until Pacific's real
  rates are entered, from the staff app's Settings → Transport Rates
  (`transport_rate_api.py`, Management-only writes). Quotation lines also carry
  `belowPurchaseCost` — the ticket's "flag if quoted below standard purchase price",
  compared against the item's Item Price Proposal purchase cost; a warning, never a
  block, and no flag at all when no cost is recorded. MOM §3.1's "6-month average freight
  cost per kg by transport type" is `freight_cost_api.freight_reference`, shown to **staff
  only** beside the Freight field: nothing else records what freight actually cost, so it
  averages `Freight Cost Entry` rows (one per shipment: date, Truck/Container, kg, cost —
  entered under Settings → Freight Costs or bulk-imported from Pacific's history), weighted
  by kg, over the last 6 months. Empty until entries exist; never shown to a dealer (MOM
  §3.2 hides internal cost from the dealer-facing quotation).
- **Order** (`order_api.py`) — ERPNext's native `Sales Order`. Pacific's warehouse-
  fulfillment stages (Confirmed → Picking → Ready to Dispatch → Dispatched →
  Delivered/Cancelled) are a distinct operational flow layered on top via a custom
  field + a structured stage-history child table. An order sourced directly from
  an Inquiry (no markup) and one converted from a Quotation (via ERPNext's own
  native mapper) are the only two creation paths, matching the frontend's
  `sourceType: "Inquiry" | "Quotation"`. `total` (Phase 14) is ERPNext's own
  `grand_total` — always server-computed, since every line's `rate` came from
  `get_dealer_price` at creation, never a client-supplied value. BRD C.11 #3
  (Pricing Override) adds a `rate` a caller may send per line instead of
  `discount_percentage` (not both) — see `approvals.api.gate_discount_over_price_list`.

  **Billing (26 Oct 2026)** closes BRD Figure 4's order-to-cash gap, done from the
  staff app, not Desk:
  - **Advancing to Dispatched posts a real ERPNext `Delivery Note`**
    (`_create_delivery_note`) — the one point in this app's whole order lifecycle
    where `Bin.actual_qty` actually goes down for a sale; before this, reorder
    suggestions, the dealer portal's stock figures and every dashboard had been
    overstating on-hand stock by everything ever sold. Gated on every line's Pick
    Task actually being Picked (`_assert_lines_ready_for_delivery`) — Pick Task's
    own `suggested_bay` is only `ensure_pick_tasks`' initial category-based guess,
    never confirmed by the picking screen's own flow, so the warehouse and batch
    are instead resolved from real on-hand stock at dispatch time
    (`_resolve_delivery_picks`, over `warehouse.utils.list_stock_lots`) — largest
    lot first, splitting the mapped row across more than one bay/batch when one
    lot alone isn't enough (ISS-2026-00712); only an insufficient pick across
    every lot blocks dispatch. A dealer's own preferred batch
    (`Sales Order Item.custom_preferred_batch_no`, set at order time) is honoured
    first and only draws from that batch, failing clearly if it's short rather
    than silently spilling into a different one.
  - **`create_sales_invoice`** (pre-existing) now also carries the order's
    `custom_order_channel` onto the Sales Invoice (BRD C.4.3) — a new
    `Sales Invoice.custom_order_channel` custom field, so Retail-only signals
    (reorder, `sample_api.top_dealers`) stay correct once invoices made here
    (not migrated from Tally, which never gets this field) start covering real
    sales volume.
  - `_order_delivery_notes`/`deliveryNotes` on `_serialize` mirror
    `_order_invoices`/`invoices` — empty until Dispatched, real rows after.
    `dealer_portal_api._dealer_order` strips `deliveryNotes` same as the other
    internal keys: the bay/warehouse names in it are internal layout, not
    something a dealer needs (their `stage` already says Dispatched/Delivered).

  **UOM entry (sheet 7.8, 26 Oct 2026)**. `create_order`/`create_quotation` each
  normalize every line via `catalog.utils.normalize_order_line_uoms` as the very
  first thing they do — before `auto_classify_channel`, the credit-limit estimate,
  or `_priced_order_line`/`_priced_items` ever see `qty` — so a line entered in
  Pcs/Sqft/Sqm/Kg/Gram converts to its box-equivalent before any box-qty rule runs
  against it (a dealer ordering 2000 Sqft must not misclassify as Bulk just because
  2000 looks like a big number; it's ~130 boxes). The originally entered qty/unit
  survive as `custom_entered_qty`/`custom_entered_uom` (new Sales Order Item /
  Quotation Item fields) purely for display, only when the line wasn't already in
  Box. `quotation_api._update_quotation_line_qty_action` clears both on the edited
  line when its qty is overridden directly in boxes — the annotation would
  otherwise go stale against the new qty. `add_quotation_line`/`remove_quotation_line`
  and `order_api`'s own line-level patches are deliberately NOT extended to accept a
  `uom` — only the two creation entry points were, until `inquiry_api._create_inquiry`
  joined them (client request, 2 Nov 2026, BRD C.1.3/C.2.2's "quantity in
  boxes/pieces") — `catalog.utils.convert_qty_to_boxes` runs there too, before the
  stock-vs-on-hand comparison or the stored `qty` ever sees it, with `entered_qty`/
  `entered_uom` (new Inquiry fields, same convention) for display. Reached through
  `dealer_portal_api.raise_inquiry`/`raise_inquiries`'s own `uom` param (Box/Pcs
  exposed in the portal UI today; the backend itself accepts the full set like the
  order-side entry points do).
- **Structured dealer addresses** (`dealer_address_api.py`, BRD C.3.3) — real ERPNext
  `Address` records (Dynamic-Linked to `Customer`), not a new custom field:
  `create_dealer_address`/`update_dealer_address`/`list_dealer_addresses`, scoped to
  `address_type` "Billing"/"Shipping" (this clause's own scope, though the native field
  allows more). `Customer.custom_address`/`custom_gstin` are unrelated free-text fields
  and stay exactly as they are — two mechanisms coexisting, same precedent as
  `dealer_api.py`'s own docstring on `Customer.default_price_list`. `customer_address`/
  `shipping_address_name` are now mandatory on every `create_order`/`create_quotation`
  call (BRD says "mandatory," unqualified — and an order can't be known to be
  interstate without the address already captured), validated against the dealer via
  `sales.utils.assert_address_belongs_to`. The three self-service creation paths with
  no address-picker UI (dealer-portal Inquiry→Order/`convert_to_order`, WhatsApp
  order/quotation) fall back to `sales.utils.default_billing_shipping_for`, which
  resolves a dealer's primary (or sole) Billing/Shipping Address; a dealer with none on
  file still hits the same rejection a staff caller would — **every active dealer needs
  at least one Billing + Shipping Address backfilled via `create_dealer_address` before
  this ships**, or self-service ordering breaks for them. `order_api._serialize` also
  reports `customerAddress`/`shippingAddressName`, `isSiteDelivery` (ship ≠ bill
  address on the same order), the tri-state `isInterstate` (`sales.utils.
  is_interstate_delivery` — `None` when the Company's own Address or the chosen
  Address has no state, never guessed `False`), and the tri-state `ewayBillLikely` (a
  total ≥ `DMS Sales Settings.eway_bill_threshold_amount` is `True` regardless of
  state; otherwise falls through to `isInterstate`). This is purely informational —
  `dms_erp` makes no GSP/NIC call and stores no e-Way Bill number anywhere; actual
  e-Way Bill generation/cancellation is `india_compliance`'s own already-configured
  module, reading off these same native `customer_address`/`shipping_address_name`
  fields once a Sales Invoice exists. `create_sales_invoice` carries both addresses
  onto the invoice unchanged. Known, deliberate gap: `print_api._dealer_lines` still
  prints the old free-text `custom_address`/`custom_gstin` on document headers
  regardless of which structured address was chosen on a given order — out of scope
  this round, since print rendering isn't part of C.3.3's literal text.
- **Pick Task** (`picking_api.py`, `doctype/pick_task`) — a genuine custom doctype.
  ERPNext's native Pick List exists but is a coarser, all-or-nothing document per
  pick run; Pacific wants one row per order line with a suggested bay, a partially-
  allocatable qty, a named picker and a simple Pending/Allocated/Picked status,
  which Pick List doesn't model at that granularity. Auto-allocation reads live
  stock straight from `warehouse/utils.py` — nothing here owns its own view of
  what's on hand. Entering the Picking stage on an order auto-creates its tasks.

Sales/Management manage Inquiries/Quotations/Orders; Warehouse/Management manage
Pick Tasks; everyone reads.

- **Dealer directory** (`dealer_api.py`, Phase 9) — every module above already
  treats "dealer" as a bare native `Customer` (`Inquiry.dealer`, `Quotation.
  party_name`, `Sales Order.customer`, `Dealer Catalog.dealer` — none add a custom
  field to `Customer`), but no module ever exposed a list/get read endpoint for it.
  `list_dealers`/`get_dealer` add that: no new doctype or field, just the read
  surface over `Customer` that every other endpoint already assumed existed
  upstream. `update_dealer` only touches the credit-limit table when the value
  really changes, and treats 0 as "no dealer-level limit" (removes the row): ERPNext's
  `Customer.validate_credit_limit_on_change` re-checks every row against current
  outstanding whenever the table differs from what's saved, and the edit form used to
  send the limit on every save — so a dealer with dues and no limit got a fresh ₹0 row
  and *any* edit failed with "New credit limit is less than current outstanding".
  0-means-none is how `credit_limit.get_credit_limit` already reads it. An empty
  string for `phone`/`email`/`gstin`/`address` clears the field (an omitted key leaves
  it as is).
- **Inquiry → Purchase Requirement** (`inquiry_api.convert_to_purchase_requirement`,
  Phase 12) — closes the one Inquiry status nothing ever set: "Mapped to PO". It's a
  thin wrapper over `purchase.po_api.create_purchase_order` (which still enforces its
  own Purchase/Management role gate), not a parallel "purchase requirement" doctype —
  a requirement here is just a PO with a `custom_source_inquiry` link back, only
  allowed from an Open/Out of Stock/Pre-order Required inquiry.
- **Order channel** (`custom_order_channel` on Quotation and Sales Order, Phase 15 —
  BRD "Retail vs bulk report") — Retail / Bulk / Project, defaults to Retail. Before
  this field existed, every order in the app was *implicitly* retail — the reorder
  engine's own docstring already claimed "retail channel only, bulk/project excluded
  per BRD §12.1", but nothing tagged an order as bulk, so nothing was really being
  excluded. `create_quotation`/`create_order` both accept `channel`; converting a
  Quotation to an Order carries its channel across; `purchase.reorder_api` now
  actually filters `recentRetailSalesQty` to `channel = 'Retail'`, making that
  docstring's claim true for the first time.
- **Dealer inactivity** (`dealer_activity.py`, MOM §3.7 / action item #6) — daily
  job flags a dealer `custom_inactive` after `DMS Sales Settings.dealer_inactivity_days`
  (90) with no Sales Order, Sales Invoice (incl. Tally history), Inquiry or inbound
  WhatsApp message, and sends one in-app notification when dealers *newly* cross the
  line (to `inactive_dealer_notify_user`, else all DMS Management). Informational
  only — nothing is blocked. `Customer.creation` is only the fallback for a dealer
  with no activity at all, not a floor under real activity: the migration created
  every Customer on one day, and a live check found 265 of 394 dealers dormant.
  Monthly, `notify_active_dealer_numbers` announces the `active_dealer_numbers` list
  (WhatsApp Business compliance); what's done with that list stays outside dms_erp.
- **Reservation timeline** (`reservation.py`, ISS-2026-00711, supersedes
  ISS-2026-00635) — daily job over open Sales Orders (not Dispatched/Delivered/
  Cancelled), counted from the order date: one reminder at `DMS Sales Settings.
  reservation_reminder_day` (7) to the dealer's salesperson (Management if none),
  then — per `reservation_expiry_action` — an actual auto-cancel (default) or a
  flag for review once older than `reservation_max_days` (14). The client went
  both ways (ISS-2026-00635 flag only, ISS-2026-00711 auto-cancel), so it is a
  setting; a flagged order stays open and is not re-flagged. Both dates are stored on the order and never
  cleared, so each happens once; `order_api` returns the state as `reservation`
  (dealer-facing responses strip it entirely — see `dealer_portal_api.
  _INTERNAL_ORDER_KEYS`). Dealers get `hold` instead (`reservation.dealer_hold`):
  the shorter hold the client wants them nudged with (`dealer_hold_days`, 3),
  with a reminder flag once `dealer_hold_reminder_days` (1) are left. It is
  display only — nothing cancels on the dealer's number — and it's capped at the
  real window. Desk's Sales Order shows the staff timeline as a banner
  (`get_reservation_banner`).
- **Real stock reservation** (`warehouse.utils.available_to_promise`, BRD C.3.1)
  — "stock is reserved on confirmation" had never actually been true: confirming
  an order never reduced what another dealer saw as available, so two dealers
  could be sold the same boxes. `available_to_promise` (physical stock minus
  damage/display bay minus every other open Sales Order's own qty for that item)
  is now what `catalog.api.get_product`'s `availableStockQty` shows, and what
  `order_api._priced_order_line`/`quotation_api._priced_items` check before
  accepting a new Auto-batch line — a damaged-stock or specific-preferred-batch
  line skips it (they draw from their own separate, already-excluded pool).
  Computed live from current order stages on every call, not a stored ledger, so
  there's no separate "release" step: the moment an order ships or is cancelled
  (including `reservation.py`'s own auto-cancel), it simply stops counting. Client
  decision, 6 Nov 2026 — an item with zero stock at all (never purchased) is a
  genuine backorder, not a double-booking, and stays orderable regardless; the
  check only fires once the item has real stock already spoken for. Staff (not
  dealers — `get_reserved_stock` is deliberately not delegated through
  `dealer_portal_api`) can see *which* order(s) are holding it via
  `catalog.api.get_reserved_stock` (`warehouse.utils.reserving_orders_for_item`).
- **Delivery risk** (`delivery_risk.py`, BRD C.3.2) — daily job comparing a Purchase
  Order line's own `schedule_date` (supplier commitment) against open Sales Order
  lines' `delivery_date` (customer commitment). Nothing links a PO line to the
  Sales Order(s) it covers, so which orders are at risk is computed live every
  run — a deterministic FIFO match (oldest open order first by `transaction_date`)
  against available supply (stock on hand, then on-track in-transit/
  factory-dispatch, then delayed in-transit/factory-dispatch). A line only flags
  if its covering supply is actually delayed *and* its own `delivery_date` is
  imminent (within `DMS Purchase Settings.delivery_risk_eta_buffer_days`) — a
  delayed PO alone, or a shortfall with no delay involved at all (that's
  `purchase.reorder_api`'s territory), doesn't flag. Flags once
  (`custom_delivery_risk_flagged_on` on Sales Order Item, never cleared) and
  notifies the dealer's salesperson + Management, same split `reservation.py`
  already uses. "Dealer notification" (BRD's own wording) stays log-only to the
  salesperson — the only real outbound send anywhere in this app is
  `comms/api.py`'s availability/price auto-reply, always a direct reply to
  the dealer's own just-received WhatsApp message (see that module's own
  docstring); this delivery-risk notification is a different, staff-facing
  path with no inbound message behind it to reply to, so it doesn't get a
  second pretend-send path for that same unsolved gap. `reports/delivery_risk.py`'s
  `delivery_risk_window` is the forecasting/stock-window report over the same
  computation, filterable by customer/item/supplier.
- **ERP -> Tally sync — DISABLED, in development** (see `hooks.py`: hooks commented out,
  no custom fields on migrate, agent endpoints refuse until `TALLY_SYNC_ENABLED`).
  (`tally_sync.py`, client request Oct 2026 -- not in the BRD,
  which scopes only a one-time migration). Tally stays Pacific's live books on an
  office PC the cloud can't reach, and Tally can't push, so it is pull-based: the
  agent in `tools/tally_sync_agent` (on the Tally PC) asks `get_pending_invoices` for
  submitted Sales Invoices ticked "Sync to Tally", posts each to Tally's XML port and
  calls `report_sync_result`. All mapping lives here, not in the agent: ledger = ERP
  account minus the company suffix, godown = warehouse name ("X (Main)" is Tally's
  parent godown X), batch = `tally_batch_name` / label without the " - <item>"
  suffix, qty in Tally's own "N Box M peices" text. Pacific's Sales voucher type
  numbers itself (PI/NNNNN/26-27), so the ERP invoice number goes in the voucher's
  Reference -- the agent's duplicate check matches on that, and Tally's real number
  is saved back on the invoice. Invoices that already carry a Tally voucher no/GUID
  came from Tally and are never sent back (the loop guard for the future Tally -> ERP
  direction). Not built yet: cancel/amend after sync only leaves a note (cancel the
  voucher in Tally by hand); credit notes are skipped; IRN stays with the ERP.
  Paisa gaps are booked the way ERPNext's own GL books them: a line-level discount
  drift goes onto the last line, a "Discount on Grand Total" gap goes to Round Off
  (ERPNext posts e.g. Round Off 0.13 = 0.12 rounding + 0.01 gap). A non-batch item is
  sent without a batch and Tally files it under its own "Primary Batch". The sync
  fields are only ever written straight to the DB, so a save/cancel from a stale open
  copy would overwrite them -- `_sync_state` restores them from the copy Frappe loaded
  just before the save.

- **Salesperson targets (BRD C.12.3 follow-up, 26 Oct 2026)** — `sales_target_api.py`
  and its own `DMS Sales Target` doctype (one row per salesperson per calendar
  month). `set_salesperson_target` is a Management-only upsert keyed on
  (salesperson, month) -- a second call for the same month updates the existing row
  rather than creating a duplicate. `salesperson_target_progress` is the actual
  report: for every salesperson with a target set in the given month (default: the
  current month), it sums the submitted Sales Order value of every dealer
  `custom_salesperson` assigns to them -- same dealer-ownership rule and Sales Order
  source `reports.sales_reports.salesperson_assignment_report` already uses, just
  scoped to one month instead of all time. A salesperson with no target row for the
  month doesn't appear in the report at all; there's nothing to measure progress
  against. Deliberately flat: one ₹ figure against all of a salesperson's dealer
  order value, no per-channel split and no dealer-level sub-targets -- nothing in
  the BRD or sheet asks for more than that.

- **Dealer portal availability (17 Nov 2026)** — dealers no longer see stock. The portal
  asks `dealer_portal_api.check_availability` once a quantity is typed and shows only
  "Available" / "Not available" *for that quantity* (`_line_is_available`: the same
  `available_to_promise` number the catalog used to print, compared with the boxes asked
  for). `available` stays whole-quantity -- it is what the order gate and the inquiry rows read, so a
  line that is only partly there is still not orderable. (19 Nov 2026: the response now also says
  how much of a short line there is -- `availableBoxes`/`shortfallBoxes` -- and the screen shows
  "Partly available" instead of a bare "Not available".) Plus the batch split the system will use
  (`_batch_split`, largest batch first, only the boxes asked for, never a batch's own on-hand), now
  for the available part of a short line. `inTransit` is stock already on an open warehouse-bound
  PO: the first arrival's boxes/date/days (the lines due on the earliest expected date, not the whole
  pending quantity, which would overstate what lands first) and `totalBoxes` on order; a late PO
  reads 0 days, an undated one has no days; drop-ship lines are excluded. The per-line `available` flag also rides on every dealer-facing inquiry row,
  and `convert_to_order` refuses an enquiry with an unavailable line -- the portal hiding
  "Create order" is a display hint; this is the real gate. A dealer can still raise an
  enquiry or ask for a quotation on it. The batch *picker* is hidden in the portal UI
  (`SHOW_BATCH_PICKER`) but `preferred_batch_no` and its backend checks are untouched.
- **Dealer Purchase Order (20 Nov 2026)** — `customer_po.py`, doctype `Dealer Purchase Order`. The customer's PO (a
  JPG/PNG/PDF) is a document of its own, not fields on the Inquiry: a PO can arrive before any inquiry exists, from the dealer
  portal, by staff or over WhatsApp, it gets replaced and reviewed, and one PO links forward through the whole chain --
  `inquiry`, `quotation`, `sales_order` Links (each must be the PO's own dealer's; the doctype validates it). The Inquiry shows it
  as a Connection. Links fill in by hooks, not by edits to quotation_api/order_api, so every creation path links the same way:
  `link_po_to_quotation` (Quotation after_insert, via `custom_inquiry`) and `link_po_to_order` (Sales Order after_insert, via
  `custom_source_type/ref`, which also links the file onto the order). Three separate pieces so none can break another.
  (1) *Attach*: type from the file's first bytes (not its name), 10 MB cap, a **private** File on the document, then
  `frappe.enqueue(..., enqueue_after_commit)`; never talks to an AI. The dealer's `attach_po(inquiry)` creates the inquiry's PO or
  replaces its file; staff can also add one with no inquiry at all (`create_dealer_po`) and link it later. (2) *Check*
  (`run_check`, background): reads the PO through `pilot_assist.api.ai_api.read_po_image` (imported inside the job, so a site
  without pilot_assist still works), maps each printed row to an Item (exact code, then the dealer's own code, then a name match
  >= 0.8), converts sqft/pcs/sqm to boxes with the order rule, and compares with the furthest-back linked document that has items
  (inquiry, else quotation, else order; a PO linked to nothing is only checked for rows it cannot map or read). `compare_lines`
  writes flags: `missing`, `qty_diff`, `extra`, `unmatched`, `unreadable`. The PO number and date it reads fill the document only
  if staff have not typed them. Any failure ends as status `Unavailable` ("review by eye") or `Needs review`; nothing raises. The
  AI is never shown the linked items -- it reads what is printed and the comparison is ours. (3) *Gate*: `assert_po_attached`,
  called by the dealer's `convert_to_order` and `accept_quotation`, and only when DMS Sales Settings > `require_po_attachment` is ticked (off by
  default, so nothing changes until a site opts in); it checks that a PO is on file, never what the check made of it. Staff and
  WhatsApp paths are not gated. Once an order exists the file can no longer be replaced (the order carries its
  own link to the same stored file; `content_hash` is kept so deleting one File row never removes the other's file). The check
  result and flags are staff-only: `dealer_portal_api.get_my_po` / `attach_po` return only `{required, attached, fileName}`.
  Flags never block an order. The portal asks for the PO on the screen that *sends* the enquiry ("Review & send" ->
  "Send enquiry"), both the number and the file optional: `raise_inquiries(..., customer_po)` keeps the number on the
  Inquiry (it is what `make_sales_order` copies to the order's `po_no`, and it becomes the Dealer Purchase Order's number), then
  the portal calls `attach_po`. A file that fails to upload does not undo the enquiry.
  A quotation waiting to be accepted takes the PO the same way (`attach_quotation_po`), and the enquiry's PO carries over to
  it, so a dealer is not asked twice.
  **What a dealer sends is a draft (20 Nov 2026).** `convert_to_order` now saves a DRAFT Sales Order (`draft=True`): no stock
  reserved, the enquiry not yet closed, one draft per enquiry. Pacific reviews it and the PO, then submits it from the staff app
  (`order_api.submit_draft_order`, which replays every gate -- credit limit, channel, duplicate PO -- and closes the enquiry). The
  dealer sees their own draft (Orders list, order page: "Awaiting confirmation"), never one staff are preparing:
  `_is_dealer_draft` is true only for a draft whose Inquiry points back at it via `linked_sales_order`, which `convert_to_order`
  sets. The order's owner reads Administrator (`_run_as_system`), so ownership cannot mark a dealer draft.
  **Withdrawing a draft (18 Dec 2026).** `cancel_my_order` on a dealer's own draft deletes it (`_withdraw_dealer_draft`) and
  frees the enquiry, instead of marking it Cancelled: a draft left behind kept blocking the enquiry ("already sent an order"),
  and saving it as the dealer failed with a blank permission error (ERPNext re-reads Item, which the dealer role cannot). A draft
  staff are preparing is refused. A confirmed order still goes to Cancelled in place, or to Approvals after 24 hours.
- **Dealer roles per phone number (24 Nov 2026)** (`dealer_roles.py`) — a dealer has several people, so the role sits on the
  number: `Customer.custom_phone_role` (main) and `Dealer Phone.role` (extras), Dealer Accounts or Dealer Sales. Each number
  signs in as its OWN portal User (`auth.dealer_api._dealer_portal_user(dealer, phone)`, `User.custom_dealer_phone`); the main
  number keeps the account every dealer already had (blank `custom_dealer_phone`), which is also what email + password resolves
  to. The role is read live off the phone on every request, never copied onto the User, so a staff change applies at once and
  a removed number stops working. What a role may do -- see prices, view quotations, view sales orders, raise a sales order,
  view invoices -- is two columns of tick boxes in DMS Sales Settings, read straight from `tabSingles` because
  `get_single_value` answers 0 for an unsaved box and the shipped default for Accounts is ON (Sales: OFF). That mismatch is also
  what the Desk form shows: an unsaved Single draws every box unticked, so a site that never saved the form showed "See prices"
  unticked while dealers still saw prices, and the first save stored 0 for every box. `patches/store_sales_settings_defaults`
  (and `after_install` for a new site) writes each shipped default that has no stored row, so the form matches what is in
  force; a value anyone has saved is never overwritten. A blank role counts
  as Accounts, so existing users lose nothing on deploy. Every gated `dealer_portal_api` endpoint calls
  `dealer_roles.require(...)` first; money is removed by key (`strip_prices`, recursive -- the order embeds invoices, the invoice
  embeds taxes and receipts) from quotation, order, invoice and enquiry responses when *see prices* is off. `my_profile` returns
  `role` and `permissions` so the portal can hide controls; the server is still the gate. Staff set roles through
  `update_dealer` (`phoneRole`, `additionalPhones[].role`) or in Desk on the Customer. The catalogue (`get_catalog`,
  `get_item`, `resolve_code`, `suggest_alternatives`, all through `_catalog_entry`) is open to every role, but its `price` is
  left out -- the key is absent, not null -- when *see prices* is off; null means "no price resolved" (the portal says Price on
  request), so a null for a role that may not see prices would wrongly say a price exists. The permission is worked out once per
  list and passed in (`with_price`). Not gated (not in the agreed list): enquiries, PO attach, `my_dues`, `cancel_my_order`.
- **Dealer catalog speed** — `get_catalog` resolves the item set, filters, search and paging
  in SQL (`_catalog_where`) instead of pulling ~4,300 codes into Python and back into `IN`
  lists, and `item_codes_with_batch` reads the Batch table's own `item` link instead of
  scanning the stock ledger per typed word. Listing rows load the Item through Frappe's
  document cache; the detail page (`every_batch=True`) still loads it live. Output was checked
  identical to the previous logic (selection for every scope/search/category; 150 serialized
  items key-for-key).

## Draft invoices and payment terms

`create_sales_invoice` and `create_consolidated_sales_invoice` save a **draft**; `invoice_api`
posts it (`submit_sales_invoice`), changes its terms (`update_draft_sales_invoice`) or deletes
it (`delete_draft_sales_invoice`). One draft per order at a time, because ERPNext counts only
submitted invoices as billed. Drafts are never shown to the dealer.

Quotation, order and invoice endpoints take `payment_terms` (a Payment Terms Template). A
quotation's terms carry into its order, an order's into its invoice. Choosing terms with a lower
advance than the dealer's is for Management only (`sales/payment_terms.py`), since the order's
terms drive the dispatch advance gate.

## Supplier delivers to the dealer (drop shipping)

`drop_ship.py` sends a whole order, or some of its lines, straight from the supplier to the dealer.
`create_drop_ship_orders` makes one draft Purchase Order per supplier, addressed to the dealer;
`mark_delivered_to_dealer` records the delivery on the submitted one. It uses ERPNext's own
drop-ship fields, so those lines never reach a Delivery Note, Bin reserved quantity or our stock.

- A line is the supplier's only while a live purchase order carries it. Purchase Order document
  events keep that true, so deleting or cancelling the order (in the staff app or Desk) returns the
  line to the warehouse, including its pick task.
- Splitting is by whole line. A line already picked or invoiced can't be sent to a supplier.
- Supplier lines are invoiced once delivered; warehouse lines once dispatched. An order supplied
  wholly by suppliers goes from its open stage to Delivered when the last purchase order is marked.
- An order with a live supplier order can't be cancelled and isn't auto-cancelled by the
  reservation job. The dealer is told only that delivery is being arranged: supplier names and
  purchase orders are stripped from every dealer payload.

## Quote requests, factory checks and discounts

- A quote request makes a *draft* (`quote_requests.py`): nothing reaches the dealer until Accounts
  submits it, and the draft number is stripped from every dealer payload.
- "Being checked with the factory" is shown only when `Inquiry.factory_check_requested_at` is set,
  which happens only once somebody in Purchase was actually notified (`shortfall.py`).
- `submit_draft_quotation` queues a discount for approval instead of refusing it. The request records
  the discounts asked for; a draft raised above them afterwards is not covered.
- A typed rate on a saved draft is not kept at submission: the draft is repriced from the dealer's
  price (`_lines_from_items`).

## Freight

Freight is typed before GST in the Freight field of a quotation, sales order, delivery note or sales
invoice. `freight.py` (a `before_validate` hook, so Desk and the apps behave alike) keeps it as the
first row of the taxes table, posted to **DMS Sales Settings > Freight Account**, and points the GST
rows at it so GST is charged on goods plus freight.

- Only the row it marks is changed. A freight charge typed into the taxes table, or imported from
  Tally, is left as it is.
- A delivery note or invoice for part of an order takes freight in proportion to the value of its
  goods; the last part takes the remainder. Staff can change the figure on the draft afterwards.
- A return starts with no freight.
- The delivery pincode is kept on the quotation and on the order; it only feeds the Transport Rate
  suggestion in the apps, which never fills Freight by itself.
- `quotation_api` and the dealer portal report freight on its own line, so they leave the charge row
  out of `taxes` and, for the staff app, out of `total`.
- Quotations saved before this carry freight outside their totals. An order made from one adds the
  charge and its GST.

## ERP Desk
**A delivery note made with ERPNext's own Create button (18 Dec 2026)** is refused on an order that is not yet Dispatched
(`order_api.guard_native_delivery_note`, a `before_submit` hook): it skipped the advance and picking checks and left the staff app's
stage at Confirmed. Dispatch on the order (the button `public/js/dms_order_actions.js` adds) posts the same note with those rules;
`flags.dms_prevalidated` marks that path. A second note on an order already Dispatched, and returns, pass.


Sales Order has buttons for the fulfilment steps, advance confirmation, dispatch date and dealer PO
(`public/js/dms_order_actions.js`), and the list can make one invoice for several orders. Dealer Purchase
Orders are added, viewed and reviewed from Desk (`public/js/dms_dealer_po.js`); uploads go through
`customer_po`, so the file is validated and private.
