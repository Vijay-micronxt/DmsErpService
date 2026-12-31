# dms_erp — DMS

Custom Frappe app backing Pacific Inc's internal ops system (installed into an
existing ERPNext site). Serves the `pacific-tileflow` React/TanStack SPA over a
pure JSON API — no Frappe Desk, no cookies, no redirects.

## Two-factor sign-in for staff

One setting covers Desk and the staff app: System Settings > Enable Two Factor Authentication, and the
Two Factor Authentication tick on each staff role. Frappe ticks the **All** role when it is switched on;
untick that to limit it to employees. A working outgoing Email Account is required first, or covered
users cannot sign in. The staff app always sends the code by email (see `dms_erp/auth/staff_otp.py`).
Dealer-portal sign-in is separate and unaffected.

## Status: Phase 0 (staff auth) + Phase 2 (product / pricing / dealer catalog) + Phase 3 (warehouse) + Phase 4 (purchase orders / reorder engine) + Phase 5 (inquiries / quotations / orders / picking) + Phase 6 (damage/insurance claims, unloading payment) + Phase 7 (WhatsApp / comms) + Phase 8 (dashboard / analytics)

All eight phases are now implemented: `auth`, `catalog`, `pricing`,
`warehouse`, `purchase`, `sales`, `finance`, `comms`, and a new `dashboard`
module for Phase 8 (like `sales` in Phase 5, Dashboard/Analytics didn't map
onto any module Phase 0 bootstrapped, so it gets its own).

Phase 8 has no doctype at all — it's pure read/aggregation over everything
the other seven phases built. Most of the frontend's own `dashboard.tsx` is
hardcoded demo numbers rather than real KPIs; this phase computes the real
thing everywhere the data now exists to support it (which, after seven
phases, is nearly everywhere), and stubs — clearly — only what would need
an accounts-receivable ledger this app was never scoped to post. See
`dms_erp/dashboard/README.md`.

Phase 7 adds a WhatsApp message log (`dms_erp/comms/`) as the system of
record only — the real WhatsApp Business API send/receive integration is
middleware-side per the BRD, so this phase exposes a webhook contract for
that (not-yet-built) middleware rather than calling WhatsApp itself. See
`dms_erp/comms/README.md`.

Phase 6 adds Insurance Claims and Unloading Charges (`dms_erp/finance/`) as
custom doctypes linked back into Phase 3's Stock Entry/Inward Truck — neither
posts to the General Ledger, since that needs Chart-of-Accounts accounts this
app can't assume exist on the target site. See `dms_erp/finance/README.md`.

Phase 5 adds a `sales` module — not part of the module list Phase 0
bootstrapped, since that plan didn't allocate one for this phase. It supplies
the demand data Phase 4's reorder engine was stubbing (missed demand, pending
inquiries) — a natural follow-up worth wiring in once this settles, though not
done automatically as part of this phase. See `dms_erp/sales/README.md`.

Phase 4 builds Purchase Orders on ERPNext's native `Purchase Order` doctype
and closes the loop Phase 3 deliberately left open: Purchase Receipts posted
by Bay Allocation now link back to the PO line they fulfill (so ERPNext's own
`received_qty` tracks correctly) and prefer the PO's negotiated rate over the
Phase 2 price-proposal stand-in. The reorder-suggestion engine is real for
the signals available today (current stock, safety stock, non-reorderable
status) and honestly stubs the rest (missed demand, pending inquiries, sales
velocity) until Phase 5 supplies that data. See `dms_erp/purchase/README.md`.

Phase 3 builds bays, allocation, inward and transfers entirely on ERPNext's
native stock doctypes (`Warehouse`, `Stock Ledger Entry`/`Bin`, `Purchase
Receipt`, `Stock Entry`, `Batch`) per the architecture decision — there is no
custom stock ledger anywhere in this app. See `dms_erp/warehouse/README.md`
for the mapping.

Phase 2 leans on ERPNext's native doctypes wherever one already exists —
`Item`, `Item Group`, `Item Price`/`Price List`, `Item Alternative` — adding
custom fields/doctypes only where ERPNext genuinely has no equivalent
(discontinuation lifecycle + a few tile-specific attributes on Item; the
Item Price Proposal approval workflow; per-dealer catalog visibility). See
`dms_erp/catalog/README.md` and `dms_erp/pricing/README.md` for the mapping.

## Install

This container doesn't have `bench` installed, so the app was hand-scaffolded
to match what `bench new-app` would produce. To install it for real:

```bash
bench get-app dms_erp /path/to/this/repo   # or a git URL
bench --site <site-name> install-app dms_erp
bench --site <site-name> migrate           # creates doctypes, custom fields, roles, Item Groups, Dealer price list
```

From Phase 2 onward this app requires `erpnext` to already be installed on the
target site (`required_apps` in `hooks.py` now includes it) — catalog/pricing
build directly on ERPNext's native Item/Item Price/Price List doctypes.

Phase 3's warehouse setup (physical warehouses, bay custom fields) needs a
default Company configured on the site — if none exists yet at install/migrate
time it logs a warning and skips warehouse creation rather than failing the
whole migration; re-run `bench --site <site-name> migrate` once a Company
exists.

Loading the Tally-migrated data into a new site (restore, install the app, login keys): see
[`docs/setting-up-tally-data.md`](docs/setting-up-tally-data.md).

## Required site_config.json keys

JWT signing keys are **not** auto-generated — set them explicitly so a fresh
`bench new-site` doesn't silently mint a throwaway secret:

```bash
bench --site <site-name> set-config dms_erp_jwt_keys '{"k1": "<a long random secret>"}' --parse
bench --site <site-name> set-config dms_erp_jwt_active_kid k1
```

Optional (defaults shown):

```json
{
  "dms_erp_access_token_ttl": 2400,
  "dms_erp_refresh_token_ttl_days": 30
}
```

**Key rotation:** add a new kid to `dms_erp_jwt_keys`, point
`dms_erp_jwt_active_kid` at it. Keep the old kid's secret in the map until every
access token signed with it has expired (`dms_erp_access_token_ttl` seconds
after the rotation), then remove it.

