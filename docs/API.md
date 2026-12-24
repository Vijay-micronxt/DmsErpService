# DMS — API Reference

Generated from the whitelisted methods across `dms_erp`'s modules, on `main` (PRs #1–#25 merged, through Phase 20 — the full 20-report BRD "Reports and Dashboards" set). Every response shape is read directly from each module's own `_serialize`/return value.

This file is the source-of-truth companion to the interactive API Reference artifact shared with the frontend team — the endpoints, params, and shapes below should always match. If they diverge, this file (committed alongside the code that defines the endpoints) is the one to trust.

## Calling convention

- **Base URL**: `https://<site>/api/method/<dotted.path>`
- **GET requests**: params as querystring — `?dealer=CUST-0004&status=Open`
- **POST / PUT requests**: params as JSON body
- **Auth header**: `Authorization: Bearer <access_token>` on every call except the endpoints marked `guest`
- **No cookies**: the backend never reads a Desk session (`sid`) cookie — Bearer is the only credential, so there's nothing CSRF-related to send either

```
POST /api/method/dms_erp.auth.api.login
{ "usr": "priya@pacific.example", "pwd": "********", "device_id": "web-chrome-8f2c" }
→ { "access_token": "eyJ...", "refresh_token": "8Kx...", "expires_in": 3600, "user": {...} }

// every request:
GET /api/method/dms_erp.sales.dealer_api.list_dealers
Authorization: Bearer eyJ...

// access token expired (401) → refresh, then retry the original call:
POST /api/method/dms_erp.auth.api.refresh_token
{ "refresh_token": "8Kx..." }
→ { "access_token": "eyJ...(new)", "refresh_token": "9Lz...(rotated, discard the old one)", "expires_in": 3600 }
```

**Status legend**: `GET` read · `POST` create/action · `PUT` update (accepted alongside POST) · `DELETE` remove · **PARTIAL** exists, shape/behavior differs from what the frontend expects · **NOT BUILT** no endpoint yet.

## Cross-cutting flags

1. **Inquiry + Quotation persistence** — the backend leads on both. `Inquiry` is a real custom doctype with full CRUD; `Quotation` is native ERPNext with create, line-edit, and status control.
2. **No GL account is ever hardcoded or guessed.** Claim settlement and unloading payment both route through **DMS Accounting Settings** — a single on/off flag plus five nullable Account links. While it's off (the default), both actions are pure status/amount updates with zero accounting side effect.
3. **`weightPerBoxKg`/`totalWeightKg` (BRD C.1.3, per-line where a document has lines)** appear on every transaction-document endpoint this app builds: Inquiries, Quotations, Orders, Purchase Orders, Pickup Run, Inward, Bay Allocation, and Stock/Lots. Before a Bay Allocation exists (Inquiry/Quotation/Order/PO/Pickup Run/an un-allocated Inward Truck), the value is the Item's own standard weight (`custom_weight_per_box_kg`). From Bay Allocation onward, it's the confirmed Batch's own weight (`custom_batch_weight_kg`, can differ from the Item's standard weight when the manufacturer's material changed batch to batch) — Inward/Stock-Lots prefer the Batch weight once one is linked, falling back to the Item's own weight before that. Both fields are `null` when the Item has no standard weight set at all. Delivery Note and Sales Invoice have no dms_erp-specific endpoint at all (pure native ERPNext), so weight isn't surfaced there.

## Modules

