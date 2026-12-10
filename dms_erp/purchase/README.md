# Purchase

Phase 4: Purchase Orders, Requirements / reorder-suggestion engine. Implemented.

- **Purchase Orders** (`po_api.py`) — ERPNext's native `Purchase Order` /
  `Purchase Order Item`, submitted immediately on creation (no separate draft/
  approval step — "Raise PO" is one action, matching the frontend). Only
  supplier-confirmed readiness (`readyQty`, BRD §13.2), free-text remarks, and
  (Phase 12) a `custom_source_inquiry` link are Custom Fields; `receivedQty` is
  ERPNext's own native `received_qty`, kept accurate because
  `warehouse/allocation_api.py` links the Purchase Receipts it posts back to the
  PO line they fulfill. `custom_source_inquiry` is set when a PO is raised via
  `sales.inquiry_api.convert_to_purchase_requirement` rather than directly.
  The manually maintained payment status/date and overdue-return flag are
  `allow_on_submit` fields because the PO is submitted at creation and those
  values change later through `po_api.mark_po_paid` / the overdue-return job.
  `list_pending_po_lines`/`list_materials_ready_for_pickup` (Phase 16) are public,
  line-level read helpers factored out of `dashboard.purchase_dashboard`'s inline
  SQL — shared by that dashboard tile and the `reports` module's Purchase Pickup
  Plan/PO Pending reports instead of existing as duplicated queries.
- **Reserved stock in the reorder formula** (BRD C.4.1: Net available = Current stock − Reserved +
  In-transit). `reservedQty` is the boxes on submitted Sales Orders not yet Dispatched / Delivered /
  Cancelled — the same "holds stock" rule `sales/reservation.py` uses — not ERPNext's
  `Bin.reserved_qty`, which only falls on a Delivery Note this app doesn't post, so it would only
  ever grow. All channels reserve; only retail drives the target. Suggestions also carry the BRD's
  review columns (`inTransitQty`, `availableQty`, `avgMonthlySales`, `leadTimeDays`,
  `lastPurchaseDate`, `status`/`statusLabel`, `reorderFrequency`). Reorder frequency follows BRD D.2:
  a Select on the Series ("reorder cadence"), copied onto each new Item (`custom_reorder_frequency`, C.4.1's
  "item-level") and editable there. It is planning context only -- the BRD gives it no part in the formula, so
  it never changes `suggestedQty`. The BRD's "supplier/item-group filter" on the review screen is
  client-side only (`requirements.tsx`) -- `reorder_suggestions` already carries `defaultSupplier`
  and the item's category is on the product record, so there's no server-side filter to add.
- **Drop-ship** (BRD C.3.3) — a PO that ships straight from the supplier to the end
  customer, never into this app's own warehouse stock. Three Custom Fields on
  `Purchase Order` (`purchase/setup.py`): `custom_drop_ship_sales_order` (Link →
  Sales Order, one-directional — the reverse view is `order_api._serialize`'s
  computed `dropShipPurchaseOrders` list, not a stored field on Sales Order), and
  `custom_customer_billing_address`/`custom_customer_shipping_address` (Link →
  Address, read-only) — a one-time snapshot of that Sales Order's own addresses at
  PO-creation time, same "snapshot not live link" convention Route Plan Stop
  already uses for a Supplier's GPS, so a later edit to the Sales Order's address
  never silently rewrites an already-placed drop-ship PO.
  `po_api.create_purchase_order(..., drop_ship_sales_order=...)` (`po_api.py:152-166`
  for the validation, `:180-182` for the snapshot write) requires the named Sales
  Order to be submitted with both addresses already set — no item/qty
  cross-check against it, same house convention as `vendor_enquiry`/
  `reorder_plan`, since a drop-ship arrangement can legitimately have a
  different pack breakdown.

  A drop-ship PO's material is never real warehouse-bound supply, so every query
  that treats "open PO qty" as available/bookable stock excludes it:
  `reorder_api._grouped_open_purchase_orders` (`reorder_api.py:108`, covering both
  `reorder_suggestions()` and `reorder_plan_api.py`) and
  `po_api.list_materials_ready_for_pickup` (`po_api.py:370`).
  `po_api.list_pending_po_lines` (`po_api.py:269`) is the one deliberate
  exception — a drop-ship PO is still a real thing Purchase needs to follow up
  on with the supplier, so it stays in that list with a `dropShip: true` flag
  instead of silently vanishing from a report that still needs it. Defense in
  depth at the actual booking chokepoints, since someone can still pass a
  drop-ship PO line's name directly: `pickup_run_api.py:124-140`,
  `route_plan_api.py:131-146` and `warehouse/inward_api.add_truck`
  (`inward_api.py:151-159`) all refuse a line whose parent PO has
  `custom_drop_ship_sales_order` set.

  Raising a drop-ship order from the dealer's order, line by line, and recording its delivery is
  `sales/drop_ship.py` (see the sales README). Such a draft keeps the order's supplier, items and
  quantities; only its date and remarks can be edited. Its received quantity reads 0 until it is
  marked delivered, because ERPNext fills that field as soon as the line is saved.