Phase 7's webhook endpoints need their own shared secret (a placeholder until
the real WhatsApp middleware integration exists — see `dms_erp/comms/README.md`):

```bash
bench --site <site-name> set-config dms_erp_whatsapp_webhook_secret "<a long random secret>"
```

BRD C.13's dealer-portal OTP is delivered for real over WhatsApp via whats91's
Meta-channel template send (`dms_erp/comms/whats91.py`) — not the placeholder
webhook above, and independent of whether the separate `erpnext_enhancements`
app's own WhatsApp integration is installed on the site. Needs a Meta
Authentication-category template approved beforehand (single `{{1}}` body
variable — the code — with a **Copy Code** button, not One-Tap Autofill):

```bash
bench --site <site-name> set-config dms_erp_whats91_auth_token "<whats91 Meta-channel auth token>"
bench --site <site-name> set-config dms_erp_whats91_otp_template "<approved template name>"
```

Unset (either key), `request_otp` still succeeds and the code is still
recorded, but nothing goes out over WhatsApp — this is logged, not raised, so
a WhatsApp outage or a not-yet-configured site never changes the endpoint's
response shape.

`dms_erp_whats91_auth_token` is also shared by the availability/price
auto-reply's own real send (`comms/api.py`'s `_maybe_auto_reply` ->
`whats91.send_text_message`, a free-form session message, not a template) —
toggle that one specifically, independent of the token, with **WhatsApp
Settings → Send the Availability/Price Auto-Reply on WhatsApp** (on by
default; off falls back to the old log-only behavior). That same page's
**Include a Real Price in the Price Auto-Reply** (off by default) is a
separate, deliberate opt-in: Pacific's other WhatsApp bot (`flow_api.py`)
never shows a price over WhatsApp at all (price depends on order/delivery
details that only exist once a quotation is prepared), and this new LLM
auto-reply follows that same policy by default too — switching it on departs
from that policy for this one path only, using the dealer's own real tiered
rate (`pricing.api.get_price_for_dealer`). The page also shows live status
(which of the keys above are actually configured, and what each WhatsApp
feature is doing right now) — see `dms_erp/comms/README.md`.

A dealer's own "yes"/"proceed"/"haan"/etc. reply to our out-of-stock
"check alternatives" offer is recognized and answered (a real alternative
when one exists, an acknowledgment otherwise) via a second, narrower LLM
call (`intent.classify_affirmation`) — never a fixed word list, since
dealers answer in far more ways than a plain yes/no — but only once a
cheap, deterministic check already confirms the message right before this
one actually was that exact offer. See `dms_erp/comms/README.md` for the
full reasoning.

BRD C.5's route planning (`dms_erp/purchase/routing_client.py`) sequences and
measures a multi-stop pickup run with openrouteservice (free plan, key from
openrouteservice.org, served from `api.heigit.org`):

```bash
bench --site <site-name> set-config dms_erp_openrouteservice_api_key "<openrouteservice key>"
# optional: "driving-hgv" (truck, default) or "driving-car"
bench --site <site-name> set-config dms_erp_openrouteservice_profile "driving-hgv"
```

A site with only `dms_erp_google_maps_api_key` (Google Maps Platform, Routes
API enabled) uses Google instead. When both keys are set, openrouteservice is
used. openrouteservice has no live traffic, so drive times are estimates, and
the warehouse and supplier coordinates are sent to it.

Unlike `send_otp_template`'s silent-degrade pattern above, a missing or
failing routing key is a **hard error** on `route_plan_api.optimize_route`/
`resequence_route_stops` (`routing_client.RouteOptimizationFailed`) rather
than degrading silently — these are synchronous staff actions with no safe
default route to fall back to. The route's fixed start/end point (the
Morbi/Bengaluru warehouse's own GPS pin) is business data, not a credential,
and lives on `DMS Purchase Settings` instead of here.

**e-Way Bill generation is never this app's job.** BRD C.3.3's bill-to/ship-to
validation, interstate detection and drop-ship PO↔Sales Order linking
(`dms_erp/sales/dealer_address_api.py`, `sales/utils.py`, `purchase/po_api.py`) all
exist to get correct, structured, GST-relevant addresses onto the Sales Order and
Invoice — no more. Actually generating, amending or cancelling an e-Way Bill against
the government NIC portal is `india_compliance`'s own already-configured module
(confirmed set up and licensed on the real site), reading those same native
`customer_address`/`shipping_address_name` fields once a Sales Invoice exists.
`dms_erp` makes no GSP/NIC API call anywhere and stores no e-Way Bill number; no new
`site_config.json` key is needed here for it.

## Roles

Four Frappe Roles are created automatically on install/migrate, all with
`desk_access = 0` (staff users never need `/app`):

| Frontend role | Frappe Role         |
|---------------|----------------------|
| sales         | `DMS Sales`      |
| warehouse     | `DMS Warehouse`  |
| purchase      | `DMS Purchase`   |
| management    | `DMS Management` |

`System Manager` is also accepted as a login-time escape hatch for admin
accounts, but every real staff user should be assigned one of the four roles
above.

## API

All endpoints are under `/api/method/dms_erp.auth.api.<method>`. `login` and
`refresh_token` are the only unauthenticated (`allow_guest`) endpoints;
everything else requires `Authorization: Bearer <access_token>`.

| Method | Auth required | Body / params |
|---|---|---|
| `login` | no | `usr`, `pwd`, `device_id`, `device_name?` |
| `refresh_token` | no | `refresh_token` |
| `logout` | no | `refresh_token` |
| `logout_all` | yes | — |
| `me` | yes | — |

`login` and the successful path of `refresh_token` return:

```json
{
  "access_token": "<jwt>",
  "refresh_token": "<opaque>",
  "token_type": "Bearer",
  "expires_in": 2400,
  "user": {
    "name": "jane@pacific.example",
    "email": "jane@pacific.example",
    "full_name": "Jane Doe",
    "roles": ["DMS Warehouse"],
    "app_roles": ["warehouse"],
    "primary_role": "warehouse"
  }
}
```