- [Auth](#auth)
- [Dealers](#dealers)
- [Products / Item Master](#products-item-master)
- [Series Master](#series-master)
- [Pricing](#pricing)
- [Dealer Catalog Visibility](#dealer-catalog-visibility)
- [Sample & Display Management](#sample-display-management)
- [Inquiries](#inquiries)
- [Quotations](#quotations)
- [Orders](#orders)
- [Dealer Portal](#dealer-portal)
- [WhatsApp / Communications](#whatsapp-communications)
- [Warehouse — Bay Master](#warehouse-bay-master)
- [Warehouse — Stock / Lots](#warehouse-stock-lots)
- [Warehouse — Transfers](#warehouse-transfers)
- [Warehouse — Scan](#warehouse-scan)
- [Warehouse — Unallocated Stock](#warehouse-unallocated-stock)
- [Inward](#inward)
- [Picking](#picking)
- [Purchase Orders](#purchase-orders)
- [Pickup Run](#pickup-run)
- [Route Plan](#route-plan)
- [Purchase Requirements / Reorder Planning](#purchase-requirements-reorder-planning)
- [Damage & Insurance Claims](#damage-insurance-claims)
- [Unloading Payment](#unloading-payment)
- [Labour Attendance & Payment](#labour-attendance-payment)
- [Dashboard](#dashboard)
- [Reports — Sales](#reports-sales)
- [Reports — Warehouse](#reports-warehouse)
- [Reports — Purchase](#reports-purchase)
- [Reports — Finance](#reports-finance)
- [Reports — Catalog](#reports-catalog)
- [Reports — Forecasting](#reports-forecasting)
- [Reports — Delivery Risk](#reports-delivery-risk)

---

## Auth

Foundation — must work before anything else does. Staff username+password; dealer-portal login is phone + OTP (BRD C.13), a completely separate path — see below.

#### POST `dms_erp.auth.api.login` · `guest` (no Bearer token required)

**Staff login** — Username+password → JWT access/refresh pair. Requires one of the four DMS roles (System Manager also allowed as an admin escape hatch).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `usr` | string | required | Frappe user id / email |
| `pwd` | string | required |  |
| `device_id` | string | required | stable per-install id, used to key the Auth Session |
| `device_name` | string | optional | e.g. "iPhone 14 — Priya" |

**Response**

```json
{
  "access_token": "eyJhbGciOi...",
  "refresh_token": "8Kx2m9Qh...",
  "token_type": "Bearer",
  "expires_in": 3600,
  "user": {
    "name": "priya@pacific.example",
    "email": "priya@pacific.example",
    "full_name": "Priya Shah",
    "roles": ["DMS Sales", "..."],
    "app_roles": ["sales"],
    "primary_role": "sales"
  }
}
```

> raises AuthenticationError on bad credentials, disabled account, or a role outside the four DMS roles


#### POST `dms_erp.auth.api.refresh_token` · `guest` (no Bearer token required)

**Refresh token** — Rotates the refresh token; issues a new access token.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `refresh_token` | string | required |  |

**Response**

```json
{
  "access_token": "eyJhbGciOi...(new)",
  "refresh_token": "9Lz7pR2f...(rotated)",
  "token_type": "Bearer",
  "expires_in": 3600
}
```

> ⚠️ reuse detection: presenting an already-rotated-away token revokes that whole session outright (treated as a stolen-token replay), not just a normal rejection


#### POST `dms_erp.auth.api.logout` · `guest` (no Bearer token required)

**Logout (this device)** — Revokes the session tied to the given refresh token.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `refresh_token` | string | required |  |

**Response**

```json
{ "success": true }
```

> idempotent — always 200, even for an already-revoked or unrecognized token, so a client never has to special-case it


#### POST `dms_erp.auth.api.logout_all`

**Logout (all devices)** — Revokes every active session for the calling user.

**Params**

_No parameters._

**Response**

```json
{ "success": true }
```


#### GET `dms_erp.auth.api.me`

**Current user** — Same profile shape as login's `user` field — useful to re-hydrate on app boot from a stored access token.

**Params**

_No parameters._

**Response**

```json
{
  "name": "priya@pacific.example",
  "email": "priya@pacific.example",
  "full_name": "Priya Shah",
  "roles": ["DMS Sales"],
  "app_roles": ["sales"],
  "primary_role": "sales"
}
```


### Dealer-portal login (BRD C.13)

Two ways in. Phone + OTP is always available and needs no setup: `request_otp`/`verify_otp` always return/throw the same generic response whether or not the phone number is actually registered, so this login surface never leaks which numbers exist. The OTP is delivered over WhatsApp (the same `WhatsApp Message` log `dms_erp.comms.api` writes to). On first successful verify, a dealer-portal `User` account is created automatically (role `DMS Dealer`, linked back to the `Customer` via `User.custom_dealer`) — there is no separate dealer signup/registration endpoint.

Email + password is a second, faster way in for a dealer who's set one up: once signed in (via OTP the first time), a dealer sets their own email (`dms_erp.sales.dealer_portal_api.update_my_email`) and password (`set_my_password`) from their profile, then `login_with_password` afterward. There is no "forgot password" email flow — this app sends no real email — so a dealer who forgets their password just falls back to OTP again. `login_with_password` returns/throws the same generic response regardless of which part (unregistered email, no password ever set, wrong password) failed, same non-enumeration guarantee as OTP.

`auth.middleware` confines a dealer session to only the `dms_erp.auth.dealer_api.*` and `dms_erp.sales.dealer_portal_api.*` methods; every other endpoint in this app throws `PermissionError` for it.

#### POST `dms_erp.auth.dealer_api.request_otp` · `guest` (no Bearer token required)

**Request a login code** — looks up the `Customer` whose `custom_phone` matches, and (subject to a 60s resend cooldown) sends a 6-digit code over WhatsApp, valid 5 minutes.

| Param | Type | Required | Notes |
|---|---|---|---|
| `phone` | string | required | matched against `Customer.custom_phone` |

**Response**

```json
{ "success": true }
```

> Always this same response — an unregistered phone number, and a request inside the cooldown window, both return it too, without sending anything new.

#### POST `dms_erp.auth.dealer_api.verify_otp` · `guest` (no Bearer token required)

**Verify the code** — Same access/refresh token pair shape as staff `login()`. Locked out after 5 wrong attempts against a given code (request a new one). `user.dealer` in the response is the `Customer` id this session is scoped to.

| Param | Type | Required | Notes |
|---|---|---|---|
| `phone` | string | required |  |
| `otp` | string | required | the 6-digit code |
| `device_id` | string | required |  |
| `device_name` | string | optional |  |

**Response** — same shape as staff `login()`, e.g. `"user": { "dealer": "CUST-0004", "roles": ["DMS Dealer"], ... }`.

> raises AuthenticationError for a wrong/expired/already-used code, an unregistered phone, or a locked-out attempt count — always the same generic message, never revealing which case it was.

#### POST `dms_erp.auth.dealer_api.login_with_password` · `guest` (no Bearer token required)

**Sign in with email + password** — same access/refresh token pair shape as `verify_otp`. Resolves `Customer.custom_email` → dealer → that dealer's one portal `User` (never the raw input treated as a login id).

| Param | Type | Required | Notes |
|---|---|---|---|
| `email` | string | required | matched against `Customer.custom_email` |
| `password` | string | required |  |
| `device_id` | string | required |  |
| `device_name` | string | optional |  |

**Response** — same shape as `verify_otp`.

> raises AuthenticationError for an unregistered email, a dealer who's never set a password, a wrong password, or a disabled account — always the same generic message.

#### POST `dms_erp.auth.dealer_api.set_my_password` · dealer session required

**Set or change your own portal password** — scoped to the calling session's own account, never a caller-supplied dealer id. Requires `Customer.custom_email` to already be set (`dealer_portal_api.update_my_email`) — a password with no email on file would have no way back in via `login_with_password`.

| Param | Type | Required | Notes |
|---|---|---|---|
| `password` | string | required | at least 8 characters |

```json
{ "success": true }
```

#### POST `dms_erp.sales.dealer_portal_api.update_my_email` · dealer session required

**Set or change your own email** — the identifier `login_with_password` looks up by. Must be unique across dealers (an email already on another dealer's account is rejected) — see `sales.dealer_api._assert_email_available`.

| Param | Type | Required | Notes |
|---|---|---|---|
| `email` | string | required |  |

**Response** — the updated `my_profile()` shape, e.g. `{ "id": "CUST-0004", "name": "...", "phone": "...", "email": "dealer@example.com", "classification": "..." }`.


### User management

Staff accounts over the native User doctype (`dms_erp.auth.user_api`). Only the four DMS roles (`DMS Sales`, `DMS Warehouse`, `DMS Purchase`, `DMS Management`) can be granted or revoked here — `System Manager` and every other ERPNext role are never assignable through this API. Creating/editing is Management/System Manager only; `list_users` is open to any staff user (for picker / salesperson / assigned-to dropdowns).

#### GET `dms_erp.auth.user_api.list_users`

**List staff users** — paginated; hides Administrator/Guest. Returns only id, name, enabled state and DMS role slugs.

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | matches name or email |
| `role` | string | optional | a DMS role name, e.g. `DMS Warehouse` — how a picker dropdown gets only warehouse staff |
| `disabled` | boolean | optional | default false |
| `limit` / `offset` | int | optional | default 20 / 0 |

```json
{ "items": [{"id": "ravi@pacific.example", "email": "ravi@pacific.example", "fullName": "Ravi Kumar", "enabled": true, "appRoles": ["warehouse"]}], "total": 1, "limit": 20, "offset": 0 }
```

#### POST `dms_erp.auth.user_api.create_user`

**Create a staff user** — Management/System Manager only. Password must satisfy the site's password policy.

| Param | Type | Required | Notes |
|---|---|---|---|
| `email` | string | required | becomes the User id |
| `full_name` | string | required |  |
| `password` | string | required |  |
| `roles` | array of string | required | at least one of the four DMS roles |

**Response** — same shape as one row of list_users.

#### POST `dms_erp.auth.user_api.update_user`

**Edit a staff user** — Management/System Manager only. Cannot edit Administrator/Guest, cannot change your own roles or disable yourself, and only a System Manager can edit another System Manager. Disabling a user also revokes their open sessions. Other (non-DMS) roles the user holds are left untouched.

| Param | Type | Required | Notes |
|---|---|---|---|
| `user` | string | required | User id (email) |
| `patch` | object | required | keys: fullName, enabled, roles (the full desired set of DMS roles) |

**Response** — same shape as one row of list_users.


---

## Dealers

Thin read layer over native Customer — every other module already treats a dealer as a bare Customer id. `classification` (BRD C.1.4), `dealerType` (BRD C.4.3), and `salesperson` (BRD C.12.3) are the three custom fields on Customer (sales/setup.py).

#### GET `dms_erp.sales.dealer_api.list_dealers`

**List / search dealers**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | substring match on dealer name |
| `disabled` | bool | optional, default false | true to list disabled dealers instead of active ones |

**Response**

```json
[
  { "id": "CUST-0004", "name": "Shree Ganesh Tiles", "group": "Retail Dealer",
    "territory": "Saurashtra", "creditLimit": 500000, "disabled": false,
    "classification": "Dealer", "priceList": null, "dealerType": "Retail", "salesperson": "priya@pacific.example",
    "phone": "9820012345", "priceVisible": true, "email": "shreeganesh@example.com",
    "outOfStation": false, "gstin": "24ABCDE1234F1Z5", "address": "Ring Road, Rajkot",
    "outstanding": 42000,
    "portalAccountCreated": true, "hasPassword": true, "lastLoginAt": "2026-10-20 09:14:02" },
  { "id": "CUST-0007", "name": "Om Sanitary & Tiles", "group": "Retail Dealer",
    "territory": "Kutch", "creditLimit": 250000, "disabled": false,
    "classification": "Standard Dealer", "priceList": "Export", "dealerType": "Retail", "salesperson": null,
    "phone": null, "priceVisible": true, "email": null, "outOfStation": false,
    "gstin": null, "address": null, "outstanding": 0,
    "portalAccountCreated": false, "hasPassword": false, "lastLoginAt": null }
]
```

> `classification` is recomputed nightly (recompute_dealer_classifications) from confirmed Sales Order value, not editable directly. `priceList` (ERPNext's native `Customer.default_price_list`) is a manual override that always wins over `classification` for every quote/order line when set (`pricing.api.get_price_for_dealer`) — null means "no override, price off the classification tier as usual." `dealerType` is written through `create_dealer` / `update_dealer` below. `salesperson` is written through `set_dealer_salesperson` below. `phone`/`email`/`gstin`/`address`/`priceVisible`/`outOfStation`/`priceList` are also written through `create_dealer` / `update_dealer`.
> `portalAccountCreated`/`hasPassword`/`lastLoginAt` (BRD C.13) are staff-only onboarding visibility, read-only here — a portal `User` is created lazily on a dealer's first OTP login (never at Customer-creation time), and a password is always self-service (`auth.dealer_api.set_my_password` — no staff-side equivalent exists). `lastLoginAt` is the most recent `Auth Session.issued_at` for that dealer, bumped on refresh-token rotation too, so it reflects "last active," not just "last fresh login."


#### GET `dms_erp.sales.dealer_api.get_dealer`

**Get single dealer**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required | Customer id, e.g. CUST-0004 |

**Response**

```json
(same shape as one row of list_dealers)
```


#### POST `dms_erp.sales.dealer_api.set_dealer_salesperson`

**Assign (or clear) a dealer's salesperson** (BRD C.12.3) — Sales/Management only. Ownership of the dealer relationship only; targets/performance-vs-target reporting is a deliberate follow-up, not built here.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `salesperson` | string | optional | a User id; pass null/omit to clear the assignment |

**Response**

```json
(same shape as one row of list_dealers)
```


#### POST `dms_erp.sales.dealer_api.create_dealer`

**Create a dealer** (BRD MD-01) — Sales/Management only. Creates a native Customer. `group` / `territory` fall back to the site's Selling Settings defaults when omitted; ERPNext rejects a group-type Customer Group, so pass a real leaf group.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `name` | string | required | rejected if a dealer with this name already exists |
| `group` | string | optional | Customer Group (leaf) |
| `territory` | string | optional |  |
| `dealer_type` | string | optional | Retail / Bulk / Project |
| `credit_limit` | number | optional | stored on the Customer Credit Limit child row for this app's company |
| `salesperson` | string | optional | a User id |
| `phone` | string | optional | dealer portal OTP login identifier (BRD C.13); normalized to a bare 10-digit Indian mobile number, rejected if it can't be |
| `price_visible` | bool | optional | left unset takes the field's own default (visible — BRD C.13.1) |
| `email` | string | optional | rejected if already registered to another dealer (see dealer_api's module docstring) |
| `out_of_station` | bool | optional | BRD C.1.4 floor; only takes effect at the next classification recompute |
| `gstin` | string | optional | free text, not checksum-validated |
| `address` | string | optional | free text |
| `price_list` | string | optional | manual override of the classification tier (`dms_erp.sales.dealer_api.list_price_lists` for valid values); rejected if not an enabled selling Price List |

**Response**

```json
(same shape as one row of list_dealers)
```


#### GET `dms_erp.sales.dealer_api.list_price_lists`

**List enabled selling Price Lists**, for the `priceList` / `price_list` picker above — includes the three classification-tier lists (Standard Dealer / Dealer / Master Dealer) alongside any other selling Price List staff have created in Desk.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | substring match on Price List name |

**Response**

```json
["Dealer", "Master Dealer", "Standard Dealer", "Export"]
```


#### POST `dms_erp.sales.dealer_api.update_dealer`

**Edit a dealer** — Sales/Management only. Unknown keys are ignored; `classification` is deliberately not editable (recomputed nightly).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required | Customer id |
| `patch` | object | required | keys: name, group, territory, dealerType, salesperson, creditLimit, disabled, phone, priceVisible, email, outOfStation, gstin, address, priceList |

**Response**

```json
(same shape as one row of list_dealers)
```


---

## Dealer Addresses (BRD C.3.3)

Real ERPNext `Address` records, Dynamic-Linked to the dealer's `Customer` —
unrelated to the free-text `Customer.custom_address`/`custom_gstin` fields above.
Scoped to `address_type` "Billing"/"Shipping" only. `customer_address`/
`shipping_address_name` on Quotations and Sales Orders (see below) are now
mandatory and must each name a real Address created here for that dealer.

#### POST `dms_erp.sales.dealer_address_api.create_dealer_address`

**Create a dealer address** — Sales/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required | Customer id |
| `address_type` | string | required | `Billing` or `Shipping` only |
| `address_line1` | string | required |  |
| `city` | string | required |  |
| `state` | string | required |  |
| `pincode` | string | required |  |
| `address_line2` | string | optional |  |
| `country` | string | default "India" |  |
| `is_primary` | bool | default false | sets `is_primary_address` (Billing) or `is_shipping_address` (Shipping) — the two flags are independent |

**Response**

```json
{ "message": { "id": "Sharma Tiles-Billing-1", "addressType": "Billing", "addressLine1": "12 Industrial Estate",
  "addressLine2": null, "city": "Morbi", "state": "Gujarat", "pincode": "363641", "country": "India",
  "isPrimary": true, "isShipping": false } }
```


#### GET `dms_erp.sales.dealer_address_api.list_dealer_addresses`

**List a dealer's addresses**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |

**Response**

```json
(array of the same shape create_dealer_address returns)
```


#### POST `dms_erp.sales.dealer_address_api.update_dealer_address`

**Edit a dealer address** — Sales/Management only. No ownership/dealer param — any Sales/Management staff can edit any address (this is a staff-only tool; a hypothetical dealer-self-service version is out of scope this round).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `address` | string | required | Address id |
| `...fields` | — | optional | any of address_type, address_line1, address_line2, city, state, pincode, country, is_primary |

**Response**

```json
(same shape as create_dealer_address)
```


---

## Suppliers

Thin layer over native Supplier — every other module already treats a supplier as a bare Supplier id. `latitude`/`longitude` (BRD C.1.6) are the only custom fields (purchase/setup.py).

#### GET `dms_erp.purchase.supplier_api.list_suppliers`

**List / search suppliers.** Params: `search` (string, optional), `disabled` (boolean, default false).

**Response** — array of `{id, name, group, country, disabled, latitude, longitude}`.

#### GET `dms_erp.purchase.supplier_api.get_supplier`

**Get single supplier.** Params: `supplier` (string, required). Response: same shape as one row of list_suppliers.

#### POST `dms_erp.purchase.supplier_api.set_supplier_location`

**Set supplier GPS** (BRD C.1.6) — Purchase/Management only. Params: `supplier`, `latitude`, `longitude` (all required).

#### POST `dms_erp.purchase.supplier_api.create_supplier`

**Create a supplier** (BRD MD-02) — Purchase/Management only. Creates a native Supplier. `group` falls back to the site's Buying Settings default when omitted.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `name` | string | required | rejected if a supplier with this name already exists |
| `group` | string | optional | Supplier Group |
| `country` | string | optional |  |
| `latitude` | number | optional |  |
| `longitude` | number | optional |  |

**Response** — same shape as one row of list_suppliers.

#### POST `dms_erp.purchase.supplier_api.update_supplier`

**Edit a supplier** — Purchase/Management only. Unknown keys are ignored.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `supplier` | string | required | Supplier id |
| `patch` | object | required | keys: name, group, country, latitude, longitude, disabled |

**Response** — same shape as one row of list_suppliers.


---

## Products / Item Master

Native ERPNext Item. The 5-state discontinuation lifecycle and altItemId are both real, enforced downstream (reorder engine, quotation gate) — not display labels. `status` is that internal value; `statusLabel` is its BRD C.10.5 display label, white-labeled per-deployment via `DMS Catalog Settings` (see `get_status_label_map` below) and falling back to the raw `status` value when unconfigured.

#### GET `dms_erp.catalog.api.list_products`

**List / search products** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | optional | if set, filtered through that dealer's catalog assignment AND current sellability (Phase 11) |
| `search` | string | optional | substring match on product name |
| `category` | string | optional | exact match on Item Group, e.g. "Vitrified" |
| `status` | string | optional | exact match on the 5-state discontinuation lifecycle |
| `supplier` | string | optional | exact match on the item's current landing-cost supplier (Item Price Proposal.supplier) — items with no price proposal at all never match |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "PVT-6060", "code": "PVT-6060", "name": "Marbella Beige Vitrified 600x600",
    "size": "600x600mm", "finish": "Glossy", "color": "Beige", "series": "Marbella",
    "seriesRef": "Marbella", "bulkQtyThreshold": 200, "retailQtyThreshold": 50,
    "category": "Vitrified", "swatch": "#D8C7A8",
    "stockQty": 1840, "bay": "—", "lastSoldDays": 0,
    "dealerPrice": 560, "status": "Active", "statusLabel": "Active", "isReorderable": true, "isSellable": true,
    "piecesPerBox": 4, "sqftPerBox": 17.44, "weightPerBoxKg": 32,
    "leadTimeDays": 21, "altItemId": null,
    "dealerCodes": [{"dealer": "Anand Tiles", "customerItemCode": "AT-PVT-6060", "sampleIssued": true}],
    "images": [{"image": "/files/pvt-6060.jpg", "imageType": "Product", "isPrimary": true}]
  }],
  "total": 214, "limit": 20, "offset": 0
}
```

> ⚠️ bay and lastSoldDays are stubs — a real item can span several bays (see Stock/Lots for the per-bay breakdown), and last-sold has no dedicated aggregation yet


#### GET `dms_erp.catalog.api.get_product`

**Get single product**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required | Item code |

**Response**

```json
(same shape as one row of list_products' "items")
```


#### GET `dms_erp.catalog.api.list_item_groups`

**List / search product categories** — paginated. Backed by the native `Item Group`
tree, filtered to the leaf categories `catalog/setup.py` seeds (the root "All Item
Groups" is excluded). No separate detail endpoint — a category has nothing beyond
its name and parent worth a second call for.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | substring match on category name |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [
    { "id": "Vitrified", "name": "Vitrified", "parentItemGroup": "All Item Groups" },
    { "id": "Floor Tiles", "name": "Floor Tiles", "parentItemGroup": "All Item Groups" }
  ],
  "total": 4, "limit": 20, "offset": 0
}
```


#### POST `dms_erp.catalog.api.create_product`

**Create product** — Also seeds a Pending price proposal (Purchase/Management must separately call approve_price to publish dealerPrice).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required |  |
| `name` | string | required |  |
| `category` | string | required | Item Group |
| `supplier` | string | required | for the seeded price proposal |
| `purchase_cost` | number | required |  |
| `margin_pct` | number | required |  |
| `effective_date` | date | required |  |
| `series_ref` | string | **required** | Series master name (BRD C.1.1) — `finish`/`pieces_per_box`/`sqft_per_box`/`weight_per_box_kg` fall back to the Series' own values for any of those left unset here (explicit params always win); `bulkQtyThreshold`/`retailQtyThreshold` and the `series` display label always come from the Series, with no caller override (matches ERPNext's own "fetch_from" convention — a link-derived label can't be set independently, so it can't drift out of sync with the master it's linked to). Enforced on creation only — a handful of items created before this rule existed have no Series attached, and `update_product` still allows leaving it unset when editing one of those. |
| `size, finish, color, swatch` | string | optional |  |
| `status` | string | default "Active" | one of the 5 lifecycle states |
| `pieces_per_box, sqft_per_box, weight_per_box_kg` | number | default 0 |  |
| `box_thickness_mm` | number | optional | Thickness of one packed box; bay capacity uses it with the tile size. `update_product` takes it as `boxThicknessMm`. |
| `packing_type` | string | optional | Packing Type name (Cotton, Thermocol, ...). Blank takes the default type. `update_product` takes it as `packingType`. |
| `box_thickness_adjustment_mm` | number | optional | Per-item correction to the box thickness, negative down to -150. `update_product` takes it as `boxThicknessAdjustmentMm`. |

Box thickness is worked out on every Item save as tile thickness x pieces per box + packing allowance + adjustment, so a `box_thickness_mm` sent with these three readable is replaced by the worked-out figure. It is only kept when the tile thickness (text such as `9mm`) or pieces per box cannot be read. Items return `packingType` and `boxThicknessAdjustmentMm` beside `boxThicknessMm`.

**Packing types** (`dms_erp.catalog.packing_type_api`): `list_packing_types` (GET) returns `[{id, name, allowanceMm, isDefault, notes}]`; `create_packing_type(name, allowance_mm, is_default=0, notes)` and `update_packing_type(packing_type, patch)` (`allowanceMm`, `isDefault`, `notes`) need Purchase, Management or System Manager. Changing an allowance refreshes every item that uses it in the background.

`dms_erp.catalog.api.set_packing_type(items, packing_type)` (POST, Purchase/Management/System Manager) tags up to 500 items with one packing type (blank = back to the default) and works their box thickness out again: `{updated, failed: [{item, error}]}`. The staff app calls it in chunks of 200 from Products > "Set packing type", which applies to the items matching the current filters. The bulk Excel sheet's item sheet also has Packing Type and Box Thickness Adjustment (mm) columns.
| `lead_time_days` | int | default 0 |  |
| `alt_item` | string | optional | substitute Item code (kept for old callers; use `alt_items`) |
| `alt_items` | array of string | optional | any number of substitute Item codes, up to 20 |
| `hsn_code` | string | optional | only meaningful when india_compliance is installed |

**Response**

```json
(same shape as get_product)
```


#### POST `dms_erp.catalog.api.update_product`

**Update product** — Patch-style. `status` is validated against the 5-state list; `altItemIds` (a list, in order; `[]` clears) replaces the item's native Item Alternative links. The old single `altItemId` is still accepted and still returned as the first of the list.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required | Item code |
| `patch` | object | required | keys: name, category, size, finish, color, swatch, status, piecesPerBox, sqftPerBox, weightPerBoxKg, leadTimeDays, altItemIds (or the older altItemId), hsnCode, seriesRef, bulkQtyThreshold, retailQtyThreshold, dealerCodes, images. `series` (the display label) isn't a settable key — like `create_product`, it's always re-derived from `seriesRef` whenever that key is present in the patch, never independently editable. |

**Response**

```json
(same shape as get_product)
```

> status: Active → Partially Discontinued → Factory Discontinued → Display Removal Pending → Pulled Back. isReorderable is false from Factory Discontinued on; isSellable is false only at Pulled Back. These are the real internal values `patch.status` is validated against — `statusLabel` (BRD C.10.5's display label) is never a settable key.

> `dealerCodes` / `images` replace the entire child table each call (same convention as Pickup Run's `lines`), with rows shaped `{dealer, customer_item_code, sample_issued}` / `{image, image_type, is_primary}` — not the camelCase `_serialize` output shape.


#### GET `dms_erp.catalog.api.get_status_label_map`

**BRD C.10.5's configured display label for each real status** — for screens needing the whole set (filter dropdowns, the item edit form) rather than one resolved label already riding on a loaded product (`statusLabel` on `get_product`/`list_all_products_bulk`/`list_products` already covers that case). White-labeled per-deployment via the `DMS Catalog Settings` Single (Desk-only, no frontend settings screen); a status with no configured row falls back to its own raw internal value.

**Response**

```json
{ "Active": "Active", "Partially Discontinued": "PDC", "Factory Discontinued": "Against Order", "Display Removal Pending": "Display Removal Pending", "Pulled Back": "Pulled Back" }
```


#### POST `dms_erp.catalog.api.upload_product_image`

**Upload one image and add it to the gallery** (BRD D.4) — Purchase/Management only. `multipart/form-data`, not JSON — the file goes in a form field named `file`; `item`/`image_type`/`is_primary` are ordinary form fields alongside it, not query params. Appends one row rather than replacing the whole gallery (unlike `update_product`'s `images` patch, which is for when the caller already has URLs in hand).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required | Item code |
| `file` | file (multipart field) | required | the image itself |
| `image_type` | string | optional, default "Product" | "Product" \| "Application" \| "Additional" |
| `is_primary` | string | optional, default false | "true"/"1" to mark this the primary image |

**Response**

```json
(same shape as get_product)
```


#### POST `dms_erp.catalog.api.remove_product_image`

**Remove one image from the gallery** — Purchase/Management only. Drops the matching row by its `image` URL; the underlying File document itself is left alone.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required | Item code |
| `image` | string | required | the image URL, as returned in `images[].image` |

**Response**

```json
(same shape as get_product)
```


#### GET `dms_erp.catalog.api.resolve_dealer_code`

**Resolve a dealer's own item code** (BRD C.1.5/D.4) — the prerequisite for the WhatsApp flow and dealer-app catalog gating: a dealer only ever types/scans their own code, never the internal item_code.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required | Customer name |
| `code` | string | required | the dealer's own customer_item_code |

**Response**

```json
(same shape as get_product, or null if the code doesn't resolve for that dealer)
```


---


## Series Master

BRD C.1.1's central master concept: a Series carries a supplier, tile attributes (size/thickness/finish), UOM conversions and retail/bulk qty thresholds. `create_product`/`update_product`'s `series_ref` param propagates these onto an Item at creation (see Products / Item Master above). Doesn't publish prices directly — `priceListRates` is a source for future per-Series pricing work, not yet wired to any live Item Price.

> **Product withdrawal** (BRD C.10.5) — a Series opts in with `withdrawalAutomationEnabled` and three limits above 0. An item qualifies when at least `withdrawalMinStoreCount` dealers have had it on display for `withdrawalMinDisplayMonths` months AND its retail invoice sales over 12 months are below `withdrawalMinAnnualSalesBoxes`. The daily job `dms_erp.catalog.withdrawal_api.evaluate_product_withdrawals` only notifies Management. `GET withdrawal_api.withdrawal_review` returns `{candidates, removals, pulledBack, canConfirm}` (`pulledBack` = the latest 50 displays already pulled back, with condition and decision); `POST withdrawal_api.confirm_withdrawal(item, next_status)` (Management) moves one item one step (Active → Partially Discontinued → Factory Discontinued → Display Removal Pending, never Pulled Back) and returns the displays to pull back and suggested alternates.

#### GET `dms_erp.catalog.series_api.list_series`

**List / search series** — paginated.

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | substring match on series name |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "Marbella", "seriesName": "Marbella", "supplier": "Orient Ceramics",
    "size": "600x600mm", "thickness": "9mm", "finish": "Glossy",
    "piecesPerBox": 4, "sqftPerBox": 17.44, "weightPerBoxKg": 32,
    "bulkQtyThreshold": 200, "retailQtyThreshold": 50,
    "withdrawalAutomationEnabled": false, "withdrawalMinDisplayMonths": null,
    "withdrawalMinStoreCount": null, "withdrawalMinAnnualSalesBoxes": null,
    "priceListRates": [{"priceList": "Standard Selling", "rate": 560}]
  }],
  "total": 12, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.catalog.series_api.get_series`

**Get single series** — `series` (string, required) is the Series name. Response: same shape as one row of `list_series`' "items".


#### POST `dms_erp.catalog.series_api.create_series`

**Create series** — Purchase/Management only.

| Param | Type | Required | Notes |
|---|---|---|---|
| `series_name` | string | required | also the doc name |
| `supplier, size, thickness, finish` | string | optional |  |
| `pieces_per_box, sqft_per_box, weight_per_box_kg` | number | default 0 |  |
| `bulk_qty_threshold, retail_qty_threshold` | int | default 0 |  |
| `withdrawal_automation_enabled` | bool | default false | opt this series into the withdrawal-automation job — see the note above |
| `withdrawal_min_display_months, withdrawal_min_store_count, withdrawal_min_annual_sales_boxes` | int | default 0 | all three must be positive for the job to act on this series |
| `price_list_rates` | array | optional | `[{price_list, rate}, ...]` |

**Response**: same shape as `get_series`.


#### POST `dms_erp.catalog.series_api.update_series`

**Update series** — Patch-style, Purchase/Management only.

| Param | Type | Required | Notes |
|---|---|---|---|
| `series` | string | required | Series name |
| `patch` | object | required | keys: supplier, size, thickness, finish, piecesPerBox, sqftPerBox, weightPerBoxKg, bulkQtyThreshold, retailQtyThreshold, withdrawalAutomationEnabled, withdrawalMinDisplayMonths, withdrawalMinStoreCount, withdrawalMinAnnualSalesBoxes, priceListRates |

**Response**: same shape as `get_series`.


---

## Pricing

Item Price Proposal (custom doctype, holds the audit trail) publishes to native Item Price on approval — every other ERPNext read of item pricing sees the standard thing.

#### GET `dms_erp.pricing.api.list_price_records`

**List price records** — paginated. Every Item Price Proposal, regardless of status.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{ "items": [(same shape as get_price_record)], "total": 62, "limit": 20, "offset": 0 }
```


#### GET `dms_erp.pricing.api.get_price_record`

**Get price record** — Landing-cost inputs, computed landingCost/suggestedPrice, and full approval history — all in one call.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |

**Response**

```json
{
  "productId": "PVT-6060", "supplier": "Orient Ceramics",
  "purchaseCost": 380, "freight": 22, "handling": 8, "otherCosts": 5,
  "marginPct": 25, "effectiveDate": "2026-08-01", "status": "Approved",
  "remarks": "Launch pricing", "landingCost": 415, "suggestedPrice": 519,
  "history": [
    { "id": "row-1", "oldPrice": null, "newPrice": 560, "costPrice": 415,
      "marginPct": 25, "effectiveDate": "2026-08-01", "approvedBy": "priya@pacific.example",
      "reason": "Launch", "updatedAt": "2026-08-01 11:02:14" }
  ]
}
```

> ⚠️ price history is this endpoint's `history` array, not a separate call


#### POST `dms_erp.pricing.api.save_cost_inputs`

**Save cost inputs** — Purchase/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `supplier` | string | required |  |
| `purchase_cost` | number | required |  |
| `freight, handling, other_costs, margin_pct` | number | default 0 |  |
| `effective_date` | date | optional |  |
| `remarks` | string | optional |  |

**Response**

```json
(same shape as get_price_record)
```


#### POST `dms_erp.pricing.api.approve_price`

**Approve price** — Publishes `final_price` to the chosen price list (default the native Dealer list → Product.dealerPrice everywhere) and appends a history row that records which list. For the Dealer list only: the proposal's status becomes "Approved", and if the item has a Series (`custom_series_ref`) with Standard Dealer/Master Dealer rates in its `priceListRates` (BRD C.1.4/C.7.1), those are published in the same call. For Standard Dealer / Master Dealer: only that list's rate is written — status is left as it was (it tracks the Dealer launch price) and the Series rates are not re-published over it.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `final_price` | number | required |  |
| `reason` | string | optional |  |
| `price_list` | string | optional | one of "Standard Dealer", "Dealer", "Master Dealer", "MRP"; defaults to "Dealer". "MRP" behaves like the other non-Dealer lists. Anything else is rejected and nothing is written. |

**Response**

```json
(same shape as get_price_record; status "Approved" when price_list is "Dealer". Each history row now carries `priceList`, "Dealer" for rows approved before this existed.)
```


#### GET `dms_erp.pricing.api.get_dealer_tier_prices`

**Get an item's three tier price-list rates** — BRD C.1.4/C.7.1. For a price-list management screen — `null` for a list that has no rate published yet (the common case for Standard Dealer/Master Dealer until a Series with tiered rates exists, or someone hand-sets one via `set_dealer_tier_price`).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |

**Response**

```json
{ "Standard Dealer": null, "Dealer": 500, "Master Dealer": 700 }
```


#### POST `dms_erp.pricing.api.set_dealer_tier_price`

**Hand-set one tier's rate for an item** — Purchase/Management only. For items whose Series doesn't carry pre-configured `priceListRates` (`approve_price`'s automatic publish), or to override one. Does not touch the other two lists.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `price_list` | string | required | one of "Standard Dealer", "Dealer", "Master Dealer" |
| `rate` | number | required |  |

**Response**

```json
(same shape as get_dealer_tier_prices)
```


---

## Dealer Catalog Visibility

Assignment (is_visible) and sellability are two separate questions, enforced at different points — see the note on catalog_for.

> BRD C.1.5: day-to-day, this assignment is meant to follow a dealer's issued-sample list, not be set by hand — `catalog.sample_api.issue_sample` (see Sample & Display Management below) now calls the same assignment mechanism directly the moment a sample is actually issued. `set_product_visibility`/`set_category_visibility` below stay available as Purchase/Management admin overrides (bulk category grants, manual correction), not the primary path.

#### GET `dms_erp.catalog.dealer_catalog_api.catalog_for`

**Get catalog for dealer** — Item codes this dealer can inquire/quote for.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |

**Response**

```json
["PVT-6060", "PVT-8080-GL", "WT-3060-MT"]
```

> already filters to currently-sellable items (Phase 11), not just assignment — a Pulled Back item never appears here even if it was assigned visible before being pulled back. A dealer with no Dealer Catalog gets `[]`: items start switched off for every dealer.


#### POST `dms_erp.catalog.dealer_catalog_api.set_product_visibility`

**Set product visibility** — Purchase/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `item` | string | required |  |
| `visible` | bool | required |  |

Switching an item on also generates that dealer's code for the item (for example `7SP-0001`); switching it off keeps the code.

**Response**

```json
{ "success": true }
```


#### POST `dms_erp.catalog.dealer_catalog_api.set_category_visibility`

**Set category visibility (bulk)** — Purchase/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `item_group` | string | required |  |
| `visible` | bool | required |  |

**Response**

```json
{ "success": true }
```


#### GET `dms_erp.catalog.dealer_catalog_api.category_coverage`

**Category coverage**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `item_group` | string | required |  |

**Response**

```json
{ "total": 24, "visible": 18 }
```


#### GET `dms_erp.catalog.dealer_catalog_api.dealer_catalog_export`

**Dealer catalog export** (BRD C.14) — a printable per-dealer catalog sheet, limited to what `catalog_for` already resolves as visible-and-sellable for that dealer. Rendered as plain HTML (not a Desk Print Format — this app never redirects into `/app`), same approach as `allocation_api.render_box_stickers_html`: the frontend opens the returned document in a new tab and hands off to the browser's own Print / Save-as-PDF.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `include_price` | bool | default true | price-inclusive/exclusive format toggle. When true, the price shown is *this dealer's own tier rate* (`pricing.get_price_for_dealer`), not a flat list price |

**Response**

A JSON string (the usual `{"message": "..."}` envelope) containing the full HTML document — a table of thumbnail / item code (+ the dealer's own mapped code, if any) / name / series / size-finish, and a price column when `include_price` is true.


---

## Sample & Display Management

BRD C.10. Lifecycle: Sales/Management raise a `Sample Request` for a dealer → Warehouse/Management approve it → `issue_sample` moves it out (a real Material Issue Stock Entry — deliberately not the bay-to-bay Material Transfer `warehouse.transfer_api` uses, to sidestep that module's known `list_stock_lots` bug), generates the dealer-specific QR, auto-creates a `Display Placement Slip` (starts the monitoring clock), and grants this dealer catalog visibility for the item (BRD C.1.5, see above). A daily job nudges dealers at the 3/6/12-month marks; `record_reconciliation` logs the outcome and `pullback_display` records a display's return.

> `pullback_display` does not move stock — it only records condition and the resell/write-off/clearance decision. Physically returning boxes to a bay is the existing inward/allocation flow, once a warehouse team member actually has them in hand.

#### POST `dms_erp.catalog.sample_api.create_sample_request`

**Request a sample** — Sales/Management only.

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `dealer` | string | required |  |
| `qty` | number | default 1 |  |

**Response**

```json
{ "id": "SR-2026-00001", "item": "PVT-6060", "dealer": "Sharma Tiles", "qty": 1, "requestedBy": "sales@pacificinc.in", "requestDate": "2026-09-24", "approvalStatus": "Pending", "approver": null, "batch": null, "sampleQrCode": null }
```


#### GET `dms_erp.catalog.sample_api.list_sample_requests`

**List sample requests** — paginated. Params: `status` (Pending/Approved/Rejected/Issued, optional), `dealer` (optional), `limit`/`offset`.

#### GET `dms_erp.catalog.sample_api.get_sample_request`

**Get single sample request** — `request` (string, required). Response: same shape as one row of `list_sample_requests`.


#### POST `dms_erp.catalog.sample_api.approve_sample_request`

**Approve or reject a sample request** — Warehouse/Management only. Only a Pending request can be actioned.

| Param | Type | Required | Notes |
|---|---|---|---|
| `request` | string | required |  |
| `approve` | bool | required | true → Approved, false → Rejected |
| `batch` | string | optional | traceability only (BRD C.10.1) — not binding on any future sale |

**Response** — same shape as `get_sample_request`.


#### POST `dms_erp.catalog.sample_api.issue_sample`

**Issue an approved sample** — Warehouse/Management only. Only an Approved request can be issued.

| Param | Type | Required | Notes |
|---|---|---|---|
| `request` | string | required |  |
| `bay` | string | required | bay code the sample is drawn from |
| `batch_no` | string | optional | falls back to the request's own `batch` if set |
| `photo` | string (file url) | optional | attached to the auto-created Display Placement Slip |

**Response**

```json
{ "sampleRequest": { "...": "approvalStatus now Issued, sampleQrCode set" }, "placement": { "id": "DPS-2026-00001", "sampleRequest": "SR-2026-00001", "item": "PVT-6060", "dealer": "Sharma Tiles", "displayQty": 1, "placementDate": "2026-09-24", "status": "Active", "condition": null, "photo": null, "pullbackDecision": null, "lastReminderSent": null, "lastReminderIntervalMonths": null } }
```


#### GET `dms_erp.catalog.sample_api.list_display_placements`

**List display placements** — paginated. Params: `dealer`, `item`, `status` (Active/Removed/Pulled Back), all optional, `limit`/`offset`.

#### GET `dms_erp.catalog.sample_api.get_display_placement`

**Get single display placement** — `slip` (string, required). Response: same shape as one row of `list_display_placements`.


#### POST `dms_erp.catalog.sample_api.record_reconciliation`

**Log a monitoring-cycle outcome** (BRD C.10.3) — Sales/Warehouse/Management. A "Removed"/"Loose Not Shown" response defaults `action` to Pullback (and moves the placement to status Removed) unless the caller passes an explicit override; "Still Displayed" defaults to Keep.

| Param | Type | Required | Notes |
|---|---|---|---|
| `placement_slip` | string | required |  |
| `response` | string | required | Still Displayed / Removed / Loose Not Shown |
| `responded_via` | string | default "Staff" | WhatsApp / Staff |
| `responded_by` | string | optional | defaults to the calling user when responded_via is Staff |
| `action` | string | optional | Keep / Put-up Replacement / Pullback — overrides the response-based default |
| `remarks` | string | optional |  |

**Response**

```json
{ "id": "SDR-2026-00001", "placementSlip": "DPS-2026-00001", "dealer": "Sharma Tiles", "item": "PVT-6060", "reconDate": "2026-09-24", "response": "Still Displayed", "respondedVia": "Staff", "respondedBy": "sales@pacificinc.in", "action": "Keep", "remarks": null }
```


#### GET `dms_erp.catalog.sample_api.list_dealer_displays`

**A dealer's samples on display now** — Sales/Warehouse/Management. Active Display Placement Slips only, oldest first, each with the latest answer on record. Feeds the "Reconcile dealer samples" screen (staff app Reconciliation tab, and ERP Desk from the Customer form or the Sample Display Reconciliation list).

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required | Customer id |

**Response**

```json
[ { "placement": "DPS-2026-00001", "item": "PVT-6060", "itemName": "PVT 600x600 Ivory", "displayQty": 1, "placementDate": "2026-06-01", "lastResponse": "Still Displayed", "lastResponseDate": "2026-09-01" } ]
```


#### POST `dms_erp.catalog.sample_api.record_reconciliations_bulk`

**Answer all of a dealer's displays in one save** — Sales/Warehouse/Management. Each entry becomes its own Sample Display Reconciliation (same rules and defaults as `record_reconciliation`, always responded via Staff), so every sample keeps its own history. All-or-nothing: every entry is checked first, and a slip that is not this dealer's, is no longer Active, appears twice, or has an invalid response/action refuses the whole batch.

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required | Customer id |
| `entries` | array | required | `[{ placementSlip, response, action?, remarks? }]`; `action` as in `record_reconciliation` |

**Response** — `{ "items": [ ...one reconciliation each, same shape as record_reconciliation... ] }`


#### POST `dms_erp.catalog.sample_api.pullback_display`

**Record a display pullback** (BRD C.10.4) — Sales/Warehouse/Management. Sets the placement's status to Pulled Back; does not move stock (see the module note above).

| Param | Type | Required | Notes |
|---|---|---|---|
| `placement_slip` | string | required |  |
| `condition` | string | required | Good / Fair / Damaged |
| `decision` | string | required | Resell / Write-off / Clearance |

**Response** — same shape as one row of `list_display_placements`.


---

## Inquiries

Real custom doctype with full CRUD — the frontend's own creation flow is the thing that's a stub, not this.

#### GET `dms_erp.sales.inquiry_api.list_inquiries`

**List / search inquiries** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | optional |  |
| `status` | string | optional | one of the 10 lifecycle states |
| `search` | string | optional | substring match on item code |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "INQ-2026-00042", "number": "INQ-2026-00042", "date": "2026-08-29",
    "dealerId": "CUST-0004", "productId": "PVT-6060", "qty": 60, "status": "Open",
    "source": "WhatsApp", "expectedDelivery": "2026-09-05", "followUpDate": "2026-08-31",
    "assignedTo": "priya@pacific.example", "remarks": null, "whatsappReplied": false
  }],
  "total": 87, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.sales.inquiry_api.get_inquiry`

**Get single inquiry**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `inquiry` | string | required |  |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.sales.inquiry_api.create_inquiry`

**Create inquiry** — Sales/Management only. Status always starts "Open".

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `item` | string | required |  |
| `qty` | number | required |  |
| `source` | string | required | Phone | WhatsApp | Internal | Other |
| `expected_delivery, follow_up_date` | date | optional |  |
| `assigned_to` | string | optional, defaults to caller |  |
| `remarks` | string | optional |  |

**Response**

```json
(same shape as one list row, plus "duplicateOf")
```

> enforces the same dealer-catalog visibility + sellability gate Quotation has always had — a hidden or Pulled Back item is rejected here (PermissionError / ValidationError), not just further down the funnel

> BRD C.2.4 — `duplicateOf` is the id of the most recent still-open inquiry for the same dealer+item within the last `sales.utils.DUPLICATE_INQUIRY_WINDOW_DAYS` (7), or `null`. A hint for the caller to warn and let the user confirm-and-continue, not a block — the inquiry is created either way.


#### POST `dms_erp.sales.inquiry_api.update_inquiry`

**Update inquiry** — Sales/Management only. Patch-style.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `inquiry` | string | required |  |
| `patch` | object | required | keys: qty, status, source, expectedDelivery, followUpDate, assignedTo, remarks, whatsappReplied |

**Response**

```json
(same shape as one list row)
```


---

## Quotations

Native ERPNext Quotation, submitted immediately (no draft step). Line editing goes through a cancel+amend cycle, not in-place mutation.

#### GET `dms_erp.sales.quotation_api.list_quotations`

**List / search quotations** — paginated. Excludes cancelled (amend-superseded) quotations.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | optional |  |
| `search` | string | optional | substring match on quotation number |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "SQTN-2026-00011", "number": "SQTN-2026-00011", "date": "2026-08-29",
    "dealerId": "CUST-0004", "validTill": "2026-09-05", "markupPct": 12, "freight": 1500,
    "inquiryId": "INQ-2026-00042",
    "lines": [{ "itemCode": "PVT-6060", "qty": 60, "rate": 627 }],
    "total": 37620, "status": "Open"
  }],
  "total": 31, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.sales.quotation_api.get_quotation`

**Get single quotation**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `quotation` | string | required |  |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.sales.quotation_api.create_quotation`

**Create quotation from inquiry** — Sales/Management only. Every line's rate is computed server-side from the dealer's own price-tier (BRD C.1.4 — falls back to the flat Dealer price if that tier has no rate published for the item yet) + markup — never client-supplied.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `lines` | array | required | [{ item, qty }] |
| `markup_pct` | number | required |  |
| `customer_address` | string | required | BRD C.3.3 — a Billing Address already on file for `dealer` (`dealer_address_api.create_dealer_address`); rejected if missing or not actually linked to this dealer. |
| `shipping_address_name` | string | required | BRD C.3.3 — same rule, a Shipping Address on file for `dealer`. Differing from `customer_address` on the same quotation is a site delivery. |
| `freight` | number | default 0 |  |
| `validity_days` | int | default 7 |  |
| `inquiry` | string | optional | links back, and flips that Inquiry to "Quoted" |
| `channel` | string | optional | Retail / Bulk / Project. Left unset, auto-classifies (BRD C.4.3) from the dealer's `dealerType` or any line's qty vs. its item's Series bulk_qty_threshold. Passing one explicitly — including "Retail" — is the audit-locked manual override and always wins. |

**Response**

```json
(same shape as one list row)
```

> rejects any line whose item is outside the dealer's catalog (PermissionError) or not currently sellable (ValidationError)


#### POST `dms_erp.sales.quotation_api.add_quotation_line`

**Add line** — Cancels the current submission and resubmits an amended copy — every line's rate is rebuilt, not just the new one.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `quotation` | string | required |  |
| `item` | string | required |  |
| `qty` | number | required |  |

**Response**

```json
(same shape as one list row — note the "id" changes)
```

> the quotation's id changes on every edit, same as amending any other submitted ERPNext document — always use the id the response returns


#### POST `dms_erp.sales.quotation_api.remove_quotation_line`

**Remove line** — Rejects removing the last remaining line.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `quotation` | string | required |  |
| `item` | string | required |  |

**Response**

```json
(same shape as one list row, new id)
```


#### POST `dms_erp.sales.quotation_api.update_quotation_line_qty`

**Update line qty**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `quotation` | string | required |  |
| `item` | string | required |  |
| `qty` | number | required |  |

**Response**

```json
(same shape as one list row, new id)
```


#### POST `dms_erp.sales.quotation_api.update_quotation_status` · **PARTIAL**

**Update status** — Only "Lost" is settable directly, via ERPNext's native declare_enquiry_lost — every other status is a side effect of create/amend/convert_to_order.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `quotation` | string | required |  |
| `status` | string | required | must be "Lost" — anything else raises ValidationError |
| `lost_reasons` | string[] | optional |  |
| `detailed_reason` | string | optional |  |

**Response**

```json
(same shape as one list row, status "Lost")
```

> ⚠️ can only set Lost — not a general status setter


#### POST `dms_erp.sales.quotation_api.convert_to_order`

**Convert to order** — Reuses ERPNext's own Quotation→Sales Order mapper.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `quotation` | string | required |  |
| `expected_dispatch` | date | optional |  |

**Response**

```json
(Order shape — see Orders below)
```


---

## Orders

Native ERPNext Sales Order. Warehouse-fulfillment stages are layered on top via a custom field + stage-history log.

#### GET `dms_erp.sales.order_api.list_orders`

**List / search orders** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | optional |  |
| `stage` | string | optional | Confirmed | Picking | Ready to Dispatch | Dispatched | Delivered | Cancelled |
| `search` | string | optional | substring match on order number |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "SAL-ORD-2026-00033", "number": "SAL-ORD-2026-00033", "date": "2026-08-29",
    "dealerId": "CUST-0004", "sourceType": "Quotation", "sourceRef": "SQTN-2026-00011",
    "lines": [{ "itemCode": "PVT-6060", "qty": 60, "rate": 627 }],
    "total": 37620, "stage": "Confirmed", "expectedDispatch": "2026-09-05",
    "vehicle": null, "owner": "priya@pacific.example",
    "history": [
      { "stage": "Created", "at": "2026-08-29 10:14:02", "by": "priya@pacific.example", "note": "Converted from SQTN-2026-00011" },
      { "stage": "Confirmed", "at": "2026-08-29 10:14:02", "by": "priya@pacific.example", "note": null }
    ]
  }],
  "total": 58, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.sales.order_api.get_order`

**Get single order**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `order` | string | required |  |

**Response**

```json
(same shape as one list row — BRD C.3.3 adds customerAddress, shippingAddressName,
isSiteDelivery, the tri-state isInterstate, the tri-state ewayBillLikely, and
dropShipPurchaseOrders)
```


#### POST `dms_erp.sales.order_api.create_order`

**Create order directly from inquiry** — No markup — the Quotation-sourced path is convert_to_order instead. `inquiry` is required (there's no third, source-less way to create one). Every line's rate is computed server-side from the dealer's own price-tier (BRD C.1.4 — falls back to the flat Dealer price if that tier has no rate published for the item yet), same as create_quotation above — never client-supplied.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `lines` | array | required | [{ item, qty }] |
| `expected_dispatch` | date | required |  |
| `customer_address` | string | required | BRD C.3.3 — same rule as create_quotation above. The 3 self-service paths with no address picker (dealer-portal convert_to_order, WhatsApp order/quotation) resolve this automatically via `sales.utils.default_billing_shipping_for`; a staff caller must pass it explicitly. |
| `shipping_address_name` | string | required | BRD C.3.3 — same rule as create_quotation above. |
| `inquiry` | string | required |  |
| `channel` | string | optional | same auto-classification/manual-override rule as create_quotation above (BRD C.4.3) |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.sales.order_api.advance_order_stage`

**Advance stage** — Validated as a strict forward step (or a Cancel from anywhere but Delivered). Entering Picking auto-creates Pick Tasks.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `order` | string | required |  |
| `next_stage` | string | required |  |
| `note` | string | optional |  |

**Response**

```json
(same shape as one list row)
```

> total is server-computed (native grand_total) — every line's rate came from get_price_for_dealer at creation, never a client-supplied value


---

## Dealer Portal

BRD C.13 — the dealer-facing self-service portal. Every method here lives under `dms_erp.sales.dealer_portal_api.` — exactly the prefix `auth.middleware` confines a `DMS Dealer`-only session to. **None of these endpoints take a `dealer` parameter** — the caller's own dealer identity is always resolved server-side from the authenticated session (`frappe.session.user` → `User.custom_dealer` → `Customer`), never from anything client-supplied, so a dealer session can't ask for another dealer's data by passing a different id. Login is phone + OTP — see [Dealer-portal login](#dealer-portal-login-brd-c13) under Auth.

#### GET `dms_erp.sales.dealer_portal_api.get_catalog`

**Browse the catalog** — this dealer's own assigned-and-sellable items (same visibility rule as staff's Dealer Catalog), paginated.

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | matches item name |
| `category` | string | optional | Item Group |
| `limit` / `offset` | int | optional | default 20 / 0, max 100 |

**Response**

```json
{
  "items": [{
    "id": "PVT-6060", "code": "PVT-6060", "name": "...", "dealerCode": "MY-OWN-CODE",
    "price": 627, "topBatches": [{"batchNumber": "B-2026-014", "boxes": 340}],
    "stockQty": 900, "images": [], "...": "(same fields as Products / Item Master's get_product, minus dealerCodes)"
  }],
  "total": 42, "limit": 20, "offset": 0
}
```

> `dealerCode` is this dealer's own mapped code only — the full per-dealer `dealerCodes` list `get_product` returns to staff is stripped before this response leaves the server, so one dealer's session can never see another dealer's code for the same item.


#### GET `dms_erp.sales.dealer_portal_api.resolve_code`

**Search by code** — BRD C.13.1: works with either the dealer's own mapped code, or the company's own item code — tries the dealer's own mapping first (`resolve_dealer_code`), falls back to a direct item-code lookup (still gated by this dealer's own catalog visibility + current sellability).

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required |  |

**Response** — same shape as one `get_catalog` row, or `null` if the code doesn't resolve for this dealer.


#### GET `dms_erp.sales.dealer_portal_api.get_item`

**Item detail** — images, real-time stock, top-3 batches, price (BRD C.13.1). Throws `PermissionError` if the item isn't in this dealer's catalog.

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |

**Response** — same shape as one `get_catalog` row.


#### GET `dms_erp.sales.dealer_portal_api.suggest_alternatives`

**Recommended items** — BRD C.13.1's "see alternative/recommended items" when an item is out of stock. Same-Series items in this dealer's own catalog, ranked by on-hand stock (no dedicated recommendation engine exists elsewhere in this app either).

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required | the out-of-stock item |
| `limit` | int | optional | default 5, max 100 |

**Response** — array, same shape as `get_catalog` rows.


#### POST `dms_erp.sales.dealer_portal_api.raise_inquiry`

**Raise an enquiry / out-of-stock request** — BRD C.13.1. Always `source: "Web"`, always unassigned (staff triage picks it up) — same catalog-visibility and sellability gate as the staff `create_inquiry`.

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `qty` | float | required |  |
| `remarks` | string | optional |  |

**Response** — same shape as `Inquiries`' `create_inquiry`, including `duplicateOf` when a recent open duplicate exists.


#### POST `dms_erp.sales.dealer_portal_api.convert_to_order`

**Convert an in-stock enquiry straight to an order** — BRD C.13.1: the dealer enters their own PO number to tag/close it. Lines come from the inquiry itself (not caller-supplied), and only an inquiry this dealer actually owns and hasn't already been converted/rejected/closed can be converted.

| Param | Type | Required | Notes |
|---|---|---|---|
| `inquiry` | string | required | must belong to this dealer |
| `expected_dispatch` | date | required |  |
| `customer_po` | string | required | sets native `Sales Order.po_no` and `Inquiry.customer_po`; closes the inquiry |

**Response** — same shape as `Orders`' `create_order`.

> raises PermissionError if the inquiry belongs to another dealer; ValidationError if it's already Converted to Order / Rejected / Closed, or if `customer_po` is blank


#### GET `dms_erp.sales.dealer_portal_api.list_my_inquiries`

**My enquiries** — paginated, always scoped to this dealer regardless of any filter passed.

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional |  |
| `search` | string | optional |  |
| `limit` / `offset` | int | optional | default 20 / 0 |

**Response** — same shape as `Inquiries`' `list_inquiries`.

#### GET `dms_erp.sales.dealer_portal_api.get_my_inquiry`

Same shape as `get_inquiry`. Throws `PermissionError` for an inquiry that isn't this dealer's own.

#### GET `dms_erp.sales.dealer_portal_api.list_my_orders`

**My orders** — order/delivery status tracking (BRD C.13.1), paginated, always scoped to this dealer.

| Param | Type | Required | Notes |
|---|---|---|---|
| `stage` | string | optional |  |
| `limit` / `offset` | int | optional | default 20 / 0 |

**Response** — same shape as `Orders`' `list_orders`.

#### GET `dms_erp.sales.dealer_portal_api.get_my_order`

Same shape as `get_order`, with `reservation` replaced by `hold` (also on `list_my_orders`): `{holdUntil, daysLeft, reminder}`, or `null` for a draft, a closed order or one the supplier delivers. It is the short hold the dealer is nudged with (DMS Sales Settings: Hold Shown to Dealer, default 3 days), display only -- stock is really held for the Reservation Window. `reminder` is true once Dealer Reminder (Days Before Hold Ends) or fewer remain. Throws `PermissionError` for an order that isn't this dealer's own.

#### GET `dms_erp.sales.reservation.get_reservation_banner`

`order` -> the staff reservation timeline (`reservedUntil`, `daysLeft`, `reminderSentOn`, `flaggedOn`, `state`, `maxDays`, `reminderDay`) for Desk's Sales Order banner; `null` once the order is closed or still a draft.


#### GET `dms_erp.sales.dealer_portal_api.my_dues`

**Outstanding dues** (BRD C.13.1).

**Response**

```json
{ "outstanding": 0.0 }
```

> Real SQL against the native `Sales Invoice.outstanding_amount` — returns 0 today only because nothing in this app raises a Sales Invoice yet anywhere; starts returning real figures the moment invoicing exists, no code change needed here.


#### GET `dms_erp.sales.dealer_portal_api.my_profile`

**Dealer's own profile.**

**Response**

```json
{ "id": "CUST-0004", "name": "Om Tiles", "phone": "+919900011122", "classification": "Standard Dealer" }
```


---

## WhatsApp / Communications

System of record + webhook contract for a (not-yet-built) middleware layer that talks to the real WhatsApp Business API.

#### GET `dms_erp.comms.api.list_messages`

**Message log for a dealer** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "row-1", "dealerId": "CUST-0004", "direction": "Inbound", "text": "Stock available for PVT-6060?",
    "status": "Delivered", "relatedType": "Inquiry", "relatedRef": "INQ-2026-00042",
    "sentAt": "2026-08-29 09:40:00", "sentBy": null
  }],
  "total": 14, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.comms.api.last_message`

**Last message for a dealer**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |

**Response**

```json
(one message, or null)
```


#### GET `dms_erp.comms.api.unreplied_inbound_count`

**Unreplied-inbound count** — 0 or 1 — whether the most recent inbound message still has no outbound reply after it.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |

**Response**

```json
1
```


#### GET `dms_erp.comms.api.list_templates`

**List message templates**

**Params**

_No parameters._

**Response**

```json
[{ "id": "stock_available", "text": "Good news — {{item}} is back in stock." }]
```


#### POST `dms_erp.comms.api.send_message`

**Send message** — Sales/Management only. Free text or a filled template; links back to the triggering record.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | required |  |
| `text` | string | required |  |
| `related_type` | string | default "General" | e.g. Inquiry | Quotation | Order |
| `related_reference` | string | optional |  |

**Response**

```json
(same shape as one list_messages row, status "Sent")
```

> ⚠️ only inserts the log row — no real transport call yet, since the WhatsApp Business API integration is middleware-side per the BRD


#### POST `dms_erp.comms.api.mark_read`

**Mark read**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `message` | string | required |  |

**Response**

```json
(same shape, status "Read")
```


#### POST `dms_erp.comms.api.webhook_inbound_message` · `guest` (no Bearer token required)

**Webhook: inbound message** — Called by the middleware when a dealer sends a message. Secret-verified, not role-gated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `secret` | string | required |  |
| `dealer` | string | one of dealer/phone required | Customer id, if the caller already resolved it |
| `phone` | string | one of dealer/phone required | raw sender number; resolved to a dealer the same way as OTP login |
| `text` | string | required |  |
| `related_type` | string | default "General" |  |
| `related_reference` | string | optional |  |
| `sent_at` | datetime | optional |  |

**Response**

```json
(same shape as one list_messages row, direction "Inbound")
```

A `phone` that doesn't resolve to a known dealer returns `null` silently — no record, no error — since this webhook's WhatsApp number isn't exclusive to dms_erp.


#### POST `dms_erp.comms.api.webhook_status_update` · `guest` (no Bearer token required)

**Webhook: delivery status** — Real Sent → Delivered → Read / Failed progression from the transport layer.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `secret` | string | required |  |
| `message` | string | required |  |
| `status` | string | required |  |

**Response**

```json
(same shape, status updated)
```


---

## Warehouse — Bay Master

Bays are native ERPNext Warehouse records, nested under a physical warehouse (a "warehouse group"). No bespoke bay table. The physical-warehouse count isn't fixed — "Pacific Main — Morbi" and "Pacific Buffer — Wankaner" are just the initial seed (`warehouse/setup.py`'s `PHYSICAL_WAREHOUSES`); `create_warehouse_group` adds more at runtime.

#### GET `dms_erp.warehouse.bay_api.list_warehouse_groups`

**List / search bay groups (physical warehouses)** — for populating `create_bay`'s `parent_warehouse`. A group warehouse's real `name` isn't its clean display name — ERPNext autonames it with a company-abbreviation suffix (e.g. `"Pacific Main — Morbi - PI"`) — so this is the only place that raw id is exposed; `list_bays`/`get_bay_detail` resolve it back to the clean name on the way out, not in. No pagination — a physical-site directory stays small even as `create_warehouse_group` grows it past the original two, unlike the product/order lists.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | substring match on warehouse group name |

**Response**

```json
[
  { "id": "Pacific Buffer — Wankaner - PI", "name": "Pacific Buffer — Wankaner" },
  { "id": "Pacific Main — Morbi - PI", "name": "Pacific Main — Morbi" }
]
```


#### POST `dms_erp.warehouse.bay_api.create_warehouse_group`

**Create a bay group (physical warehouse)** — Warehouse/Management only. No `parent_warehouse` param — a group sits at the root, unlike a bay.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `name` | string | required | e.g. "Pacific Overflow — Rajkot" |

**Response**

```json
{ "id": "Pacific Overflow — Rajkot - PI", "name": "Pacific Overflow — Rajkot" }
```


#### GET `dms_erp.warehouse.bay_api.list_bays`

**List / search bays** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `search` | string | optional | substring match on bay code |
| `bay_type` | string | optional | exact match; main \| buffer \| damage \| insurance_claim \| display \| blocked |
| `status` | string | optional | exact match; active \| blocked \| reserved |
| `parent_warehouse` | string | optional | exact match on the raw, autonamed group `name` (as returned by `list_warehouse_groups`'s `id`), not the clean display name |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "Main Bay A-01 - PTC", "code": "A-01", "name": "Main Bay A-01",
    "warehouse": "Pacific Main — Morbi", "type": "main", "dimensions": "36x8",
    "capacityBoxes": 900, "suitableCategories": ["Vitrified"], "status": "active",
    "zone": "A", "row": "R1", "occupiedBoxes": 640, "occupancyPct": 71, "freeBoxes": 260
  }],
  "total": 48, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.warehouse.bay_api.get_bay_detail`

**Get single bay**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required | bay code, e.g. A-01 |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.warehouse.bay_api.create_bay`

**Create bay** — Warehouse/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required |  |
| `bay_type` | string | required | main | buffer | damage | insurance_claim | display | blocked |
| `parent_warehouse` | string | required |  |
| `zone` | string | required |  |
| `row` | string | required |  |
| `length_mm` | number | required | bay length along the row |
| `width_mm` | number | required | depth from the outer edge to the wall |
| `height_mm` | number | required | the bay's own height |
| `slot_gap_mm` | number | required | between slots only; 0 allowed |
| `back_margin_boxes` | int | required | upper stack's free boxes at the back; 0 allowed |
| `front_margin_boxes` | int | required | upper stack's free boxes at the front; 0 allowed |
| `top_clearance_mm` | number | required | extra height allowed above `height_mm` when counting levels (the bay's height + this, over the tile height); 0 allowed |
| `suitable_categories` | string[] | optional |  |
| `status` | string | default "active" | active | blocked | reserved |

All seven size fields are required; a missing or non-positive one is rejected with a validation error naming it. `dimensions` (the "40x6" ft label) and `capacityBoxes` are no longer accepted — both are derived from the sizes: slots along the length × (lower stack + upper stack), worked out for a 600 mm tile in a 1 inch box until the item carries a box thickness, so `capacityBoxes` is approximate (BRD C.6.3). Old `dimensions`/`capacity_boxes` arguments are ignored.

Buffer bays: `list_bays`/`get_bay_detail` return `isDoorBay`, `takesSmallLots`, `allowedPlacement` (`vertical`/`horizontal`/`both`), `linkedMainBays` (ids; `linkedMainBay` is the first), and on a main bay `nearestBuffers` (codes). `create_bay` takes `is_door_bay`, `takes_small_lots`, `allowed_placement`, `linked_main_bays` (ids or codes); `update_bay` takes `isDoorBay`, `takesSmallLots`, `allowedPlacement`, `linkedMainBays` (replaces the list) and still `linkedMainBay`. A bay whose code ends in A, or a door bay, is saved as a buffer bay if it was typed main. A buffer bay is offered a lot only when it is ticked Takes small lots, the lot is small, and the item's longest tile side is known and under 4 ft (DMS Warehouse Settings `buffer_max_tile_mm`, 1219.2 mm by default); `suggest_bays` takes the item for this. `stock_api.suggest_bays` also returns `smallLot`, `smallLotLimit`, `unplaced` and `split` (`[{bay, qty, reason}]`, the lot divided in put-away order). The bay bulk sheet has Door Bay, Takes Small Lots, Allowed Placement and Linked Main Bays columns.

`create_bay` with a blank `parent_warehouse` puts the bay in the building for its code's series (A, B: `Godown No 256/6 Kalkere`; C, D: `Godown No 256/7 Kalkere`) and refuses a series with none. The bay sheet's Parent Warehouse column works the same way.

`update_bay(code, patch, reason?)`: a `lengthMm`/`widthMm`/`heightMm` that differs from the saved one is not saved by a non-Management user. It raises a Pending `Bay Size Change` Approval Request (`reason` required) and returns `{approvalRequired: true, approval, bay}` where `bay` has the other changes of the patch already saved. For Management the size applies at once and an auto-approved request is logged. Approving the request saves the size and recomputes capacity. `preview_approval` for a Pending Bay Size Change returns `{kind: "bay_size", bay, before, after}` with the sizes and `capacityBoxes`.

Bay configuration: `GET dms_erp.warehouse.bay_config_api.list_bay_configs` returns `[{id, name, appliesTo (stand|buffer|wall|series rule), bayHeightMm, highestTileMm, matchByHeight, extraSupport, refuseFlatTiles, floorMaxPileMm, floorStackBoxes, sizes: [{widthMm, heightMm}], wallMaxBoxes, series, notes, baysChosen}]` (`wallMaxBoxes` and `series` are for a `wall` row: the boxes one wall bay holds, and the bay series that have one). A main bay carries `placement` (floor or stand, as resolved) and `placementChosen`; `create_bay` and `update_bay` take `placement` (empty: the series decides, C and D being floor). A floor bay needs only length and width. `create_bay_config` (POST: `floor_max_pile_mm`, `floor_stack_boxes` for a `floor` row, `name`, `applies_to`, `bay_height_mm`, `highest_tile_mm`, `match_by_height`, `extra_support`, `refuse_flat_tiles`, `sizes`, `notes`, `wall_max_boxes`, `series`), `update_bay_config` (POST: `config`, `patch` with the camelCase keys; `sizes` replaces the list) and `delete_bay_config` (POST/DELETE: `config`; refused while a bay has it chosen) need Warehouse or Management. A bay carries `wallBay` (an A or B main bay: `{id, code, capacityBoxes, occupiedBoxes, freeBoxes}` of its wall bay, or null) and `wallOf` (a wall bay: the code of its main bay); `create_bay` takes `wall_of` for a wall bay and `bay_api.create_wall_bays` (POST, Warehouse or Management) makes one for every A and B main bay without one. A bay carries `bayConfig` (the one in force) and `bayConfigChosen` (picked by hand, or null); `create_bay` takes `bay_config`, `update_bay` takes `bayConfig` (empty to go back to automatic). `suggest_bays` and `validate_allocation` apply it: a bay is not offered, and allocating to it is an error, when the item's tile size is not on its list or is taller than its highest tile. Free space for a new lot counts empty slots only (plus the unfilled end of the same item and batch's own slot): another batch or category never shares a slot, but a bay designated for another category is still suggested and `validate_allocation` takes an optional `batch`. A stand row with `refuseFlatTiles` also refuses a short tile (4 ft or less) that is not on its list, which a stand row otherwise takes without checking the list (default on the 10 ft 3 in row). A floor row (`appliesTo: floor`) also returns `floorMethod` (Interlocked|Flat), `interlockBelowMm`, `floorMaxPileMm`, `floorStackBoxes` and `floorSizeLimits` (one `300x600=20` per line: boxes in a tier for Interlocked, sizes kept flat with their own limit for Flat); `create_bay_config`/`update_bay_config` accept the same. `refuseFlatTiles` is no longer used.

**Response**

```json
(same shape as one list row; now also lengthMm, widthMm, heightMm, slotGapMm, backMarginBoxes, frontMarginBoxes, topClearanceMm — null on a bay created before they existed)
```


#### GET `dms_erp.warehouse.bay_api.list_bay_size_options`

**Dropdown options for the seven size fields** — every value already saved on a bay plus starting defaults (gap 100, margins 4 and 5, clearance 15), so a value saved once is offered on the next bay.

**Response**

```json
{ "lengthMm": [9753.6, 12192], "widthMm": [1828.8], "heightMm": [], "slotGapMm": [100], "backMarginBoxes": [4], "frontMarginBoxes": [5], "topClearanceMm": [15] }
```


#### POST `dms_erp.warehouse.bay_api.create_bay_grid`

**Create bay grid (bulk)** — Warehouse/Management only. Skips any code that already exists.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `prefix` | string | required | e.g. "A" |
| `count` | int | required |  |
| `start_at` | int | required |  |
| `bay_type, parent_warehouse, zone` | — | required | same as create_bay |
| `length_mm, width_mm, height_mm, slot_gap_mm, back_margin_boxes, front_margin_boxes, top_clearance_mm` | — | required | the same seven size fields as create_bay, applied to every bay in the grid |
| `categories` | string[] | optional |  |

**Response**

```json
{ "created": 12 }
```


#### POST `dms_erp.warehouse.bay_api.update_bay`

**Update bay** — Warehouse/Management only. Patch-style.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required |  |
| `patch` | object | required | keys: name, type, status, zone, row, warehouse, suitableCategories, linkedMainBay, and the size fields lengthMm, widthMm, heightMm, slotGapMm, backMarginBoxes, frontMarginBoxes, topClearanceMm. Changing any size re-validates all seven (a bay created before they existed must be given all seven) and recomputes `dimensions` and `capacityBoxes`; those two are ignored if sent. |

**Response**

```json
(same shape as one list row)
```


#### DELETE `dms_erp.warehouse.bay_api.delete_bay`

**Delete bay** — Warehouse/Management only. ERPNext itself refuses deletion if the bay has stock/ledger history.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required |  |

**Response**

```json
{ "success": true }
```


---

## Warehouse — Stock / Lots

A live aggregate over native Stock Ledger Entry, grouped by item+bay+batch — not a stored lot table.

#### GET `dms_erp.warehouse.batch_api.get_batch_details`

**Batch details** — Everything known about one batch: manufacturing/expiry date, supplier, weight per box (`weightSource` says whether it is the batch's own or the item's standard weight), boxes and total weight, `where` (per bay), `openPicks` (Pick Tasks not yet Picked that name the batch) and `recentDeliveries` (last 10 submitted Delivery Notes). Roles: DMS Warehouse, Purchase, Management, Sales, System Manager. A batch of a different item is refused.

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `batch` | string | required | the Batch name |


#### GET `dms_erp.warehouse.stock_api.list_stock`

**List lots**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `bay` | string | optional |  |
| `item` | string | optional |  |

**Response**

```json
[{
  "id": "Main Bay A-01 - PTC::PVT-6060::BATCH-2608-11", "bayId": "Main Bay A-01 - PTC",
  "itemCode": "PVT-6060", "productId": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600",
  "category": "Vitrified", "batchNumber": "BATCH-2608-11", "boxes": 640,
  "weightPerBoxKg": 32, "totalWeightKg": 20480,
  "storedAt": "2026-08-20", "damageType": null, "claimRef": null
}]
```

> damageType/claimRef are only ever non-null for a lot sitting in a damage or insurance-claim bay


#### GET `dms_erp.warehouse.stock_api.top_batches`

**Top-N batches by on-hand qty for an item** (BRD C.6.2) — aggregated across every bay a batch is split over. Dealer-facing view; also the source the future WhatsApp batch-combination reply will read from.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `n` | int | default 3 |  |

**Response**

```json
[
  { "batchNumber": "BATCH-2608-11", "itemCode": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600", "boxes": 640 },
  { "batchNumber": "BATCH-2607-04", "itemCode": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600", "boxes": 210 }
]
```


#### GET `dms_erp.warehouse.stock_api.suggest_bays`

**Suggest bays for an allocation** — Scored by category match, free capacity, and existing-mix compatibility.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `category` | string | required |  |
| `qty` | number | required |  |
| `kind` | string | default "normal" | normal | damage | claim — routes to main/buffer vs. damage/insurance_claim bay types |

**Response**

```json
{
  "main": [{ "bay": { "id": "...", "code": "A-01", "...": "full bay shape" },
    "free": 260, "pct": 71, "score": 85, "reason": "Full quantity fits" }],
  "buffer": []
}
```


#### GET `dms_erp.warehouse.stock_api.validate_allocation`

**Validate allocation** — Capacity/compatibility checks before committing.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `bay` | string | required | bay code |
| `qty` | number | required |  |
| `category` | string | required |  |

**Response**

```json
[{ "level": "warning", "message": "A-01 already holds Wall Tiles. Mixing categories in one bay." }]
```


#### GET `dms_erp.warehouse.allocation_api.list_allocations`

**List allocation slips** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `inward_truck` | string | optional |  |
| `status` | string | optional |  |
| `item` | string | optional |  |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{ "items": [(get_allocation shape)], "total": 5, "limit": 20, "offset": 0 }
```


#### GET `dms_erp.warehouse.allocation_api.get_allocation`

**Get allocation slip**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |

**Response**

```json
{
  "id": "BAS-2026-0007", "slipNumber": "BAS-2026-0007", "inwardTruck": "IWT-2026-0021",
  "purchaseOrder": "PUR-ORD-2026-00014", "itemCode": "PVT-6060", "batchNumber": "BATCH-2608-11",
  "totalQty": 640, "status": "Confirmed", "purchaseReceipt": "PREC-2026-00019",
  "allocations": [{ "bayId": "Main Bay A-01 - PTC", "bayCode": "A-01", "qty": 640, "confirmed": true }],
  "createdAt": "2026-08-20 14:02:11"
}
```


#### POST `dms_erp.warehouse.allocation_api.create_allocation`

**Create allocation** — Warehouse/Management only. One slip for one supplier's delivery, any number of items. Posts and submits one native Purchase Receipt (one row per item per bay) — that's the real stock-effecting event, not a bespoke ledger.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `items` | array | required for several items | `[{ item, truck_item?, batch_no?, total_qty?, weight_per_box_kg?, shortage_qty?, damaged_qty?, lines: [{ bay: bay code, qty }] }]`. With `inward_truck`, every truck item must be listed; an item may have no `lines` only when it is entered as short or damaged |
| `item`, `batch_no`, `total_qty`, `lines`, `weight_per_box_kg`, `shortage_qty`, `damaged_qty` | | the one-item form, used when `items` is not sent | `lines` must sum to `total_qty` |
| `inward_truck` | string | optional |  |
| `supplier` | string | optional, required if no inward_truck |  |
| `responsibility` | string | required for a shortage or damage | `Factory`, `Driver` or `Absorbed`; one claim covers all items |
| `supplier_invoice_no`, `supplier_invoice_date` | string | optional | kept on the receipt |

`weight_per_box_kg` is the Batch's actual weight (BRD C.1.3/C.6.1); it defaults to the Item's standard weight.

**Response**

```json
(same shape as get_allocation)
```


#### POST `dms_erp.warehouse.allocation_api.mark_allocation_printed`

**Mark printed**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |

**Response**

```json
(same shape as get_allocation, status "Printed")
```


#### GET `dms_erp.warehouse.allocation_api.get_allocation_qr_codes`

**Get QR codes for a slip** — One PNG per bay split, generated on demand (nothing stored). Each payload is the exact string Scan already parses.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |

**Response**

```json
[{ "bayId": "Main Bay A-01 - PTC", "bayCode": "A-01", "qty": 640,
  "payload": "PI-ITEM|PVT-6060|BATCH-2608-11|A-01", "qrCode": "data:image/png;base64,iVBORw0KG..." }]
```


#### GET `dms_erp.warehouse.allocation_api.get_box_sticker_data`

**Box/inward sticker data** (BRD C.6.4) — one row per bay split, everything the sticker layout needs on top of the same QR payload get_allocation_qr_codes already generates. Data layer only — the actual visual layout is rendered by `render_box_stickers_html` below. The dealer sample sticker (BRD C.10) is a separate layout gated on the Sample & Display Management module, which doesn't exist yet.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |

**Response**

```json
[{
  "bayId": "Main Bay A-01 - PTC", "bayCode": "A-01", "qty": 640,
  "payload": "PI-ITEM|PVT-6060|BATCH-2608-11|A-01", "qrCode": "data:image/png;base64,iVBORw0KG...",
  "itemCode": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600",
  "size": "600x600mm", "finish": "Glossy", "series": "Marbella",
  "batchNumber": "BATCH-2608-11", "dateOfManufacture": "2026-08-01",
  "piecesPerBox": 4, "weightPerBoxKg": 32,
  "purchaseReceipt": "MAT-PRE-2026-00042", "purchaseOrder": "PUR-ORD-2026-00019", "supplier": "Orient Ceramics"
}]
```


#### POST `dms_erp.warehouse.allocation_api.print_box_stickers`

**Per-box print run** (BRD C.6.4) — one sticker entry per physical box, not per bay split.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |
| `copies_per_box` | int | default 1 | e.g. 2 to reprint a damaged label without re-running the whole allocation |

**Response**

```json
{ "allocation": "BAY-ALLOC-2026-00042", "count": 640, "stickers": [(same shape as one get_box_sticker_data row, repeated per box)] }
```


#### GET/POST `dms_erp.warehouse.allocation_api.render_box_stickers_html`

**Printable sticker sheet** (BRD C.6.4) — `print_box_stickers`' data rendered as an actual HTML sheet, one `<div class="sticker">` per physical box, sized to a 4x2in label via `@page` CSS. Not a Desk Print Format (this app never redirects into `/app` — see hooks.py): the frontend opens the returned HTML in a new tab/window and hands off to the browser's own Print / Save-as-PDF. Label size/printer hardware stay a setup-time decision with Pacific, same as before.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |
| `copies_per_box` | int | default 1 | same as `print_box_stickers` |

**Response**

A JSON string (the usual `{"message": "..."}` envelope) containing the full HTML document.


#### POST `dms_erp.warehouse.allocation_api.confirm_putaway`

**Confirm put-away** — Floor confirmation only, after a scan — does not move stock again.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `allocation` | string | required |  |

**Response**

```json
(same shape as get_allocation, status "Placed")
```


---

## Warehouse — Transfers

Native Stock Entry (Material Transfer) — not a custom doctype.

#### GET `dms_erp.warehouse.transfer_api.list_transfers`

**List transfers** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "MAT-STE-2026-00081", "ref": "MAT-STE-2026-00081", "itemCode": "PVT-6060",
    "batchNumber": "BATCH-2608-11", "fromBayId": "Main Bay A-01 - PTC", "toBayId": "Damage Bay D-01 - PTC",
    "qty": 12, "transferType": "Damage→Insurance Claim", "reason": "Insurance Claim",
    "damageType": "Broken", "claimRef": null, "remarks": null,
    "transferredAt": "2026-08-29", "transferredBy": "raj@pacific.example"
  }],
  "total": 37, "limit": 20, "offset": 0
}
```


#### POST `dms_erp.warehouse.transfer_api.transfer_stock`

**Transfer stock between bays** — Warehouse/Management only. Native Stock Entry — capacity and available-qty are checked before posting.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `from_bay, to_bay` | string | required | bay codes |
| `item` | string | required |  |
| `batch_no` | string | required |  |
| `qty` | number | required |  |
| `transfer_type` | string | required | Main→Buffer | Buffer→Main | Main→Damage | Damage→Insurance Claim | Display→Main | Warehouse→Dealer Display |
| `reason` | string | required | Reallocation | Damage Identified | Insurance Claim | Display Setup | Consolidation | Other |
| `remarks` | string | optional |  |
| `damage_type` | string | optional | required in practice for a damage-related transfer |
| `claim_ref` | string | optional |  |

**Response**

```json
(same shape as one list row)
```


---

## Warehouse — Scan

One read-only lookup backing inward placement, transfer, picking, and bay-audit scan flows alike.

#### GET `dms_erp.warehouse.allocation_api.resolve_scan`

**Resolve scanned code** — Understands PI-BAY|/PI-ITEM|-prefixed codes plus bare bay/item/batch manual entry.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `code` | string | required |  |

**Response**

```json
{ "ok": true, "kind": "item",
  "lot": { "itemCode": "PVT-6060", "batchNumber": "BATCH-2608-11", "boxes": 640, "bayId": "Main Bay A-01 - PTC" },
  "message": "PVT-6060 · BATCH-2608-11 — 640 boxes in Main Bay A-01 - PTC" }
```

> kind is "bay", "item", or "unknown" (with ok:false and a human message) if nothing matches


---

## Warehouse — Unallocated Stock

Loose stock scanned into an ad-hoc, non-bay location (BRD C.6.6). A pure log entry — recording one does not touch Stock Ledger. It resolves either by allocating it to a real bay (the actual stock-effecting event, via the same allocation_api.create_allocation every other inbound lot goes through) or by consolidating it into existing stock elsewhere by hand (status/remarks only, no new stock movement).

#### GET `dms_erp.warehouse.unallocated_stock_api.list_unallocated_stock`

**List / search** — paginated. Doubles as the BRD's "unallocated-stock check/report".

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | default "Pending" | Pending / Allocated / Consolidated. Pass `null`/omit-then-clear for every entry regardless of status. |
| `search` | string | optional | substring match on the ad-hoc location text |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "a1b2c3d4e5", "item": "PVT-6060", "batchNumber": null, "qty": 5,
    "location": "Near loading dock, left corner", "status": "Pending",
    "scannedBy": "warehouse.staff@pacific.example", "scannedAt": "2026-09-18 10:02:00",
    "resolvedAllocation": null, "remarks": null
  }],
  "total": 3, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.warehouse.unallocated_stock_api.get_unallocated_stock_entry`

**Get single entry** — `entry` (string, required). Response: same shape as one row of list_unallocated_stock's "items".


#### POST `dms_erp.warehouse.unallocated_stock_api.record_unallocated_stock`

**Record loose stock** — Warehouse/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `qty` | number | required |  |
| `location` | string | required | ad-hoc, free-text description — not a real bay |
| `batch_no` | string | optional |  |

**Response**: same shape as one row of list_unallocated_stock's "items", status "Pending".


#### POST `dms_erp.warehouse.unallocated_stock_api.allocate_unallocated_stock`

**Allocate to a real bay** — Only a Pending entry can be allocated. Posts a real Bay Allocation/Purchase Receipt exactly as any other inbound lot would.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `entry` | string | required |  |
| `bay` | string | required | bay code |
| `supplier` | string | required |  |

**Response**: same shape as one row of list_unallocated_stock's "items", status "Allocated", `resolvedAllocation` set.


#### POST `dms_erp.warehouse.unallocated_stock_api.consolidate_unallocated_stock`

**Consolidate into existing stock** — Only a Pending entry can be consolidated. No new stock movement — records the warehouse's manual merge decision.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `entry` | string | required |  |
| `remarks` | string | required | what this was merged into |

**Response**: same shape as one row of list_unallocated_stock's "items", status "Consolidated".


---

## Inward

Gate/LR/ETA tracking — the actual stock effect happens later, at allocation.

> ⚠️ "Mark allocated" isn't a standalone endpoint — it's a side effect of Stock/Lots' create_allocation (sets allocationSlip + batchNumber on the truck automatically)
> ✕ no shortage/claim capture or supplier invoice reference on receipt — confirmed not modeled anywhere in Inward Truck or the Purchase Receipt it posts

#### GET `dms_erp.warehouse.inward_api.list_trucks`

**List trucks** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "IWT-2026-0021", "lr": "LR-88213", "supplier": "Orient Ceramics", "vehicle": "GJ-05-XX-1234",
    "eta": "2026-08-20", "boxes": 640, "status": "Put-away", "item": "PVT-6060", "batchNumber": "BATCH-2608-11",
    "poReference": null, "poId": "PUR-ORD-2026-00014", "poLineId": "row-9", "allocationSlip": "BAS-2026-0007"
  }],
  "total": 22, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.warehouse.inward_api.get_truck`

**One inward truck** — Param `truck` (required). Same shape as one list row, for the truck's own screen.


#### POST `dms_erp.warehouse.inward_api.add_truck`

**Create inward truck** — Warehouse/Purchase/Management. One truck holds one supplier's goods: several items and several purchase orders are fine, another supplier needs its own entry. PO link is optional.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `supplier` | string | required |  |
| `items` | array | required for several items | `[{ item, boxes, batch_no?, purchase_order?, purchase_order_item? }]` |
| `item`, `boxes`, `batch_no`, `purchase_order`, `purchase_order_item` | | the one-item form, used when `items` is not sent |  |
| `lr_number` | string | optional, auto-generated if omitted |  |
| `vehicle_type`, `vehicle_number` | string | optional |  |
| `eta` | date | optional |  |
| `po_reference` | string | optional | free-text, when there's no real PO link |

Trucks are returned with `boxes` (total) and `items[]` (`id`, `item`, `boxes`, `batchNumber`, `poId`, `poLineId`, weights). The older top-level `item`, `batchNumber`, `poId`, `poLineId` are filled only when the truck has one item, otherwise `null`. Allocations follow the same rule: `items[]` per item, each bay line in `allocations[]` carries `itemCode` and `batchNumber`. `update_truck_batch(truck, batch_no, row)` needs `row` (the item's `id`) when there is more than one item. `update_truck_details(truck, lr_number?, vehicle_number?, eta?)` enters these after the truck is logged: an argument left out keeps its value, a blank vehicle or ETA clears it, a blank LR is refused.

**Response**

```json
(same shape as one list row, status "Scheduled")
```


#### POST `dms_erp.warehouse.inward_api.advance_truck`

**Advance status** — Scheduled → At Gate → Unloading → Put-away.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `truck` | string | required |  |
| `next_status` | string | required |  |

**Response**

```json
(same shape as one list row)
```


---

## Picking

Custom Pick Task doctype — one row per order line, finer-grained than ERPNext's native Pick List.

> ⚠️ "Available lots for a product" maps to Stock/Lots' list_stock(item=...) — the general warehouse stock endpoint, not something picking-specific

#### GET `dms_erp.sales.picking_api.list_pick_tasks`

**List pick tasks** — Created automatically when an order enters the Picking stage. Paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `order` | string | optional |  |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "PT-2026-00061", "orderNumber": "SAL-ORD-2026-00033", "itemCode": "PVT-6060",
    "batchNumber": null, "qty": 60, "allocated": 0, "suggestedBayId": "Main Bay A-01 - PTC",
    "picker": null, "status": "Pending"
  }],
  "total": 9, "limit": 20, "offset": 0
}
```


#### POST `dms_erp.sales.picking_api.patch_task`

**Patch task** — Warehouse/Management only. Patch-style.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `task` | string | required |  |
| `patch` | object | required | keys: picker, status, allocated, batchNumber, suggestedBayId, scanned (only read together with `status: "Picked"`; whether the box was scanned) |

**Response**

```json
(same shape as one list row)
```

Refused with a validation error: `allocated` below 0 or above the task's `qty`, and a task left `Picked` with nothing allocated (allocate first, or use `auto_allocate`). Row shape now also carries `scanned` (false = confirmed by hand).

> ⚠️ the server cannot check a scan itself — `scanned` is the floor screen's own report, kept so a hand-confirmed pick is visible afterwards; a pick is not refused for lacking a scan (staff without a working scanner must not be stuck)


#### POST `dms_erp.sales.picking_api.auto_allocate`

**Auto-allocate** — Fills allocated up to available stock; status becomes Allocated if any qty was assigned.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `task` | string | required |  |

**Response**

```json
(same shape as one list row)
```


---

## Purchase Orders

Native ERPNext Purchase Order, submitted immediately ("Raise PO" is one action).

#### GET `dms_erp.purchase.po_api.list_purchase_orders`

**List purchase orders** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "PUR-ORD-2026-00014", "number": "PUR-ORD-2026-00014", "date": "2026-08-10",
    "supplier": "Orient Ceramics", "expectedReadyDate": "2026-08-20", "remarks": null,
    "sourceInquiry": null,
    "lines": [{ "id": "row-9", "itemCode": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600",
      "orderedQty": 640, "readyQty": 640, "receivedQty": 640 }]
  }],
  "total": 18, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.purchase.po_api.get_purchase_order`

**Get single PO**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `po` | string | required |  |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.purchase.po_api.create_purchase_order`

**Create purchase order** — Purchase/Management only.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | required |  |
| `ordered_qty` | number | required |  |
| `supplier` | string | required |  |
| `expected_ready_date` | date | required |  |
| `remarks` | string | optional |  |
| `source_inquiry` | string | optional | set when raised via Inquiries' convert_to_purchase_requirement |
| `drop_ship_sales_order` | string | optional | BRD C.3.3 — a submitted Sales Order (with both addresses set) this PO ships straight to, bypassing this app's own warehouse. Snapshots that order's addresses onto the PO; the PO is then excluded from reorder/pickup-availability math and can't be booked onto a Pickup Run, Route Plan or Inward Truck. |

**Response**

```json
(same shape as one list row — BRD C.3.3 adds dropShipSalesOrder,
customerBillingAddress, customerShippingAddress)
```


#### POST `dms_erp.purchase.po_api.set_line_ready`

**Set line ready qty** — Supplier-confirmed readiness — clamped to [0, orderedQty].

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `po` | string | required |  |
| `line` | string | required |  |
| `ready_qty` | number | required |  |

**Response**

```json
(one line row)
```


#### GET `dms_erp.purchase.po_api.line_progress`

**Line progress**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `line` | string | required |  |

**Response**

```json
{ "plannedQty": 640, "receivedQty": 640, "remainingToPlan": 0, "status": "Fully planned" }
```

> ⚠️ status derives from plannedQty (booked inward trucks) vs. ready vs. received — ordered/ready qty themselves come from the PO's own line list, not repeated here


---

## Pickup Run

Capacity-aware planning layer in front of supplier-ready PO lines — groups them onto one truck per supplier, checked against a Vehicle Type's box capacity before booking.

#### GET `dms_erp.purchase.pickup_run_api.list_vehicle_types`

**List vehicle types** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{ "id": "VEH-TYPE-0001", "name": "Big Truck", "capacityBoxes": 900 }],
  "total": 4, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.purchase.pickup_run_api.list_pickup_runs`

**List pickup runs** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `supplier` | string | optional |  |
| `status` | string | optional | Draft \| Dispatched \| Completed \| Cancelled |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "PICKUP-RUN-2026-0004", "supplier": "Orient Ceramics", "vehicleType": "VEH-TYPE-0001",
    "vehicleNumber": "GJ-05-XX-9999", "scheduledDate": null, "status": "Draft", "totalBoxes": 200,
    "lines": [{ "purchaseOrder": "PUR-ORD-2026-00014", "purchaseOrderItem": "row-9", "item": "PVT-6060", "qty": 200 }]
  }],
  "total": 6, "limit": 20, "offset": 0
}
```


---

## Route Plan

BRD C.5 — multi-stop, multi-supplier pickup route planning across the Morbi→Bengaluru corridor, distinct from Pickup Run above (which stays as-is for a simple single-supplier booking). Links to the real `Transporter`/`Transporter Vehicle` fleet (tonnage + mode), not Pickup Run's box-capacity `Vehicle Type`. Stop sequencing/leg distance/time come from `dms_erp.purchase.routing_client` (Google Maps Routes API) — see the root `README.md` for the `dms_erp_google_maps_api_key` site_config requirement, and `DMS Purchase Settings.route_origin_latitude/longitude` for the fixed depot origin every leg is measured from. `routePolyline` is Google's encoded-polyline string for the real road path (opaque here — decoding it is the frontend's job, so the map can draw the actual route instead of a straight line between stops); null until `optimize_route`/`resequence_route_stops` has run at least once. Not yet built: live GPS tracking / per-stop arrival-dwell-departure capture (BRD C.5.1), any `approvals` gating, and container-vs-truck auto-selection (staff picks at creation time).

#### GET `dms_erp.purchase.route_plan_api.list_route_plans`

**List route plans** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional | Draft \| Dispatched \| Completed \| Cancelled |
| `search` | string | optional | substring match on the Route Plan's own name |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "RTP-2026-0003", "transporter": "Orient Transport Co", "transporterVehicle": "row-7",
    "vehicleKind": "Truck", "scheduledDate": null, "status": "Draft",
    "totalDistanceKm": 0, "totalDurationMinutes": 0, "totalWeightKg": 600,
    "routePolyline": null,
    "stops": [
      { "id": "row-a1", "sequenceNo": 1, "supplier": "Orient Ceramics", "latitude": 22.8181, "longitude": 70.8328, "legDistanceKm": null, "legDurationMinutes": null },
      { "id": "row-a2", "sequenceNo": 2, "supplier": "Moonstone Tiles", "latitude": 22.4707, "longitude": 70.0577, "legDistanceKm": null, "legDurationMinutes": null }
    ],
    "lines": [
      { "supplier": "Orient Ceramics", "purchaseOrder": "PUR-ORD-2026-00014", "purchaseOrderItem": "row-9", "item": "PVT-6060", "qty": 10, "weightPerBoxKg": 20, "totalWeightKg": 200 }
    ]
  }],
  "total": 3, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.purchase.route_plan_api.get_route_plan`

**Get single route plan** — same response shape as one row of `list_route_plans`.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `route_plan` | string | required | |


#### POST `dms_erp.purchase.route_plan_api.create_route_plan`

**Create a route plan** — Purchase/Warehouse/Management only. Needs at least one stop and one line; each line's Purchase Order Item must belong to a supplier that has a stop on this plan — rejected otherwise.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `transporter` | string | required | a `Transporter` id |
| `transporter_vehicle` | string | required | a `Transporter Vehicle` row name (not a Link — see Pricing/Dealer docs above for the same row-name convention) |
| `stops` | array of `{supplier}` | required | one per supplier; each Supplier needs `custom_latitude`/`custom_longitude` already set (purchase.supplier_api) |
| `lines` | array of `{purchase_order_item, qty}` | required | same shape as Pickup Run's `lines` |
| `scheduled_date` | date | optional | |

**Response**: same shape as one row of `list_route_plans`.


#### POST `dms_erp.purchase.route_plan_api.add_route_plan_stop`

**Add a stop to a Draft plan.**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `route_plan` | string | required | |
| `supplier` | string | required | rejected if this supplier already has a stop on the plan |


#### POST `dms_erp.purchase.route_plan_api.add_route_plan_line`

**Add a line to a Draft plan** — same ready-qty check `create_route_plan` runs, netting against every other Draft Pickup Run *and* Draft Route Plan reservation for that PO line.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `route_plan` | string | required | |
| `purchase_order_item` | string | required | |
| `qty` | int | required | boxes |


#### POST `dms_erp.purchase.route_plan_api.optimize_route`

**Let Google choose the stop order** for a Draft plan's current stops (Routes API `optimizeWaypointOrder`), overwriting every stop's `sequenceNo`/`legDistanceKm`/`legDurationMinutes`, the plan's `totalDistanceKm`/`totalDurationMinutes`, and `routePolyline` (the real road path, replacing whatever was there before). Raises on any Maps-API failure (missing key, network error, no route found) rather than returning a degraded result — this is a synchronous staff action with no safe default to fall back to.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `route_plan` | string | required | must be Draft |

**Response**: same shape as one row of `list_route_plans`, with stops reordered and legs/totals filled in.


#### POST `dms_erp.purchase.route_plan_api.resequence_route_stops`

**Manually reorder stops** after `optimize_route` — recomputes legs and `routePolyline` for the now-fixed order (the Directions API, not re-optimized) so totals and the drawn route never go stale after a hand edit.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `route_plan` | string | required | must be Draft |
| `stop_order` | array of string | required | every existing stop's `id`, in the staff-chosen order — must list each stop exactly once |

**Response**: same shape as `optimize_route`'s. Note: resequencing rebuilds the stops child table, so every stop's `id` changes again on this call — don't hold onto a stop `id` across an optimize/resequence pair.


#### POST `dms_erp.purchase.route_plan_api.advance_route_plan_status`

**Advance a route plan's status** — Purchase/Warehouse/Management only. `Draft → Dispatched | Cancelled`, `Dispatched → Completed`. On `Dispatched`: re-validates every line's ready qty (something may have moved since Draft), creates one `Inward Truck` per line (tagged with this plan's id, same flow Pickup Run's dispatch already uses), and — if the plan's total weight exceeds the chosen vehicle's `capacity_tonnes` — returns an `overloadWarning` string rather than blocking (BRD asks for an overload *warning*, not prevention).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `route_plan` | string | required | |
| `next_status` | string | required | |

**Response**: same shape as one row of `list_route_plans`, plus `overloadWarning` (string, only present when over capacity). A Draft plan over capacity carries `overloadWarning` in every response, not only this one.


---

## Purchase Requirements / Reorder Planning

Fully real formula as of Phase 10+13: current stock, missed demand, pending inquiries, retail sales velocity, and open-PO coverage.

> `suggestedQty` rounds to the nearest **5** boxes (BRD C.4.1/C.4.2, not 10), then is raised up to the item's `custom_moq` (falling back to `DMS Purchase Settings.default_moq` when the item has none set) — never applied to an already-zero suggestion. A daily scheduled job (`dms_erp.purchase.reorder_api.notify_reorder_review`) sends a Notification Log entry to every enabled DMS Purchase/DMS Management user whenever at least one item has a positive `suggestedQty`.

#### GET `dms_erp.purchase.reorder_api.reorder_suggestions`

**Reorder suggestions** — Retail/sub-dealer channel only, urgency-ranked (Critical → High → Watch → Healthy).

**Params**

_No parameters._

**Response**

```json
[{
  "productId": "PVT-6060", "currentStock": 40, "missedDemandQty": 15, "pendingInquiryQty": 30,
  "recentRetailSalesQty": 180, "openPurchaseOrderQty": 0, "openPurchaseOrders": [],
  "suggestedQty": 130, "urgency": "High",
  "reasons": ["15 boxes of missed/constrained retail demand", "30 boxes in open retail inquiries",
    "~21 boxes of expected demand across a 21-day lead time (180 boxes sold in the last 180 days)",
    "Below 100-box safety stock"],
  "nonReorderable": false
}]
```

> ⚠️ Factory Discontinued / Display Removal Pending / Pulled Back items still appear in this array (suggestedQty 0, nonReorderable true) rather than being filtered out entirely
> openPurchaseOrderQty already nets out of suggestedQty, so an item fully covered by an open PO naturally drops to 0 without a separate "covered" flag
> A non-reorderable item with missed demand gets a `"<label> — demand exists but not reorderable"` reason — `<label>` is the item's BRD C.10.5 display label (`catalog.utils.status_label`, white-labeled per `DMS Catalog Settings`), not its raw internal status value


#### POST `dms_erp.sales.inquiry_api.convert_to_purchase_requirement` · **PARTIAL**

**Raise PO from a suggestion** — There's no suggestion-id to post against (a suggestion is a live per-item computation, not a stored row) — this converts a specific driving Inquiry into a real, linked PO instead.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `inquiry` | string | required | must be Open, Out of Stock, or Pre-order Required |
| `supplier` | string | required |  |
| `expected_ready_date` | date | required |  |
| `ordered_qty` | number | optional, defaults to the inquiry's qty |  |
| `remarks` | string | optional |  |

**Response**

```json
(Purchase Order shape — see Purchase Orders above)
```

> ⚠️ flips the source Inquiry to "Mapped to PO". For a suggestion with no single driving Inquiry, call Purchase Orders' generic create_purchase_order directly with the item/suggestedQty instead.


---

## Damage & Insurance Claims

One claim per Damage→Insurance Claim Stock Entry for `claimType` Insurance/Transit; a Shortage claim (BRD C.8.3, identified at receipt) has no Stock Entry at all and carries `supplier` directly instead. Settlement GL posting is fully config-gated — see the accounting box below.

> ⚠️ **BRD C.8.2's year-end (31 Mar removal / 1 Apr reinstatement) journal cycle is not automated.** This app has never posted to the GL at *filing* time (only at settlement), so there's no open receivable balance in the books yet for such a job to reverse — building one now would post a journal against a balance that doesn't exist. `claims_pending_year_end_reconciliation` below is the honest, read-only stand-in until a filing-time GL posting decision is made with Pacific/the accountant.

> **DMS Accounting Settings (Single doctype)**
> post_accounting_entries (Check, default unchecked), default_company, default_bank_account, insurance_claim_receivable_account, insurance_settlement_variance_account (nullable — only needed if a settlement's amount differs from the claimed amount), unloading_expense_account. While the flag is off, update_claim_status is a pure status/amount write. When it's on, the accounts a settlement needs are verified first — a missing one raises ValidationError naming exactly what's missing, never a guessed account — then a Journal Entry posts (debit bank for what was received, credit the receivable account for the full claimed amount, route any delta through the variance account) and links back via the new settlementJournalEntry field.

#### GET `dms_erp.finance.claims_api.list_claims`

**List claims** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional | Filed | Approved | Settled | Rejected |
| `claim_type` | string | optional | Insurance | Transit | Shortage |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "CLM-2026-0009", "claimRef": "CLM-2026-0009", "claimType": "Insurance", "supplier": "Orient Ceramics",
    "stockEntry": "MAT-STE-2026-00081", "itemCode": "PVT-6060", "batchNumber": "BATCH-2608-11", "qty": 12,
    "insurer": "HDFC Ergo", "claimAmount": 25600, "approvedAmount": null, "status": "Filed",
    "filedAt": "2026-08-29", "filedBy": "raj@pacific.example",
    "settlementMode": null, "settledAmount": null, "settledAt": null, "settlementJournalEntry": null,
    "netLoss": null, "responsibility": null, "remarks": "Transit damage"
  }],
  "total": 11, "limit": 20, "offset": 0
}
```

> `supplier` is derived from the originating Bay Allocation for an Insurance/Transit claim (traced by item+batch — Stock Entry itself carries no supplier field); required directly when there's no stock_entry (a Shortage claim). `netLoss` (claimAmount − settledAmount) is only computed once status is "Settled".


#### GET `dms_erp.finance.claims_api.get_claim`

**Get single claim**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `claim` | string | required |  |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.finance.claims_api.file_claim`

**File claim** — Warehouse/Management only. `claim_type` Insurance/Transit needs `stock_entry` (a Damage→Insurance Claim transfer, one claim per transfer, writes back to that transfer's claimRef); `Shortage` (BRD C.8.3) has no stock_entry and needs `supplier` passed directly instead.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `claim_amount` | number | required |  |
| `claim_type` | string | default "Insurance" | Insurance / Transit / Shortage |
| `stock_entry` | string | optional | required in practice for Insurance/Transit (must be a Damage→Insurance Claim transfer) |
| `supplier` | string | optional | required when no stock_entry is given |
| `insurer` | string | optional |  |
| `remarks` | string | optional |  |

**Response**

```json
(same shape as one list row)
```


#### POST `dms_erp.finance.claims_api.update_claim_status`

**Update status (incl. Settle)** — Filed → Approved → Settled / Rejected. Status/amount always update; GL posting is additive and config-gated (see box above).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `claim` | string | required |  |
| `status` | string | required |  |
| `settled_amount` | number | optional, defaults to claimAmount when status="Settled" |  |
| `approved_amount` | number | optional |  |
| `settlement_mode` | string | optional | Insurance / Vendor Credit Note / Partial Settlement / Non-Settlement (Write-off) — only meaningful when status="Settled" |
| `responsibility` | string | optional | Factory / Driver / Absorbed — BRD C.8.3, Shortage claims |

**Response**

```json
(same shape as one list row, with settlementJournalEntry set only if DMS Accounting Settings has posting on)
```


#### GET `dms_erp.finance.claims_api.accumulated_claims_by_supplier`

**Accumulated open claims, grouped by supplier** (BRD C.8) — "small values are accumulated — always grouped by supplier/company — before a claim voucher is raised." Sums Filed/Approved claims; filing/approval itself is unaffected, still per-claim.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `claim_type` | string | optional | Insurance / Transit / Shortage |

**Response**

```json
[{ "supplier": "Orient Ceramics", "claimCount": 3, "totalClaimed": 4200 }]
```


#### GET `dms_erp.finance.claims_api.claims_pending_year_end_reconciliation`

**Claims still open as of a date** — the read-only stand-in for BRD C.8.2's not-yet-automated year-end journal cycle (see the warning box above).

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `as_of` | date | optional, default today |  |

**Response**

```json
[(same shape as one list row from list_claims, every entry still Filed or Approved)]
```


#### GET `dms_erp.finance.claims_api.claim_summary`

**Claim summary**

**Params**

_No parameters._

**Response**

```json
{ "receivable": 25600, "settled": 22400, "rejected": 1 }
```


---

## Unloading Payment

One voucher per Inward Truck. Same accounting-settings pattern as Claims.

> **Same DMS Accounting Settings doctype — not a separate settings object**
> mark_paid always updates status/paidBy/paidAt regardless of the flag. When posting is on and unloading_expense_account + default_bank_account are configured, it additionally posts a Payment Entry (Internal Transfer — there's no real ERPNext Party for a labour contractor): debit the expense account, credit the bank account, linked back via the new paymentEntry field.

#### GET `dms_erp.finance.unloading_api.list_charges`

**List charges** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional | Pending | Paid |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "UNL-2026-0018", "voucherNumber": "UNL-2026-0018", "truckId": "IWT-2026-0021", "lr": "LR-88213",
    "contractor": "Morbi Labour Contractors", "boxes": 640, "ratePerBox": 6, "chargeAmount": 3840,
    "paymentMode": "Cash", "status": "Pending", "recordedAt": "2026-08-20", "recordedBy": "raj@pacific.example",
    "paidBy": null, "paidAt": null, "paymentEntry": null, "remarks": null
  }],
  "total": 15, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.finance.unloading_api.get_charge_for_truck`

**Get charge for a truck** — Returns null if none recorded yet.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `inward_truck` | string | required |  |

**Response**

```json
(same shape as one list row, or null)
```


#### POST `dms_erp.finance.unloading_api.record_charge`

**Record charge** — Warehouse/Management only. One per truck; boxes/amount derive from the linked truck, never re-entered.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `inward_truck` | string | required |  |
| `contractor` | string | required |  |
| `rate_per_box` | number | required |  |
| `payment_mode` | string | required | Cash | Bank Transfer | UPI | Cheque |
| `remarks` | string | optional |  |

**Response**

```json
(same shape as one list row, status "Pending")
```


#### POST `dms_erp.finance.unloading_api.mark_paid`

**Mark paid**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `charge` | string | required |  |

**Response**

```json
(same shape as one list row, status "Paid", paidBy/paidAt stamped from the caller/now)
```

> ⚠️ always stamps paidBy as the calling user and paidAt as today — no caller-supplied override for either


---

## Labour Attendance & Payment

Beyond consignment-linked Unloading Charge above: labourers tracked directly (BRD C.9.2) — a running attendance+dues record per labourer over a period, not per-truck. `amountDue` is always computed (dailyRate × Present days), never hand-entered. GL posting on `record_payment` is optional and config-gated, same DMS Accounting Settings box as Damage & Insurance Claims (reuses `unloading_expense_account` rather than adding a second configurable account for what the BRD itself groups with unloading as "labour/vendor" charges).

#### GET `dms_erp.finance.labour_api.list_labour_records`

**List / search** — paginated.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional | Pending / Partially Paid / Paid |
| `search` | string | optional | substring match on labourer name |
| `limit` | int | optional, default 20, max 100 | page size |
| `offset` | int | optional, default 0 | rows to skip |

**Response**

```json
{
  "items": [{
    "id": "LAB-2026-0004", "labourerName": "Ramesh Bhai", "contractor": "Morbi Labour Contractors",
    "dailyRate": 500, "periodStart": "2026-09-01", "periodEnd": "2026-09-15", "status": "Partially Paid",
    "attendance": [
      { "date": "2026-09-01", "present": true, "workDone": "Unloading", "linkedUnloadingVoucher": "UNL-2026-0001" },
      { "date": "2026-09-02", "present": true, "workDone": "Movement", "linkedUnloadingVoucher": null }
    ],
    "amountDue": 1000, "amountPaid": 400, "paymentMode": "Cash", "paymentReference": null,
    "paidBy": "warehouse.staff@pacific.example", "paidAt": "2026-09-16", "paymentEntry": null, "remarks": null
  }],
  "total": 6, "limit": 20, "offset": 0
}
```


#### GET `dms_erp.finance.labour_api.get_labour_record`

**Get single record** — `record` (string, required). Response: same shape as one row of list_labour_records' "items".


#### POST `dms_erp.finance.labour_api.create_labour_record`

**Create record** — Warehouse/Management only. Starts with an empty attendance table, amountDue 0.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `labourer_name` | string | required |  |
| `daily_rate` | number | required |  |
| `contractor` | string | optional |  |
| `period_start, period_end` | date | optional |  |

**Response**: same shape as one row of list_labour_records' "items".


#### POST `dms_erp.finance.labour_api.add_attendance_day`

**Add an attendance day** — One line per date and `shift` (`Day` default, or `Night`). Recomputes amountDue from every Present day in the table.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `record` | string | required |  |
| `date` | date | required |  |
| `present` | bool | default true |  |
| `work_done` | string | optional | e.g. "Unloading", "Movement" |
| `linked_unloading_voucher` | string | optional | BRD C.9.2 — links this day's work back to the Unloading Charge it was part of, when consignment-related |

**Response**: same shape as one row of list_labour_records' "items".


#### POST `dms_erp.finance.labour_api.record_payment`

**Record a payment** — Can be called more than once; amountPaid accumulates. Status becomes Partially Paid or Paid depending on amountPaid vs. amountDue.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `record` | string | required |  |
| `amount_paid` | number | required | this payment's amount, added to any prior amountPaid |
| `payment_mode` | string | required | Cash / Bank Transfer / UPI / Cheque |
| `payment_reference` | string | optional |  |

**Response**

```json
(same shape as one list row; paymentEntry set only if DMS Accounting Settings has posting on — and only holds the most recent payment's posting, same single-voucher simplification Unloading Charge already makes)
```


---

## Dashboard

Pure read/aggregation over every other module — no doctype, nothing stored, nothing static.

#### GET `dms_erp.dashboard.api.get_dashboard`

**Role-agnostic entry point** — resolves every DMS role the caller holds (the same list, in the same highest-privilege-first order, as `auth.api.login`'s `user.app_roles`) and returns one **ERPNext-native** `Dashboard` doc's widgets per role, so the frontend never has to know which of `sales_dashboard`/`purchase_dashboard`/`warehouse_dashboard`/`management_dashboard` to call, and an admin can add/remove/reorder a KPI card or chart from the desk UI with no code change or deploy. A user holding only one DMS role gets back a single-entry list — there's one response shape for every caller. A System Manager-only account (no `DMS *` role — the admin escape hatch documented in `auth/api.py`) resolves to a single `"management"` entry.

**Setup required**: a System Manager creates one `Dashboard` doc per role in the desk UI (Dashboard List → New), named after that role's own DMS Role doc:

| Role | Dashboard doc name |
|---|---|
| sales | `DMS Sales` |
| purchase | `DMS Purchase` |
| warehouse | `DMS Warehouse` |
| management | `DMS Management` |

...then adds `Number Card`/`Dashboard Chart` widgets to it the normal ERPNext way. Until that Dashboard doc exists, `get_dashboard` returns an empty `widgets` list for that entry rather than erroring — this endpoint ships ahead of that configuration being done.

**Params**

_No parameters._

**Response**

```json
{
  "dashboards": [
    {
      "role": "management",
      "widgets": [
        { "type": "number_card", "name": "Total Sales MTD", "label": "Total Sales MTD", "value": 4820000, "color": "#29CD42", "trend": null }
      ]
    },
    {
      "role": "sales",
      "widgets": [
        { "type": "number_card", "name": "Today's Inquiries", "label": "Today's Inquiries", "value": 7, "color": "#29CD42", "trend": null },
        { "type": "chart", "name": "Inquiry Trend", "label": "Inquiry Trend", "chart_type": "line", "color": "#7C4DFF",
          "labels": ["24-07-2026", "25-07-2026"], "datasets": [{ "name": "Inquiry Trend", "values": [12, 18] }] }
      ]
    }
  ]
}
```

`dashboards` has one entry per DMS role the caller holds, highest-privilege first (Management, Purchase, Warehouse, Sales) — a single-role user still gets a one-entry array, so there's exactly one response shape to handle. Each widget's `type` is either `"number_card"` (with `value`, optional `trend` percentage) or `"chart"` (with `chart_type`: `line`/`bar`/`percentage`/`pie`/`donut`/`heatmap`, and either `labels`+`datasets`, or for heatmap charts `labels: []`+`dataPoints`). Widgets are permission-filtered individually by Frappe's own `Dashboard.get_permitted_cards`/`get_permitted_charts` — one scoped to a doctype/report the caller can't read is silently omitted, not surfaced as an error. The four `sales_dashboard`/`purchase_dashboard`/`warehouse_dashboard`/`management_dashboard` endpoints below are unaffected and still independently callable/whitelisted, but `get_dashboard` no longer routes through them.

> ⚠️ throws `PermissionError` if the caller holds none of the four DMS roles (and isn't System Manager)


#### GET `dms_erp.dashboard.api.sales_dashboard`

**Sales dashboard** — Sales/Management.

**Params**

_No parameters._

**Response**

```json
{
  "todaysInquiries": 4, "pendingQuotations": 9,
  "ordersThisMonth": { "count": 21, "value": 1842000 },
  "missedDemandValue": 96000,
  "inquiryTrend": [{ "day": "2026-08-29", "inquiries": 4 }],
  "actionableInquiries": [{ "id": "INQ-2026-00042", "dealerId": "CUST-0004", "productId": "PVT-6060", "qty": 60, "status": "Open" }]
}
```


#### GET `dms_erp.dashboard.api.warehouse_dashboard`

**Warehouse dashboard** — Warehouse/Management.

**Params**

_No parameters._

**Response**

```json
{
  "kpis": { "totalBays": 42, "occupancyRatePct": 68, "itemsInBuffer": 6, "pendingAllocationsToday": 3, "damageAwaitingClaim": 2 },
  "alerts": [{ "id": "full-...", "title": "A-01 is at 96% capacity", "detail": "...", "priority": "High" }],
  "incomingTrucksToday": [{ "id": "IWT-2026-0022", "status": "At Gate", "...": "full truck shape" }]
}
```


#### GET `dms_erp.dashboard.api.purchase_dashboard`

**Purchase dashboard** — Purchase/Management.

**Params**

_No parameters._

**Response**

```json
{
  "pendingPOs": 5, "supplierDelays": 1, "pickupPlansThisWeek": 3, "reorderSuggestionsCount": 7,
  "purchaseTrend": [{ "month": "2026-03", "value": 4200000 }],
  "materialsReadyForPickup": [{ "po": "PUR-ORD-2026-00014", "supplier": "Orient Ceramics", "itemCode": "PVT-6060", "readyQty": 120 }]
}
```


#### GET `dms_erp.dashboard.api.management_dashboard`

**Management dashboard** — Management only.

**Params**

_No parameters._

**Response**

```json
{
  "totalSalesMtd": 1842000, "outstandingReceivables": 0, "claimableValue": 25600,
  "topMovingItem": { "itemCode": "PVT-6060", "unitsSold": 640, "currentStock": 1840 },
  "salesByDealer": [{ "dealer": "CUST-0004", "value": 620000 }],
  "alerts": [{ "id": "credit-CUST-0004", "title": "Credit limit exceeded (by order value)", "detail": "...", "priority": "High" }]
}
```

> ⚠️ outstandingReceivables is a hard 0 — real AR needs a Sales Invoice + Payment Entry ledger this app's BRD scope (stops at "Dispatched") never includes. The credit-exposure alert uses order value, not true net receivables, for the same reason.


---

## Reports — Sales

BRD "Reports and Dashboards" — the report half. Filterable, dealer/date-range/status-scoped views over Inquiry/Quotation/Sales Order data, distinct from Dashboard's fixed per-role KPI snapshot. No role gate on the read itself, same as every other list/get endpoint in this app.

#### GET `dms_erp.reports.sales_reports.dealer_inquiry_report`

**Dealer inquiry report** — Every inquiry for a dealer (or across all dealers), with a status breakdown.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | optional |  |
| `status` | string | optional | one of Inquiry's 10 lifecycle states |
| `from_date, to_date` | date | optional | filters on Inquiry.date |

**Response**

```json
{
  "rows": [{ "id": "INQ-2026-00042", "dealerId": "CUST-0004", "productId": "PVT-6060", "qty": 60, "status": "Open", "...": "same shape as one row of list_inquiries' items" }],
  "summary": { "total": 14, "byStatus": { "Open": 6, "Quoted": 3, "Closed": 5 } }
}
```


#### GET `dms_erp.reports.sales_reports.missed_demand_report`

**Missed demand report** — Every Out of Stock / Pre-order Required inquiry, priced at the approved dealer price — the row-level version of the sales dashboard's single missedDemandValue.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `from_date, to_date` | date | optional | filters on Inquiry.date |

**Response**

```json
{
  "rows": [{ "id": "INQ-2026-00051", "dealerId": "CUST-0004", "productId": "PVT-6060", "qty": 15, "status": "Out of Stock", "estimatedValue": 8400 }],
  "totalValue": 96000
}
```

> rows sorted by estimatedValue descending


#### GET `dms_erp.reports.sales_reports.retail_vs_bulk_report`

**Retail vs bulk report** — Order count and value grouped by Sales Order.custom_order_channel (Retail | Bulk | Project) — unblocked entirely by that Phase 15 field.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `from_date, to_date` | date | optional | filters on Sales Order.transaction_date |

**Response**

```json
{
  "byChannel": [
    { "channel": "Retail", "orderCount": 18, "value": 1420000 },
    { "channel": "Bulk", "orderCount": 2, "value": 890000 },
    { "channel": "Project", "orderCount": 0, "value": 0 }
  ]
}
```


#### GET `dms_erp.reports.sales_reports.dealer_activity_report`

**Dealer activity report** — Per-dealer rollup across Inquiry, Quotation, Sales Order, and WhatsApp Message — no single existing list/get function crosses these on its own.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `dealer` | string | optional | single dealer only; omit for every dealer |

**Response**

```json
[{
  "dealerId": "CUST-0004", "dealerName": "Shree Ganesh Tiles",
  "inquiryCount": 9, "quotationCount": 5, "orderCount": 4, "orderValue": 620000,
  "messageCount": 12, "lastContact": "2026-08-29 09:40:00"
}]
```

> sorted by orderValue descending


#### GET `dms_erp.reports.sales_reports.salesperson_assignment_report`

**Salesperson assignment report** (BRD C.12.3) — every salesperson with their assigned dealers and each dealer's order count/value. Dealers with no salesperson assigned are grouped under `salesperson: null` so nothing silently drops off the report. Ownership only — targets/performance-vs-target is a deliberate follow-up, not built here.

**Params**

_No parameters._

**Response**

```json
[
  {
    "salesperson": "priya@pacific.example", "dealerCount": 3, "totalOrderValue": 1240000,
    "dealers": [{ "dealerId": "CUST-0004", "dealerName": "Shree Ganesh Tiles", "orderCount": 4, "orderValue": 620000 }]
  },
  {
    "salesperson": null, "dealerCount": 2, "totalOrderValue": 0,
    "dealers": [{ "dealerId": "CUST-0011", "dealerName": "New Dealer Co", "orderCount": 0, "orderValue": 0 }]
  }
]
```

> sorted by totalOrderValue descending; each salesperson's own `dealers` list sorted by orderValue descending


#### GET `dms_erp.reports.sales_reports.duplicate_inquiry_report`

**Duplicate inquiry report** — Two or more still-open inquiries (not yet Converted to Order / Mapped to PO / Rejected / Closed), same dealer and item, logged within window_days of each other. No BRD-specified duplicate rule existed — this is a proposed one, easy to retune.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `window_days` | int | optional, default 7 |  |

**Response**

```json
[{
  "dealerId": "CUST-0004", "productId": "PVT-6060", "count": 2,
  "inquiries": [{ "id": "INQ-2026-00042", "date": "2026-08-29", "qty": 60, "status": "Open" },
    { "id": "INQ-2026-00044", "date": "2026-08-30", "qty": 40, "status": "Open" }]
}]
```


---

## Reports — Warehouse

Filterable views over bay/stock data, plus two proposed heuristics (Stock Clearance, Display Replacement) with no BRD-specified formula — both built from small, named, retunable constants rather than magic numbers.

#### GET `dms_erp.reports.warehouse_reports.bay_occupancy_report`

**Bay occupancy report**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `warehouse` | string | optional |  |
| `bay_type` | string | optional | main | buffer | damage | insurance_claim | display | blocked |

**Response**

```json
{
  "rows": [{ "id": "Main Bay A-01 - PTC", "code": "A-01", "occupiedBoxes": 640, "capacityBoxes": 900, "occupancyPct": 71, "...": "full bay shape" }],
  "summary": { "bayCount": 42, "avgOccupancyPct": 68, "fullBays": 3 }
}
```


#### GET `dms_erp.reports.warehouse_reports.visual_stock_balance`

**Visual stock balance** — Every bay with the lots physically in it — shaped for a bay-grid/heatmap UI.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `warehouse` | string | optional |  |

**Response**

```json
[{ "id": "Main Bay A-01 - PTC", "code": "A-01", "...": "full bay shape",
  "lots": [{ "itemCode": "PVT-6060", "batchNumber": "BATCH-2608-11", "boxes": 640, "storedAt": "2026-08-20" }]
}]
```


#### GET `dms_erp.reports.warehouse_reports.stock_clearance_suggestions`

**Stock clearance suggestion** — Flags an item when current stock is more than 2x the safety-stock floor, trailing-window Retail sales velocity hasn't covered even one floor's worth, and its oldest batch is 90+ days old — all three at once.

**Params**

_No parameters._

**Response**

```json
[{
  "productId": "PVT-9090", "itemName": "Onyx Grey Vitrified 900x900", "currentStock": 260,
  "recentSalesQty": 20, "oldestBatchAgeDays": 134,
  "reason": "260 boxes on hand vs. a 100-box safety floor, only 20 sold in the last 180 days, oldest batch 134 days old"
}]
```

> sorted by oldestBatchAgeDays descending; CLEARANCE_STOCK_MULTIPLE / CLEARANCE_MIN_AGE_DAYS are named constants in warehouse_reports.py — retune there if the thresholds are wrong


#### GET `dms_erp.reports.warehouse_reports.display_replacement_suggestions`

**Display replacement suggestion** — For every item on a display-type bay that's either not selling or past Active in the discontinuation lifecycle, suggests the fastest-moving currently-sellable item in the same category not already displayed.

**Params**

_No parameters._

**Response**

```json
[{
  "currentDisplayItem": "PVT-4545", "itemName": "Coastal Sand 450x450", "bayId": "Display Bay DS-01 - PTC",
  "reason": "no Retail sales in the last 180 days",
  "suggestedReplacement": "PVT-6060", "replacementReason": "fastest-moving Vitrified not currently displayed (180 boxes sold recently)"
}]
```

> ⚠️ suggestedReplacement can be null — no faster-moving, currently-sellable candidate found in that category


---

## Reports — Purchase

Filterable views over PO/reorder data — the same underlying computations as the purchase dashboard and reorder engine, exposed as report-shaped endpoints.

#### GET `dms_erp.reports.purchase_reports.reorder_planning_report`

**Purchase reorder planning report** — The reorder engine's own urgency-ranked suggestions, filtered for a planning meeting rather than a live dashboard tile.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `urgency` | string | optional | Critical | High | Watch | Healthy |
| `actionable_only` | bool | optional, default false | true to keep only rows with suggestedQty > 0 |

**Response**

```json
(same array shape as reorder_suggestions under Purchase Requirements / Reorder Planning above)
```


#### GET `dms_erp.reports.purchase_reports.purchase_pickup_plan`

**Purchase pickup plan** — Supplier-confirmed-ready material not yet booked onto a truck — same data as the purchase dashboard's materialsReadyForPickup, as its own filterable report.

**Params**

_No parameters._

**Response**

```json
{
  "rows": [{ "po": "PUR-ORD-2026-00014", "supplier": "Orient Ceramics", "itemCode": "PVT-6060", "readyQty": 120 }],
  "summary": { "lineCount": 6, "totalReadyQty": 480 }
}
```


#### GET `dms_erp.reports.purchase_reports.inquiry_to_po_mapping_report`

**Inquiry-to-PO mapping report** — Every PO raised via convert_to_purchase_requirement, joined back to the Inquiry that drove it.

**Params**

_No parameters._

**Response**

```json
[{
  "inquiryId": "INQ-2026-00051", "dealerId": "CUST-0004", "productId": "PVT-6060",
  "inquiryQty": 15, "inquiryStatus": "Mapped to PO",
  "poId": "PUR-ORD-2026-00019", "poSupplier": "Orient Ceramics", "poOrderedQty": 15, "poReceivedQty": 0
}]
```

> a directly-raised PO (no source_inquiry) doesn't appear — an empty array is a valid result, not an error


#### GET `dms_erp.reports.purchase_reports.po_pending_report`

**PO pending report** — Wraps list_pending_po_lines with the supplier/overdue filters a purchase planning report wants.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `supplier` | string | optional |  |
| `overdue_only` | bool | optional, default false |  |

**Response**

```json
{
  "rows": [{ "po": "PUR-ORD-2026-00014", "supplier": "Orient Ceramics", "itemCode": "PVT-6060", "pendingQty": 40, "daysOverdue": 3 }],
  "summary": { "lineCount": 11, "totalPendingQty": 260, "overdueCount": 2 }
}
```


---

## Reports — Finance

Filterable views over claims and unloading-payment data.

#### GET `dms_erp.reports.finance_reports.damage_and_insurance_report`

**Damage and insurance report**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional | Filed | Approved | Settled | Rejected |
| `insurer` | string | optional |  |
| `from_date, to_date` | date | optional | filters on the claim's filedAt |

**Response**

```json
{
  "rows": [{ "id": "CLM-2026-0009", "insurer": "HDFC Ergo", "claimAmount": 25600, "status": "Filed", "...": "full claim shape" }],
  "summary": { "count": 7, "totalClaimed": 142000, "totalSettled": 96400 }
}
```


#### GET `dms_erp.reports.finance_reports.claimable_value_report`

**Claimable value report** — claim_summary's totals, broken down by insurer.

**Params**

_No parameters._

**Response**

```json
{
  "receivable": 25600, "settled": 22400, "rejected": 1,
  "byInsurer": [{ "insurer": "HDFC Ergo", "receivable": 25600, "settled": 22400 }]
}
```


#### GET `dms_erp.reports.finance_reports.unloading_payment_report`

**Unloading payment report**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `status` | string | optional | Pending | Paid |
| `contractor` | string | optional |  |
| `from_date, to_date` | date | optional | filters on the charge's recordedAt |

**Response**

```json
{
  "rows": [{ "id": "UNL-2026-0018", "contractor": "Morbi Labour Contractors", "chargeAmount": 3840, "status": "Pending", "...": "full charge shape" }],
  "summary": { "count": 9, "totalPending": 12400, "totalPaid": 34200 }
}
```


---

## Reports — Catalog

Filterable views over pricing and per-item activity, plus a whole-catalog velocity ranking.

#### GET `dms_erp.reports.catalog_reports.pricing_and_csp_report`

**Pricing and CSP report** — CSP = Customer Suggested Price — the approved price record's own suggestedPrice (landing cost × (1 + margin %)), not a second lookup against the live dealer price. Only Approved price records are included.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `min_margin_pct` | number | optional | keep only rows with actualMarginPct >= this |

**Response**

```json
[{ "productId": "PVT-6060", "landingCost": 415, "targetMarginPct": 25, "csp": 519, "actualMarginPct": 20.04 }]
```

> sorted by actualMarginPct ascending — worst margins first


#### GET `dms_erp.reports.catalog_reports.product_movement_report`

**Fast/slow-moving product report** — Ranks the whole catalog by the same trailing-window Retail sales velocity the reorder engine computes per-item.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `order` | string | optional, default "slow" | "slow" or "fast" |

**Response**

```json
[{ "productId": "PVT-9090", "itemName": "Onyx Grey Vitrified 900x900", "category": "Vitrified", "recentSalesQty": 20 }]
```


#### GET `dms_erp.reports.catalog_reports.product_activity_report`

**Product activity report** — Per-item rollup across Inquiry, Sales Order, Stock Entry transfers, and price-approval history — same cross-module-rollup shape as Dealer Activity, but per item.

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `item` | string | optional | single item only; omit for the whole catalog |

**Response**

```json
[{ "productId": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600", "category": "Vitrified",
  "inquiryCount": 9, "orderQty": 640, "transferCount": 3, "priceChanges": 2 }]
```

> sorted by orderQty descending


---

## Reports — Forecasting

The BRD's "Forecasting dashboard". No forecasting methodology was specified in the BRD text — deliberately kept to the simplest defensible method: a trailing 12-week average of Retail sales velocity, projected flat across the requested horizon. Does not model seasonality or trend.

#### GET `dms_erp.reports.forecasting.demand_forecast`

**Demand forecast**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `weeks_ahead` | int | optional, default 4 | must be positive |

**Response**

```json
[{
  "productId": "PVT-6060", "itemName": "Marbella Beige Vitrified 600x600",
  "avgWeeklyQty": 10.0, "projectedQty": 40, "weeksAhead": 4,
  "method": "trailing-12-week average", "confidence": "low — no seasonality or trend modeled"
}]
```

> ⚠️ confidence is always "low" right now by design — surface it in the UI wherever a projected number is shown, don't present this as a precise forecast

## Reports — Delivery Risk

BRD C.3.2's forecasting/stock window — per order and item, stock-in-hand/in-transit/factory-dispatch status and an at-risk flag, groupable by customer/item/supplier via the three filter params. A live FIFO model, not a recorded allocation: nothing in this app links a specific Purchase Order line to the Sales Order(s) it covers, so "which orders are at risk" is computed every call — oldest open order first (by `transaction_date`) against available supply (stock on hand, then on-track in-transit/factory-dispatch, then delayed in-transit/factory-dispatch). The same computation (`sales.delivery_risk.at_risk_sales_order_lines`) backs the daily `review_delivery_risk` escalation job, so the report and the flag always agree.

#### GET `dms_erp.reports.delivery_risk.delivery_risk_window`

**Delivery risk window**

**Params**

| Param | Type | Required | Notes |
|---|---|---|---|
| `customer` | string | optional | exact match on the Sales Order's dealer |
| `item` | string | optional | exact match on item code |
| `supplier` | string | optional | matches any covering Purchase Order's supplier |

**Response**

```json
{
  "rows": [{
    "salesOrder": "SO-2026-00042", "salesOrderItem": "...", "customer": "Sharma Tiles",
    "item": "PVT-6060", "deliveryDate": "2026-09-20",
    "coveredFrom": "factory_dispatch_delayed", "atRisk": true, "delayDays": 10,
    "coveringPoLines": [{"po": "PO-2026-00017", "supplier": "Sunrise Vitrified", "scheduleDate": "2026-09-05", "daysOverdue": 10}]
  }],
  "summary": {
    "lineCount": 1, "atRiskCount": 1,
    "byCustomer": {"Sharma Tiles": 1}, "byItem": {"PVT-6060": 1}, "bySupplier": {"Sunrise Vitrified": 1}
  }
}
```

> Every open Sales Order line gets a row, not just at-risk ones — `coveredFrom` is one of `stock` / `in_transit_ontrack` / `factory_dispatch_ontrack` / `in_transit_delayed` / `factory_dispatch_delayed` / `uncovered`. `atRisk` is only ever true when the line's own item has at least one delayed Purchase Order line **and** the covering supply is delayed (or the line is left uncovered) **and** its own `deliveryDate` is imminent (within `DMS Purchase Settings.delivery_risk_eta_buffer_days`) — an uncovered line with no delay anywhere in its supply is a plain reorder gap (`purchase.reorder_api`'s own territory), never flagged here.
> The summary rollups (`byCustomer`/`byItem`/`bySupplier`) count only at-risk rows, so a mostly-healthy window still shows at a glance where the real exposure is.

#### Scheduled job: `dms_erp.sales.delivery_risk.review_delivery_risk` (daily)

Flags each newly at-risk Sales Order Item (`custom_delivery_risk_flagged_on`, set once, never cleared) and notifies the dealer's salesperson plus Management via the same in-app `Notification Log` every other daily job in this app uses — there's no real outbound WhatsApp/email send anywhere in `dms_erp` (`comms/api.py`'s own docstring), so "dealer notification" here stays a log-only escalation to the person positioned to actually call them, not a second pretend-send path for that same unsolved gap.

## Purchase invoice and receipt forms

`purchase_invoice_api.preview_purchase_invoice(source_doctype?, source?, purchase_invoice?, lines?, expense_account?)` — the invoice as it would be saved (same shape as `get_purchase_invoice`), with ERPNext's taxes and totals. Saves nothing. Give a source for a new invoice or a draft's number. `lines` is `[{rowId, qty, rate}]` using the `rowId`s the preview returned; a line left out is dropped.

`create_purchase_invoice` also takes `lines` (as above) and `posting_date`; `update_draft_purchase_invoice` also takes `posting_date`.

`receipt_api.preview_purchase_receipt(po, lines?)` — supplier details, items with HSN, rate and amount, taxes and totals for `lines` `[{poItem, qty}]` (everything still to come when omitted). Saves nothing and creates no batch.

## Sales invoice and delivery note forms

`sales.order_api.preview_sales_invoice(order, qty_by_item?, payment_terms?)` — the invoice as it would be saved: customer, GSTINs, addresses, place of supply, items with HSN, rate and amount, taxes and totals. Saves nothing.

`sales.order_api.preview_delivery_note(order)` — what Dispatch would post, each line with its bay and batch. `reason` is set when the order cannot be dispatched yet. Saves nothing; the note itself is still posted by `advance_order_stage(order, "Dispatched", …)`.

Both `preview_sales_invoice` and `create_sales_invoice` take `delivery_note` to bill that note: the invoice rows name it, and quantities are capped at what the order line still has unbilled. `qty_by_item` is then keyed by the preview's `line` (the delivery note row). Only a posted note of that one order is accepted.

`create_sales_invoice` also takes `payment_terms`. A line given 0 in `qty_by_item` is left off the invoice; a line not named is billed in full.

### Advance paid on the order

A sales invoice raised from an order (or its delivery note, or several orders together) takes off the payments made against those orders, up to the invoice total, using ERPNext's advance allocation. Other unadjusted money of the dealer is not touched. It is re-worked on submit, so an advance recorded while the invoice is a draft counts. `preview_sales_invoice` and `get_sales_invoice` return `advance`; after submit the invoice's outstanding, and the amount the payment form suggests, are the balance only. Invoices already submitted are not changed.

Purchase invoices do the same with payments made against their purchase order(s) (raised from the order or from its receipt); `preview_purchase_invoice` and `get_purchase_invoice` return `advance`.

## Changing the dealer of a draft quotation

`sales.quotation_api.update_draft_quotation` takes an optional `dealer`. Lines are kept and re-priced for that dealer; addresses, contact, GST details and payment terms are taken from them. Refused when the quotation answers an enquiry, or the new dealer has no billing address. Items outside the new dealer's catalogue are saved on the draft and refused on submit.

`purchase.pickup_planner_api.list_pickups` also takes `supplier`: pickup runs of that supplier, and route plans with a stop there.

## Smaller access and validation rules

- `sales.order_api.update_draft_order` takes an optional `dealer`; refused for a draft that came from an enquiry or quotation.
- `create_quotation` and `update_draft_quotation` refuse a markup outside 0–100.
- `delivery_note_api.get_delivery_note` returns `canInvoice` (Sales or Management).
- `receipt_api` returns `showRates`; without Purchase, Finance or Management it is false and every rate, amount, tax and total is null.

## Staff sign-in code

When ERPNext's two-factor rule applies to the user, `dms_erp.auth.api.login` returns
`{"otpRequired": true, "challenge", "sentTo", "expiresIn"}` instead of tokens.

- `dms_erp.auth.api.verify_login_otp` (POST, guest): `challenge`, `otp`, `device_id`, `device_name?` — returns what `login` returns without two-factor.
- `dms_erp.auth.api.resend_login_otp` (POST, guest): `challenge`, `device_id` — emails a new code.