- **Reorder-suggestion engine** (`reorder_api.py`) — fully real as of Phase 10.
  `currentStock` and the safety-stock/non-reorderable logic were real from Phase 4
  (Phase 3's live Bin aggregate); `missedDemandQty`, `pendingInquiryQty` and
  `recentRetailSalesQty` were honest zero placeholders until Phase 5 (Inquiries/
  Orders) existed to supply them, and Phase 10 wires them up: the first two are
  grouped `Inquiry.qty` sums over the appropriate slices of Inquiry's 10-state
  lifecycle, and `recentRetailSalesQty` is a trailing-180-day submitted Sales
  Order Item sum, converted to a daily rate and projected across the item's own
  `lead_time_days` to add a real "expected demand during lead time" term on top
  of the flat safety-stock floor. Phase 13 adds `openPurchaseOrderQty`/
  `openPurchaseOrders` — a suggestion has no id of its own to tag a PO against
  (it's a live per-item computation, not a stored row), so "already ordered"
  means "sum of open PO lines for this item, still pending receipt", netted
  straight out of `raw_need` so `suggestedQty` drops once a PO already covers it.
  Phase 15: `recentRetailSalesQty` now actually filters to `Sales Order.
  custom_order_channel = 'Retail'` — this module's own docstring always claimed
  "retail channel only, bulk/project excluded per BRD §12.1", but until Phase 15
  added the channel field to Quotation/Sales Order, nothing existed to exclude.
  Phase 17 adds `sales_velocity_by_item()`, a public wrapper over the same
  grouped query, for the `reports` module's Fast/Slow-Moving Product Report.

`Product.stockQty` (Phase 2) now reads real data from Phase 3's Bin aggregate
instead of a `0` stub, now that Warehouse exists.

- **Pickup Run** (`pickup_run_api.py`, new doctypes `Vehicle Type` / `Pickup
  Run` / `Pickup Run Item`) — the capacity-aware planning layer in front of
  `list_materials_ready_for_pickup`. A run groups one or more supplier-ready PO
  lines onto one truck, scoped to a single supplier (no multi-stop/multi-supplier
  routing is modeled) and validated against two things before it can be created
  or edited: the PO line's own remaining ready-for-pickup qty
  (`po_api.remaining_ready_qty_for_line`, extracted from
  `list_materials_ready_for_pickup`'s own math and extended to also net out
  other still-Draft runs' reservations, so two drafts can't double-claim the
  same stock) and the chosen `Vehicle Type`'s total box capacity. `Vehicle Type`
  is a small user-maintained master (name + `capacity_boxes`) — there's no real
  fleet/registration doctype; the truck itself stays a free-text plate number
  per run, same as `Inward Truck.vehicle_number` already was. Dispatching a run
  doesn't replace Inward Truck's own gate/unloading/put-away flow — it creates
  one real `Inward Truck` for the run, with a row per line, via the same `inward_api.add_truck`
  every direct booking already goes through, tagged back via a new `pickup_run` field
  on Inward Truck for traceability; everything downstream is untouched.

- **Suppliers** (`supplier_api.py`) — the same gap `sales.dealer_api` closed for
  Customer, closed here for `Supplier`: every module (`po_api`, `pricing.api`,
  `allocation_api`, `inward_api`) already treats "supplier" as a bare native
  Supplier id, but no read endpoint over it ever existed. `list_suppliers`/
  `get_supplier`, no new doctype or field. Unlike Customer, Supplier has no
  per-company credit-limit child table to resolve — nothing else to net out.
- **Transporter & Vehicle Master** (`transporter_api.py`, new doctypes
  `Transporter` / `Transporter Vehicle`) — masters the Morbi→Bengaluru
  full-load fleet (BRD C.1.7), now consumed by `Route Plan` below. ERPNext's
  own transporter concept (a checkbox on Supplier) doesn't model
  vehicle-type capacity, so a real custom master is required — same reasoning
  as `Vehicle Type`, whose permission pattern (`DMS Purchase` full CRUD,
  `DMS Warehouse`/`DMS Management` read-only) this follows, since both are
  masters rather than an execution flow like `Pickup Run`. Deliberately
  **not** the same doctype as `Vehicle Type`: that one is box-capacity for
  Pickup Run's warehouse-pickup check, a different concept from this
  module's tonnage/mode fleet, despite the shared name. Vehicle Number is
  enforced unique across every transporter's fleet in this API layer (not
  the child-table JSON — Frappe's `unique` flag isn't reliable on child
  fields), since a real registration number is unique in reality and a
  collision here is almost certainly a data-entry mistake. Driver
  name/mobile stay plain optional fields on the vehicle row, not a linked
  Driver master — none exists anywhere in this app, and BRD explicitly notes
  a driver is "assigned on a pickup plan", not permanently tied to a
  vehicle.

- **Route Plan** (`route_plan_api.py`, new doctypes `Route Plan` / `Route
  Plan Stop` / `Route Plan Item`) — BRD C.5's actual multi-stop, multi-supplier
  pickup route planning, which `Pickup Run` (above) deliberately never was
  and still isn't: `Pickup Run` stays exactly as-is for a simple
  single-supplier booking, this is the separate module for routing several
  suppliers' ready PO lines onto one truck/container run. Links to the real
  `Transporter`/`Transporter Vehicle` fleet (tonnage + mode), not Pickup
  Run's `Vehicle Type` (box capacity only — a different, disconnected
  concept despite both being "vehicle" masters). Each stop snapshots its
  Supplier's GPS (`custom_latitude`/`custom_longitude`, BRD C.1.6) at the
  time it's added, never a live read, so correcting a Supplier's pin later
  never silently rewrites a dispatched plan's own historical route.

  Stop sequencing and leg distance/time come from `routing_client.py`
  (openrouteservice, or Google Routes on a site with only a Google key) in two
  modes: `optimize_route` lets the provider choose the order;
  `resequence_route_stops` instead measures a staff-chosen fixed order after a
  manual drag-reorder, so totals are never left stale after a hand edit. The
  route's fixed depot origin lives on `DMS Purchase Settings.
  route_origin_latitude/longitude` — business data (the warehouse's own GPS
  pin), not a credential, unlike the routing API key itself
  (`dms_erp_openrouteservice_api_key`, see the root `README.md`).

  Both also record the drive back to the origin (`return_leg_*`), and the plan's
  totals cover the whole round trip. Adding a stop clears every measurement until
  the next optimize or reorder.

  Both calls also store `route_polyline` — the encoded-polyline string
  for the real road path, not just the straight line between stop points.
  `dms_erp` treats it as opaque (never decodes it; that's the frontend map's
  job) and it's `null` until the route has been optimized at least once.
  Re-running optimize/resequence always overwrites it with the freshly
  measured geometry, same as the distance/duration totals.

  `po_api.remaining_ready_qty_for_line` nets a PO line's remaining
  ready-for-pickup qty against Draft reservations from **both** booking
  models now (`exclude_pickup_run`/`exclude_route_plan`), so a line can't be
  double-booked across Pickup Run and Route Plan, or between two plans of
  either kind. Dispatching a Route Plan creates one `Inward Truck` per supplier
  (a row per line), as Pickup Run's dispatch does for its one supplier, tagged via Inward Truck's new
  `route_plan` field; an overloaded plan (total weight over the chosen
  vehicle's `capacity_tonnes`) is flagged as a warning in the dispatch
  response, not blocked — BRD asks for "overload warnings", not prevention.

  Explicitly not built here (a later round): live GPS tracking of a
  dispatched truck, per-stop arrival/dwell/departure capture (BRD C.5.1 —
  there's no planning layer to track *against* until this one exists), any
  `approvals` gating (BRD C.11 trigger #5 is a plausible future fit for
  cancelling a Dispatched plan, not assumed here), any link to
  `sales.freight_cost_api`'s own independent freight-estimate tracking, and
  container-vs-truck auto-selection (staff picks at creation time — BRD's
  "prefer container for planned orders" guidance has no crisp formula to
  codify yet).

- **BRD fleet + weight-based capacity** (Phase 1 task 1.7, BRD C.1.7) — `setup.seed_brd_fleet` (run by
  `bench migrate`) adds the 11 confirmed Morbi → Bengaluru vehicle types with tonnes and mode; it never changes
  or removes existing types. Vehicle Type's box capacity is now optional: a pickup run is checked against
  `capacity_boxes` when set, and by weight against `capacity_tonnes` when every line's item has a weight per
  box (`pickup_run_api._check_weight_capacity`) — skipped rather than guessed when a weight is missing.
- **Supplier contact** (client finding 7.3) — `custom_phone` / `custom_email`, plus india_compliance's own
  `Supplier.gstin` when that app is installed. The bank account is ERPNext's own
  `Bank Account` (party_type Supplier, `is_default`), read/written through `bank` on create/update_supplier --
  not a custom field, so Payment Entries see the same record. Only the default non-company account is managed;
  others set up in Desk are left alone. The `Bank` master is created on first use.
- **Box stickers before goods arrive (sheet 7.6, 26 Oct 2026)** — `get_po_sticker_data`/
  `print_po_stickers`/`render_po_stickers_html` mirror `warehouse.allocation_api`'s own box-sticker
  functions exactly (same QR payload shape, same 4x2in label CSS, reused via import rather than
  duplicated), but keyed off a PO line instead of a Bay Allocation — so a label can be printed the
  moment a PO is raised, before the truck even leaves the supplier, not only after put-away. There
  is no batch or bay yet at this point (`batchNumber`/`bayCode` are always `None`; the rendered
  sticker shows "Pending allocation" / "TBD"), and this sticker is never fed into `resolve_scan` —
  it's a physical label only, replaced by the real post-allocation sticker once the goods are
  actually received and allocated. Gated by `PO_STICKER_ROLES` (Purchase or Warehouse), since
  either team may be the one tagging material before it reaches the bay.

- **Ready quantity** (`po_api.set_line_ready`) — typed by hand once the supplier says material is ready; there is no
  supplier-facing channel, so the app now tells the people who act on it: saving a new non-zero number sends a Notification Log
  to every other Purchase and Warehouse user (not Management, not whoever saved it; the same number again or 0 tells nobody).
  It must not exceed the line's ordered qty and is refused rather than quietly cut down, so a typo (2000 for 200) is visible.

## One reorder draft per supplier

`reorder_drafts.py` adds each newly urgent item to its supplier's open reorder draft rather than making
one order per item, and Purchase Requirements can tick several items of one supplier into that draft
(`combine_reorder_draft`). Only drafts marked `custom_reorder_draft` (or, for older ones, remarked
"Reorder suggestion:") are touched, and an existing line is never rewritten.

## Rates on orders and receipts

Orders raised in the app had no rate, so stock came in at zero value. `rates.py` suggests one: the
approved purchase cost, else the last price this supplier invoiced, else anyone's, else the item's
last purchase rate, else a proposal not yet approved. Purchase invoices are read directly because
`last_purchase_rate` is blank on many items migrated from Tally.

An order line with no rate gets the suggestion on save; a typed or existing rate is never replaced.
Goods put away with no order take the same suggestion. Goods against an order keep the order's rate,
even zero, because ERPNext checks a receipt's rate against its order. Nothing known means zero, and
the app and Desk ask before submitting it. Rates on orders are sent only to Purchase, Management and
Finance; warehouse screens get the names of unpriced items, not figures.

## Map coordinates

Supplier locations and the route start point are checked on the document (`coordinates.py`), so ERP
Desk is held to it too: out-of-range values are refused, and on an Indian site so is a pair typed the
wrong way round, which otherwise shows up only as a route that can't be worked out. Only a changed
pair is checked.

## Vehicles from Tally

`tally_vehicle_import.py` builds the Transporter master from the migrated `Tally Vehicle` records. It is
run by hand (see its docstring), reports first, and can be run again. Vehicle capacity is optional (0 =
not known) because Tally holds none; every capacity check is skipped for such a vehicle.

`export_sheet(path)` writes the same result as an Excel file in Data Import's layout for Transporter (one row per vehicle under its transporter), for a site that has the Tally records but not the master and should get it by upload. It ignores what the site already has, and leaves Supplier blank because linking one also ticks Is Transporter on it, which an upload cannot do.

## MSME reminders and pickup suggestions

- `msme.py` flags each unpaid MSME bill once (`custom_msme_reminded_on`), one notification per
  supplier. "Unpaid" is the ERP's outstanding amount; Tally-only payments are not seen.
- `suggest_pickups` only suggests: days are counted to the PO line's Required By date, under
  `urgent_transport_days` is a truck, otherwise a container. Load fit and waiting for a full
  container are not decided here.
- `fullLoads` works from the truck outward (`pickup_combos.fill_registered`): whole orders, from one
  supplier or from suppliers near each other, that come closest to a registered transporter vehicle's
  tonnage. Per-supplier suggestions can't show this, since a supplier's backlog may be far more than
  a small truck while two of its orders fill it exactly. Only registered vehicles, only two or more
  orders, only from `full_load_min_fill_pct` (default 70); an order with an unweighed item is left out.
- A round trip is about as long in either direction, so `pickup_combos.homeward_order` turns the
  routing service's order to the one that carries less weight over less distance: out to the far stop
  empty, collecting on the way back. Applies to `optimize_route` and the preview, never to an order
  staff dragged by hand. It only reverses; it doesn't trade extra kilometres for a lighter run.
- `route_plan_api.preview_route` measures a route without saving a plan, for the map shown while
  planning, on suggestions and on a single-supplier run. Answers are cached for a day because the
  suggestion list asks for the same routes each time it opens and the routing service is metered.
  Unlike `optimize_route` it never raises for want of a route: the stops come back with a message.

## Purchase requirements

A requirement is ERPNext's Material Request (type Purchase) rather than a new doctype: it already
exists in Desk and ERPNext already tracks how much of each line is ordered. It can be raised on its
own and ordered later (`requirement_api.order_requirement`), or is recorded when an order that came
from an inquiry, the suggestions, a reorder plan or a vendor enquiry is **submitted**
(`record_on_order_submit`, a `before_submit` hook so Desk behaves the same). Not at draft time: a
deleted draft would leave an open requirement with nothing behind it.

Needs `bench migrate` for the fields on Material Request and Purchase Order, and a Default
Warehouse in Stock Settings (or on the item).

The staff app calls the saved list "Material Request" (it is the Material Request list); the
calculated suggestions are the **Purchase Requirements** report in Desk. The report only reshapes
`reorder_suggestions` rows -- a second formula would drift from the screen buyers use -- and stores
nothing, which is why it has no list of its own to find.

## Purchase receipts and purchase invoices raised here

- Draft, submit, then cancel / amend through `document_api`, on ERPNext's own documents and mappers.
- A receipt (`receipt_api.py`) is the second way goods come in; truck put-away stays the first. An order
  with a truck still on its way is refused a receipt, and ERPNext refuses receiving more than ordered,
  so the same boxes aren't counted twice. Submitting writes Bay Allocation records, as put-away does;
  cancelling removes them (and reopens the truck, if put-away made the receipt). The pickup planner
  offers no more than is still outstanding on the line.
- A purchase invoice is raised from an order or a receipt only. Lines needing a purchase account take
  the one last used for the item (then the company default, then the last used at all), shown before
  saving. A supplier bill number is required to submit.
- Only drafts raised from an order or receipt are listed or editable: Tally and Desk drafts are not.
- Risk to know: a bill entered in Tally and also raised here is booked twice, and with ERP to Tally
  switched on for the type, one raised here is queued to be sent.

## ERP Desk

Pickup planning can also be done in Desk: the page `dms-pickup-planner`, buttons on Pickup Run, Route
Plan, Sales Order and Purchase Order, and the shared dialogs and map in `public/js/dms_pickup.js`. All of
them call the same server methods as the staff app.

A Desk save goes straight to the document, so the rules live there: `check_run`, `check_plan` and
`check_transporter` run on every save, and dispatching books the Inward Trucks (`book_trucks`) however
the status was changed.

Placed purchase orders have Update Ready Quantity, Mark Paid and Print Box Stickers. Both fields are
editable on a submitted order, so their rules are in `po_api.before_update_after_submit`. Reorder Plan has
Generate, Mark Reviewed, Create Purchase Orders (drafts, one per supplier) and Close.

A Transporter may be linked to a Supplier marked Is Transporter. Dispatch then puts that supplier and its
GST Transporter ID on the delivery note and invoice, which is what the e-Way Bill reads.

## Supplier enquiry for out-of-stock items

A dealer inquiry with an out-of-stock line raises a Vendor Enquiry to the item's default supplier
(`supplier_enquiry.py`): at most one per item per 24 hours, and none once the waiting quantity reaches
DMS Purchase Settings > Order Threshold (150 boxes by default; 0 = no threshold). It is only emailed when "Email Supplier
Enquiries" is ticked. Draft purchase orders are unaffected. Items with no default supplier are skipped.