(`user` is omitted from `refresh_token`'s response — call `me` if the client
needs a fresh profile.)

Example:

```bash
curl -X POST https://<site>/api/method/dms_erp.auth.api.login \
  -H 'Content-Type: application/json' \
  -d '{"usr":"jane@pacific.example","pwd":"...","device_id":"pos-terminal-1","device_name":"Warehouse iPad"}'

curl https://<site>/api/method/dms_erp.auth.api.me \
  -H 'Authorization: Bearer <access_token>'
```

### Refresh token rotation & reuse detection

Every call to `refresh_token` consumes the presented token and issues a new
one. If a refresh token that was already rotated out gets presented again
(replay of a stolen token), the session is revoked immediately rather than
issued new tokens.

## Catalog & pricing API (Phase 2)

All under `/api/method/dms_erp.<module>.<file>.<method>`, all requiring
`Authorization: Bearer <access_token>`. Product-master and pricing writes are
restricted to `DMS Purchase` / `DMS Management` (or `System Manager`);
everyone can read.

| Method | Notes |
|---|---|
| `dms_erp.catalog.api.list_products` | paginated (`limit`/`offset`, `{items, total}`); optional `dealer` param filters to that dealer's catalog (BRD §6.4); optional `search`/`category`/`status`/`supplier` (supplier resolved via Item Price Proposal, not a field on Item itself) |
| `dms_erp.catalog.api.list_all_products_bulk` | every product in one response (same shape as `get_product`), unpaginated; optional `search`/`category`/`status`/`supplier`. What the staff app's shared product store loads from |
| `dms_erp.catalog.api.get_item_prices` | `item`; every selling Price List rate for the item (`[{priceList, rate, currency, uom, validFrom}]`), view-only |
| `dms_erp.catalog.api.get_product` | `item` (Item Code) |
| `dms_erp.catalog.api.list_item_group_names` | every leaf category name, unpaginated |
| `dms_erp.catalog.api.create_item_group` | POST, write-restricted; `name` — a new leaf category |
| `dms_erp.catalog.api.create_product` | write-restricted; also seeds a Pending `Item Price Proposal` |
| `dms_erp.catalog.api.update_product` | write-restricted; `patch` is a partial `Product`-shaped dict |
| `dms_erp.catalog.api.list_item_groups` | paginated; optional `search`; leaf `Item Group` categories only |
| `dms_erp.catalog.dealer_catalog_api.catalog_for` | item codes visible to a dealer; full catalog if unassigned |
| `dms_erp.catalog.dealer_catalog_api.list_catalog_assignments` | `{dealer: [item codes]}` for every dealer that has a Dealer Catalog (`"*"` instead of the list for a dealer holding every item); a dealer not in the map sees the full catalog |
| `dms_erp.catalog.dealer_catalog_api.is_visible` | single dealer+item check |
| `dms_erp.catalog.dealer_catalog_api.set_product_visibility` | write-restricted |
| `dms_erp.catalog.dealer_catalog_api.set_category_visibility` | write-restricted; bulk by Item Group |
| `dms_erp.catalog.dealer_catalog_api.category_coverage` | `{total, visible}` for a dealer + Item Group |
| `dms_erp.notifications_api.list_my_notifications` | the signed-in user's own Notification Log (`{items, unread}`), for the staff app's header bell |
| `dms_erp.notifications_api.mark_notifications_read` | POST; `ids` (omit = all of the user's own); returns `{unread}` |
| `dms_erp.approvals.api.preview_approval` | `name`; before vs after for a still-Pending amend/cancel request, nothing changed (Management only) |
| `dms_erp.sales.dealer_portal_api.my_catalog_export` | the signed-in dealer's own catalogue as printable HTML, never priced (`dealer_catalog_api.dealer_catalog_export` is staff-only) |
| `dms_erp.print_api.render_quotation_html` / `render_sales_order_html` / `render_purchase_order_html` (also inquiry, delivery note, sales invoice, purchase receipt, pickup run, route plan) | `quotation` / `order` / `purchase_order` (+ optional `print_format`); the saved document rendered with the doctype's default Print Format from ERP Desk (Frappe Standard if none is set), so editing a format in Desk changes the staff app's printout (staff roles) |
| `dms_erp.reports.sales_reports.open_inquiries_report` / `advance_payment_pending_report` | optional `dealer` |
| `dms_erp.reports.warehouse_reports.batch_wise_stock_report` | optional `category`, `search` |
| `dms_erp.pricing.api.list_price_records` / `get_price_record` | landing cost + suggested price computed on the fly, never stored; `list_price_records` is paginated (`limit`/`offset`, `{items, total}`) |
| `dms_erp.pricing.api.save_cost_inputs` | write-restricted; creates the proposal if the item has none yet |
| `dms_erp.pricing.api.approve_price` | write-restricted; publishes to the native `Item Price` on the chosen `price_list` (Standard Dealer / Dealer / Master Dealer, default Dealer) and appends an audit-trail row recording the list; `approved_by` is always the authenticated caller, never client-supplied |
| `series_prices.preview_series_prices` / `save_series_prices` / `apply_series_prices` | Purchase or Management; set a series' three rates and apply them to chosen items after a preview |

Product responses match the frontend's `Product` shape (camelCase) field-for-field,
with `stockQty`/`bay`/`lastSoldDays` stubbed (`0`/`"—"`/`0`) pending Phase 3/5.
`dealerPrice` is `null` until a proposal is approved — the item-master form no
longer sets a price directly, unlike the current frontend mock (see
`dms_erp/catalog/README.md` for why).

## Warehouse API (Phase 3)

All under `/api/method/dms_erp.warehouse.<file>.<method>`, all requiring
`Authorization: Bearer <access_token>`. Bay/allocation/transfer writes are
restricted to `DMS Warehouse` / `DMS Management` (or `System
Manager`); inward-truck writes also allow `DMS Purchase`. Everyone can
read.

| Method | Notes |
|---|---|
| `bay_api.list_warehouse_groups` | the physical warehouses `create_bay`'s `parent_warehouse` needs — its `id` is the ERPNext-autonamed raw name, not the clean display name; optional `search`, no pagination |
| `bay_api.create_warehouse_group` | write-restricted; adds another physical warehouse — the seeded two aren't a hard limit |
| `bay_api.list_bays` / `get_bay_detail` | includes live occupancy (`occupiedBoxes`/`occupancyPct`/`freeBoxes`); `list_bays` is paginated (`limit`/`offset`, `{items, total}`) with optional `search`/`bay_type`/`status`/`parent_warehouse` |
| `bay_api.create_bay` / `create_bay_grid` / `update_bay` / `delete_bay` | write-restricted; a bay is created with seven required size fields (length/width/height mm, slot gap mm, back/front margin boxes, top clearance mm) and its `dimensions` label and approximate `capacityBoxes` are computed from them, never typed; delete relies on ERPNext's own refusal to delete a Warehouse with stock |
| `bay_api.list_bay_size_options` | the dropdown values for those seven fields: every value already saved on a bay plus starting defaults |
| `stock_api.list_stock` | optional `bay`/`item` filters; live aggregate over Stock Ledger Entry, not a stored table |
| `stock_api.suggest_bays` | category/free-capacity scoring, ported from the frontend's `suggestBays` |
| `stock_api.validate_allocation` | error/warning issues for a proposed bay+qty+category, ported from `validateAllocation` |
| `inward_api.list_trucks` / `get_truck` / `add_truck` / `advance_truck` | truck gate queue; write-restricted; `list_trucks` is paginated (`limit`/`offset`, `{items, total}`) |
| `allocation_api.list_allocations` / `get_allocation` | paginated (`limit`/`offset`, `{items, total}`); optional `inward_truck`/`status`/`item` filters |
| `allocation_api.create_allocation` | write-restricted; one slip for one supplier, any number of items (`items`); posts and submits a native Purchase Receipt — the actual stock-effecting event; optional `weight_per_box_kg` (saved on the batch), `supplier_invoice_no` / `supplier_invoice_date` (on the receipt) |
| `allocation_api.suggest_batch_weight` | `item`, optional `exclude_batch`; the last received batch's weight per box plus the item's standard weight (BRD C.6.1 pre-fill) |
| `allocation_api.mark_allocation_printed` / `confirm_putaway` | write-restricted; `confirm_putaway` does not move stock again |
| `allocation_api.resolve_scan` | read-only; same `PI-BAY|`/`PI-ITEM|` code format as the frontend, plus bare-code lookup |
| `transfer_api.list_transfers` / `transfer_stock` | native Stock Entry (Material Transfer); write-restricted; `list_transfers` is paginated (`limit`/`offset`, `{items, total}`) |

## Purchase API (Phase 4)

All under `/api/method/dms_erp.purchase.<file>.<method>`, all requiring
`Authorization: Bearer <access_token>`. Purchase Order writes are restricted
to `DMS Purchase` / `DMS Management` (or `System Manager`); everyone
can read.

| Method | Notes |
|---|---|
| `po_api.list_purchase_orders` / `get_purchase_order` | native Purchase Order (draft, submitted or cancelled, in `state`); `list_purchase_orders` is paginated (`limit`/`offset`, `{items, total}`) and takes `status` (Draft / Submitted / Cancelled) |
| `po_api.create_purchase_order` | write-restricted; `lines` for several items (or `item`/`ordered_qty` for one); submits unless `submit` is false |
| `po_api.update_draft_purchase_order` / `submit_draft_purchase_order` / `delete_draft_purchase_order` | write-restricted; plain drafts only. Amendment drafts are refused, so their approval can't be skipped |
| `po_api.set_line_ready` | write-restricted; clamps to `[0, orderedQty]` |
| `rates.get_purchase_rates` | Purchase, Management, Finance; suggested rate and its source per item (`items`, optional `supplier`). Order lines take an optional `rate`, and carry `rate` / `amount` back for those roles |
| `rates.unpriced_inward_items` | warehouse roles; which of `items` a put-away would receive at zero (`inward_truck`, `supplier` optional) |
| `po_api.line_progress` | `plannedQty` from linked Inward Trucks, `receivedQty` from ERPNext's native `received_qty` |
| `reorder_drafts.open_reorder_draft` | write-restricted; the draft PO to review for a Critical / High item (`item`), made if missing; `po` null when no supplier is known. A job every 5 minutes drafts items as they turn urgent, once per shortage |
| `reorder_api.reorder_suggestions` | read-only; real stock/safety-stock signal today, zeroed demand signals pending Phase 5 |
| `pickup_run_api.list_vehicle_types` / `create_vehicle_type` | paginated (`limit`/`offset`, `{items, total}`); write-restricted |
| `pickup_planner_api.list_pickups` | Pickup Runs and Route Plans as one list for the Pickup Planner, newest first; paginated, optional `status`/`search`/`from_date`/`to_date`. Items are `{kind: "run", run}` or `{kind: "route", plan}` |
| `pickup_run_api.list_pickup_runs` / `create_pickup_run` / `add_pickup_run_line` / `advance_pickup_run_status` | `list_pickup_runs` paginated (`limit`/`offset`, `{items, total}`), optional `supplier`/`status` filters; writes restricted |

## Sales API (Phase 5)

All under `/api/method/dms_erp.sales.<file>.<method>`, all requiring
`Authorization: Bearer <access_token>`. Inquiry/Quotation/Order writes are
restricted to `DMS Sales` / `DMS Management` (or `System Manager`);
Pick Task writes to `DMS Warehouse` / `DMS Management` (or `System
Manager`). Everyone reads.

| Method | Notes |
|---|---|
| `inquiry_api.list_inquiries` / `get_inquiry` | paginated (`limit`/`offset`, `{items, total}`); optional `dealer`/`status`/`search` filters |
| `inquiry_api.create_inquiry` | write-restricted; always starts `Open` |
| `inquiry_api.update_inquiry` | write-restricted; `patch` is a partial `Inquiry`-shaped dict |
| `customer_po.list_dealer_pos` / `get_dealer_po` | read; every Dealer Purchase Order (`search` matches dealer, PO number, file, inquiry/quotation/order ids; `status`; paged) / one in full (links, status, flags, what the check read) |
| `customer_po.get_dealer_po_for` | read; the PO of an Inquiry, Quotation or Sales Order (`doctype`, `name`) -- an empty box when there is none, so the panel can offer to attach one |
| `customer_po.create_dealer_po` / `replace_dealer_po_file` | write-restricted; multipart (`file` = JPG/PNG/PDF up to 10 MB). Create takes the links it is for (the dealer defaults to theirs); replace is refused once an order exists |
| `customer_po.update_dealer_po` / `recheck_dealer_po` / `review_dealer_po` | write-restricted; correct the number/links (each link must be the PO's own dealer's) / run the check again / stamp who reviewed it |
| `customer_po.get_dealer_po_file` | read; the file's bytes as base64 (private files can't be opened with the JWT directly) |
| `dealer_portal_api.attach_po` / `get_my_po` | a dealer's own enquiry only; multipart upload (creates or replaces that enquiry's Dealer Purchase Order) / `{required, attached, fileName}` -- never any check result |
| `dealer_portal_api.attach_quotation_po` / `get_my_quotation_po` | the same for the dealer's own quotation while it can be accepted; a PO already sent with its enquiry counts. `accept_quotation` needs a file too when `require_po_attachment` is on |
| `quotation_api.list_quotations` / `get_quotation` | native Quotation; paginated, optional `dealer`/`search` filters |
| `quotation_api.create_quotation` | write-restricted; rejects items outside the dealer's catalog or with no approved price; rate = approved dealer price × (1 + markup%) |
| `quotation_api.convert_to_order` | write-restricted; wraps ERPNext's native Quotation→Sales Order mapper |
| `order_api.list_orders` / `get_order` | native Sales Order; paginated, optional `dealer`/`stage`/`search` filters |
| `order_api.create_order` | write-restricted; direct Inquiry→Order (no markup) — the only other path is `convert_to_order` |
| `order_api.advance_order_stage` | write-restricted; only the next forward stage or `Cancelled` (not after `Delivered`); entering `Picking` auto-creates Pick Tasks; entering `Dispatched` requires every line Picked and posts a real Delivery Note (stock decrement) |
| `order_api.create_sales_invoice` | write-restricted; one per order, gated to Dispatched/Delivered; wraps ERPNext's native Sales Order→Sales Invoice mapper; carries the order's retail/bulk channel onto the invoice |
| `drop_ship.get_drop_ship_options` / `create_drop_ship_orders` / `mark_delivered_to_dealer` | Purchase or Management; supplier delivers a whole order or some lines straight to the dealer (draft PO per supplier, then mark delivered) |
| `picking_api.list_pick_tasks` | paginated (`limit`/`offset`, `{items, total}`); optional `order` filter |
| `picking_api.auto_allocate` | write-restricted; allocates `min(qty, available)` from live stock across non-blocked bays |
| `picking_api.patch_task` | write-restricted; assign picker / adjust status / batch / bay |

## Draft invoices & payment terms API

`order_api.create_sales_invoice` saves a draft. `invoice_api.submit_sales_invoice`,
`update_draft_sales_invoice` and `delete_draft_sales_invoice` act on it;
`list_sales_invoices(drafts=1)` lists drafts. `payment_terms` is accepted by the quotation,
order and quotation-conversion endpoints. See `dms_erp/sales/README.md`.

## Receipts, purchase invoices & payments API

Each is saved as a draft and then submitted.

| Endpoint | Who |
|---|---|
| `purchase.receipt_api`: `get_receipt_options`, `create_` / `update_draft_` / `submit_` / `delete_draft_purchase_receipt`, `list_` / `get_purchase_receipt` | Warehouse, Purchase, Management (Finance reads) |
| `purchase.purchase_invoice_api`: `get_purchase_invoice_options`, `create_` / `update_draft_` / `submit_` / `delete_draft_purchase_invoice` | Purchase, Finance, Management |
| `finance.payment_entry_api`: `get_payment_options`, `create_payment`, `update_draft_payment`, `submit_payment`, `delete_draft_payment`, `list_draft_payments` | Finance, Management |

## Purchase requirements & document connections API

A purchase requirement is ERPNext's Material Request of type Purchase.

| Method | Notes |
|---|---|
| `purchase.requirement_api.list_requirements` / `get_requirement` | paginated; `search` (number, inquiry, item), `status`, `from_date`, `to_date`. Each line carries `orderedQty`, `draftOrderQty`, `pendingQty` |
| `purchase.requirement_api.create_requirement` | Sales, Purchase or Management; `lines: [{item, qty}]`, `required_by`, `inquiry?`, `submit` |
| `purchase.requirement_api.update_draft_requirement` / `submit_draft_requirement` / `delete_draft_requirement` | Purchase or Management; plain drafts only |
| `purchase.requirement_api.order_requirement` | Purchase or Management; a Purchase Order for `lines: [{id, qty}]` (default: all that is pending) |
| `document_chain.get_document_chain` | any staff; `doctype`, `name` → every document before and after it, with `relation`, `stage`, `side`; values only for roles that deal with that side |

`po_api.create_purchase_order` takes `raise_requirement`; it is implied by `source_inquiry`,
`reorder_plan` or `vendor_enquiry`. Such an order records a requirement when it is submitted.

## Cancel & amend API

All under `/api/method/dms_erp.document_api.<method>`, for `Quotation`, `Sales Order`, `Delivery Note`,
`Sales Invoice`, `Purchase Order`, `Purchase Receipt`, `Purchase Invoice` and `Payment Entry` (`doctype`, `name`). The module's own staff role
or Management may ask; anyone but Management gets `{approvalRequired, approval}` from the two gated calls.

| Method | Notes |
|---|---|
| `get_document_actions` | what is on offer: `state`, `allowed`, `blockers`, `pending`, `amendment`, `amendedFrom`, `tallyNote` |
| `cancel_document` | gated; `reason` required; refused while submitted documents are linked. Never changes Tally |
| `amend_document` | draft copy of a cancelled document (`amended_from`); returns the existing draft if there is one |
| `get_amendment` / `save_amendment` | read / replace the draft's lines (`rowId` keeps an existing line) and header date |
| `discard_amendment` | delete the draft |
| `submit_amendment` | gated; submits the draft |

`sales.invoice_api.list_sales_invoices` takes `cancelled=1` to list cancelled invoices.

## Finance API (Phase 6)

All under `/api/method/dms_erp.finance.<file>.<method>`, all requiring
`Authorization: Bearer <access_token>`. Writes restricted to `Pacific
Warehouse` / `DMS Management` (or `System Manager`); everyone reads.

| Method | Notes |
|---|---|
| `claims_api.list_claims` / `get_claim` | paginated (`limit`/`offset`, `{items, total}`); optional `status` filter |
| `claims_api.file_claim` | write-restricted; `stock_entry` must be a Damage→Insurance Claim transfer, one claim per transfer; writes back to that Stock Entry's `custom_claim_ref` |
| `claims_api.update_claim_status` | write-restricted; `Settled` stamps `settledAmount`/`settledAt` |
| `claims_api.claim_summary` | receivable (Filed+Approved) / settled / rejected-count totals |
| `unloading_api.list_charges` | paginated (`limit`/`offset`, `{items, total}`); optional `status` filter |
| `unloading_api.get_charge_for_truck` | `null` if none recorded yet |
| `unloading_api.record_charge` | write-restricted; one per Inward Truck; `boxes` read from the truck, `chargeAmount` computed on read |
| `unloading_api.mark_paid` | write-restricted; stamps `paidBy`/`paidAt` from the authenticated caller |

## Comms API (Phase 7)

All under `/api/method/dms_erp.comms.api.<method>`. Most require
`Authorization: Bearer <access_token>` (writes restricted to `DMS Sales` /
`DMS Management` / `System Manager`, reads open to everyone); the two
`webhook_*` methods are `allow_guest` instead, gated by
`dms_erp_whatsapp_webhook_secret`.

| Method | Auth | Notes |
|---|---|---|
| `list_messages` | staff | paginated (`limit`/`offset`, `{items, total}`); ascending by `sentAt` |
| `last_message` | staff | most recent message, or `null` |
| `unreplied_inbound_count` | staff | `0` or `1` — has staff replied since the dealer's last inbound message |
| `list_templates` | staff | static canned quick-replies with `{placeholder}` slots |
| `send_message` | staff, write-restricted | creates an Outbound message, status `Sent` |
| `mark_read` | staff, write-restricted | Inbound message → `Read` |
| `webhook_inbound_message` | shared secret | middleware calls this when a dealer sends a message; creates Inbound, status `Delivered`. A phone that doesn't resolve to a known dealer is silently ignored (no record, no error) — the webhook isn't exclusive to dms_erp |
| `webhook_status_update` | shared secret | middleware calls this with a real delivery receipt for an Outbound message |

## Master data sheets, MSME, pickup suggestions and quote requests

| Endpoint | Notes |
|---|---|
| `dms_erp.sales.discounts.list_discount_presets` | One-click discount percentages (`DMS Sales Settings.discount_presets`, default `2, 3, 5`) |
| `dms_erp.bulk_sheet_api.download_sheet(kind, missing_only)` | `kind`: `series`, `items`, `bays`; returns the .xlsx as base64 |
| `dms_erp.bulk_sheet_api.upload_sheet(kind, check_only)` | Multipart `file`. Checks only unless `check_only` is false; all rows or none |
| `dms_erp.purchase.pickup_run_api.suggest_pickups` | Ready material by supplier, truck or container (`DMS Purchase Settings.urgent_transport_days`, default 12), shared trips, and orders that fill a transporter's vehicle (`full_load_min_fill_pct`, default 70) |
| `dms_erp.purchase.route_plan_api.preview_route` | Road route and distances for a set of suppliers, without saving a plan |
| `dms_erp.sales.customer_po.set_po_follow_up(name, status, note)` | Follow-up of what a dealer PO left out |

- A daily job (`dms_erp.purchase.msme.send_msme_payment_reminders`) notifies Accounts and
  Management of unpaid bills from MSME suppliers (`msme_reminder_days`, default 30). It reads the
  ERP's outstanding amount: a payment entered only in Tally is not seen.
- A dealer's quote request creates a draft quotation and notifies Accounts.
- ERPNext's `Accounts User` / `Accounts Manager` can sign in to the staff app (as finance) and edit
  and submit quotations.
- Deploying needs `bench --site <site> migrate` (new fields and permissions).

## Dashboard API (Phase 8)

All under `/api/method/dms_erp.dashboard.api.<method>`, requiring
`Authorization: Bearer <access_token>`. Each is gated to its own role (or
Management, who can see all four) — there is no write access, this module
only reads.

| Method | Role | Notes |
|---|---|---|
| `get_dashboard` | any of the four DMS roles, or System Manager | role-agnostic entry point — resolves every DMS role the caller holds (same list/order as `auth.api.login`'s `user.app_roles`) and returns `{"dashboards": [{"role", "widgets"}, ...]}`, one entry per role (a single-role user still gets a one-entry array): the Number Card/Dashboard Chart widgets on that role's ERPNext-native `Dashboard` doc (`DMS Sales`/`DMS Purchase`/`DMS Warehouse`/`DMS Management` — same name as the DMS Role doc itself; built by a System Manager in the desk UI, no code change needed to add/remove a widget). An entry's `widgets` is `[]`, not an error, until that role's Dashboard doc is configured. Does **not** call the four functions below. |
| `sales_dashboard` | Sales, Management | today's inquiries, pending quotations, orders this month, missed-demand value, 30-day inquiry trend, actionable inquiries |
| `warehouse_dashboard` | Warehouse, Management | ported `warehouseKpis`/`warehouseAlerts` from the frontend, now over live data, plus today's incoming trucks |
| `purchase_dashboard` | Purchase, Management | pending/delayed POs, this week's pickups, reorder-suggestion count, monthly purchase trend, materials ready for pickup |
| `management_dashboard` | Management only | sales MTD, claimable insurance value, top moving item, sales by dealer, credit-exposure alerts |

## Assumptions made (please confirm/correct)

Since this repo started blank with no bench/mariadb/frappe available in this
container, the following were assumed and are worth confirming:

- **Frappe/ERPNext version**: targeting a recent v15-line site (uses
  `pyproject.toml`-style app layout, not the older `setup.py` one). If you're
  on v13/v14, the app still works but you may want a `setup.py` alongside.
- **Environment**: plain `bench` (local or Docker-based `frappe_docker`), not
  Frappe Cloud — nothing here is Frappe-Cloud-specific either way.
- **Target site name**: not pinned down anywhere in the app; you supply it at
  `bench --site <site> install-app` time.
- **App name**: `dms_erp` (derived from the repo name `DmsErpService`), title
  "DMS" — deliberately generic (not tied to any one distributor's name) so the
  app stays white-labelable; renamed from the original client-specific
  "Pacific DMS" title and "Pacific"-prefixed field labels/doctype/roles.
- **License**: `hooks.py` sets `Proprietary`; change if you want something
  else on record.
- **Login is restricted** to users holding one of the four DMS roles (or
  System Manager) — an ERPNext accounting/sales user with no DMS role
  cannot log into the staff app even with valid Frappe credentials. Flag if
  you wanted this open to any enabled User instead.

**Phase 2 additions:**

- **Stock UOM**: new items default to `Box` as `stock_uom` (matches how the
  warehouse module already talks about stock in boxes). `piecesPerBox` /
  `sqftPerBox` / `weightPerBoxKg` are plain custom fields, not modeled as
  ERPNext UOM conversions yet — revisit if Phase 3 needs real UOM math (e.g.
  transacting in sqft) rather than just displaying these numbers.
- **Dealer = Customer**: dealer-catalog visibility links to ERPNext's native
  `Customer` doctype by name. Pacific-specific dealer attributes from the
  frontend's `Dealer` type (GST, credit limit, salesperson, Retail/Project/
  Sub-dealer type) mostly have native ERPNext equivalents already (tax ID,
  credit limit, Sales Team) or weren't needed for this phase — full dealer
  master fields weren't built now since nothing in Phase 2 reads them; flag
  if you want that pulled forward instead of left for Phase 5.
- **Pricing approval is gated** to Purchase/Management — the item-master
  create/update endpoints and dealer-catalog writes are gated the same way,
  per the BRD's actor assignments in `pacific-tileflow/docs/business-flow.md`.
  Sales/Warehouse get read-only access to all of it.
- **`dealerPrice` is `null` until approved** — a deliberate difference from
  the current frontend mock, which sets a price immediately on item creation.
  A real approval gate means "priced but not yet approved" has to be a
  representable state; the frontend will need a small update once wired to
  this API to render that (e.g. "Pending price" instead of a number).

**Phase 3 additions:**

- **Items are now batch-tracked** (`has_batch_no=1`) — a correction to Phase
  2's `create_product`, discovered once it was clear every BayLot carries a
  batch number. `warehouse/setup.py` also flips this on for any pre-existing
  Pacific items that predate this change.
- **Purchase Receipt rate** on allocation-confirm comes from the item's
  `Item Price Proposal.purchaseCost` (Phase 2), defaulting to 0 with no hard
  failure if none exists yet. Phase 4's real PO will have its own negotiated
  rate per line — this is a reasonable stand-in until then, not the final
  source of truth.
- **PR-to-PO linking deferred to Phase 4** — `create_allocation` posts a
  standalone Purchase Receipt (supplier + items only); it does not yet set
  `purchase_order`/`purchase_order_item` on the PR items, so PO received-qty
  won't track automatically yet even though `Inward Truck` already carries
  those links informationally.
- **Bay codes vs. Warehouse doc names**: ERPNext auto-suffixes Warehouse's
  `name` with the company abbreviation (e.g. "Main Bay A-01 - PTC"). Every
  API in this module takes/returns the clean human `code` (`custom_bay_code`,
  e.g. "A-01") and resolves internally — never assume `Bay.id` looks like the
  code.
- **Transfer/receipt reference numbers** are ERPNext's own native IDs (e.g.
  "MAT-STE-2026-00001", "MAT-PRE-2026-00001"), not the frontend mock's
  cosmetic "BTR-2408-001" format — Stock Entry/Purchase Receipt naming isn't
  something this app overrides.

**Phase 4 additions:**

- **POs submit immediately** on creation — there's no draft/approval step,
  matching the frontend's one-action "Raise PO". If a real approval workflow
  is wanted later, that's a bigger change (Frappe's Workflow doctype, or a
  held-as-draft PO with a separate submit endpoint).
- **Reorder suggestions include every Item**, not just Pacific's four seeded
  categories — reasonable today since this is the only Item Master phase has
  built, but worth revisiting if the target site has non-Pacific items too.
- **`missedDemandQty`/`pendingInquiryQty`/`recentRetailSalesQty` are `0`**
  until Phase 5 exists — real zeros in the sense of "not computed", not a
  claim that retail demand is actually zero. `reorder_api.py`'s docstring
  spells out exactly what to wire up once Inquiry/Order doctypes land.

**Phase 5 additions:**

- **A new `sales` module** was added, not part of Phase 0's original module
  list — that plan didn't allocate one for Inquiries/Quotations/Orders/
  Picking. `dms_erp/modules.txt` now includes `Sales`.
- **The frontend's Inquiry data is currently read-only** (no create/update
  wired up in `pacific-tileflow` yet, unlike every other domain this app has
  backed so far) — this phase still builds the real, mutable backend the BRD
  describes, matching how Phase 0 built real auth against a frontend that
  only had a trivial mock sign-in. The frontend needs its own follow-up work
  to actually call `inquiry_api`.
- **`create_order` requires an Inquiry** — there is no third, source-less way
  to create an Order; the only two paths are direct Inquiry→Order (no markup,
  this endpoint) and Quotation→Order (`quotation_api.convert_to_order`),
  matching the frontend's `sourceType: "Inquiry" | "Quotation"` exactly.
- **Reorder engine not yet wired to real Inquiry/Order data** — Phase 4's
  `reorder_api.py` still returns `0` for `missedDemandQty`/`pendingInquiryQty`/
  `recentRetailSalesQty` even though Phase 5 now has that data available.
  Wiring it up is a natural next step but wasn't done as a side effect of
  this phase — flag if you'd like that pulled in now instead of later.
- **Picking does not move stock** — `auto_allocate`/`patch_task` are
  reservation bookkeeping only; no Delivery Note is created and Bin/Stock
  Ledger Entry are untouched. Matches the frontend, which shows no evidence
  of a real dispatch/stock-out step either.
- **Quotation freight is a plain field**, not wired into ERPNext's native
  Sales Taxes and Charges — that needs a GL account this app can't assume
  exists on every site's chart of accounts.

**Phase 6 additions:**

- **No General Ledger postings** — Insurance Claim and Unloading Charge track
  receivable/settled/paid amounts as their own fields, not via Journal Entry
  or Payment Entry, since both need Chart-of-Accounts accounts this app can't
  assume exist on the target site (same reasoning as Quotation freight
  above). Flag if you'd rather this app assume/create specific GL accounts
  so real postings can happen instead.
- **Insurance claim write access is Warehouse/Management**, not Purchase —
  a judgment call, since the BRD doesn't explicitly assign an actor for
  filing/settling claims the way it does for pricing approval or catalog
  assignment. Warehouse identifies the damage and escalates it physically
  (Phase 3's transfer), so gating the financial follow-up the same way
  seemed the more consistent default. Flag if this should sit with Purchase
  or a future Finance role instead.
- **`insurer` is a plain text field**, not a link to any ERPNext party
  doctype — Supplier/Customer don't fit "insurance company" without misusing
  those entities for something they don't mean.

**Phase 7 additions:**

- **No real WhatsApp Business API integration** — sending/receiving actual
  WhatsApp messages is explicitly middleware-side per the BRD, and that
  middleware doesn't exist yet. This phase is the system of record and a
  webhook contract for it, not a Meta/Twilio integration. Flag if you'd
  rather this app called a WhatsApp provider directly instead of waiting on
  external middleware.
- **Webhook auth is a placeholder shared secret**, not a real verification
  scheme — there's no spec yet for what the actual middleware will use
  (Meta's verify-token handshake, HMAC signatures, an IP allowlist). Treat
  `dms_erp_whatsapp_webhook_secret` as something to replace, not the final
  design.
- **Message templates are static**, matching the frontend — not a doctype,
  since nothing here needs them editable without a deploy yet. Flag if
  Sales should be able to edit them without engineering involvement.
- **Considered and rejected**: extending Frappe's native `Communication`
  doctype instead of a new one. Its `status` field means something different
  (thread-handling state, not delivery receipt) and "WhatsApp" isn't a stock
  `communication_medium` — reusing it would mean customizing a doctype other
  unrelated core features also share. See `dms_erp/comms/README.md`.

**Phase 8 additions:**

- **`outstandingReceivables` is a hard `0`**, and the management dashboard's
  credit alert compares order value (not true receivables) against
  `Customer.credit_limit` — this app has never posted a Sales Invoice, so
  real AR-aging data doesn't exist. Flag if that should become its own
  phase rather than staying stubbed.
- **"Pending Quotations" uses Quotation's native `status = "Open"`** as the
  closest proxy for "awaiting dealer reply" — ERPNext's own Quotation status
  vocabulary doesn't have a single field that means exactly that.
- **"Top Moving Item"** is a genuine judgment call: the frontend hardcodes
  `"PVT-6060"` with no algorithm behind it. This app ranks by total qty sold
  across submitted Sales Orders (all-time) and reports current stock
  alongside it — a reasonable, real interpretation of "moving," but not
  something the frontend specified.
- **Trend windows differ slightly from the frontend's mock arrays**: the
  inquiry trend is a real 30-day daily count, the purchase trend a real
  6-month-by-calendar-month sum — chosen to be genuinely useful now that
  they're real queries, not because the frontend's mock windows meant
  anything precise (they were fixed-length arrays of made-up numbers).

## Dealer systems: API key + secret

A dealer company's own software can use an ERPNext API key instead of a login token, for items and enquiries only
(`dms_erp.sales.dealer_portal_api.` get_catalog, get_item, check_availability, raise_inquiry, raise_inquiries,
list_my_enquiries, get_my_enquiry), and only for items switched on in that dealer's catalogue:
`Authorization: token <api_key>:<api_secret>`. Make a User for the dealer in Desk (role DMS Dealer, "Dealer" = the Customer), then User > API Access > Generate Keys.
The role is required: without it the dealer endpoints refuse the key. Give the User no staff role.
The key's replies carry no price, no stock count (only `inStock` and what is arriving) and no internal field.
Everything else is refused for the key (`auth.middleware.DEALER_API_KEY_METHODS`); the dealer app's login is unchanged.
**Giving the dealer an alias instead of the real key and secret.** In ERP Desk add a Dealer API Alias for that User (keys must already be generated; the User must be dealer-only). Saving it shows an alias key and alias secret once (the secret is kept only as a hash). The dealer sends them exactly where the real pair goes, `Authorization: token <alias key>:<alias secret>`, so no request changes. `auth.middleware.resolve_dealer_alias` swaps in the User's real pair before Frappe checks the key; a real pair, a wrong secret or a disabled alias is left as it came and refused as before. The alias follows the User's current keys, so regenerating them does not break it; to stop an alias, tick Disabled. Needs `bench migrate` (new doctype). The same can be done from a script with `dms_erp.auth.doctype.dealer_api_alias.dealer_api_alias.create_dealer_api_alias` (System Manager). A key cannot be revoked like a login token: generate new keys, or disable the user. There is no call-rate limit yet. Request and response of each API: `docs/dealer-api.md`.
