# Warehouse

Phase 3: Bay management, allocation, inward, transfers, stock. Implemented, entirely
on top of ERPNext's native stock doctypes — there is no custom stock ledger anywhere
in this module.

- **Bays** (`bay_api.py`) — ERPNext `Warehouse`, nested under a physical warehouse
  ("Pacific Main — Morbi" and "Pacific Buffer — Wankaner" are `warehouse/setup.py`'s
  initial seed, not a hard limit — `create_warehouse_group` adds more at runtime).
  Custom Fields only for what Warehouse has no equivalent for: bay type, dimensions,
  capacity, suitable categories, zone/row, a 3-state bay status. `list_warehouse_groups`
  is the read endpoint for physical warehouses themselves — `create_bay`'s
  `parent_warehouse` wants a group's raw, ERPNext-autonamed `name` (company-
  abbreviation-suffixed, e.g. "Pacific Main — Morbi - PI"), not its clean
  `warehouse_name`, and nothing else exposed that raw id (`serialize_bay` only
  ever resolves it the other way, back to the clean name). `list_bays` itself is
  paginated (`search`/`limit`/`offset`, `{"items", "total", "limit", "offset"}`)
  — reports and the warehouse dashboard need the whole result set, not a page of
  it, so they call the unpaginated `list_all_bays` instead of the whitelisted
  endpoint.

- **Capacity is for the item being stored** (`utils.bay_capacity_for_item`) — the bay's own size gives the
  length and width; the item gives the tile width (slots along the bay) and `Box Thickness (mm)` (boxes
  across it). Free room, the bay dropdown, put-away and receipt checks all use it. An item missing either
  figure falls back to the 600 mm tile / 1 inch box and the bay is flagged `capacityIsApproximate`, so a
  half-filled item master never reads as exact. The bay's saved `custom_capacity_boxes` stays as that
  reference figure for screens that have no item in hand. Stacks going up are the bay's height less its
  top clearance, over the item's box height (its tile height, since a box stands on its long side): 8 ft
  less 15 mm holds two 1,200 mm boxes, one 1,800 mm box, none if the box is taller than the bay. Past two,
  each further stack counts as the upper one (an assumption, as the sheet only shows two); without a box
  height the agreed two are used and the figure is approximate.

- **Bay size units** (`units.py`) — a bay's length, width, height, slot gap and top clearance are
  always *stored* in millimetres: the capacity maths, validation and every bay saved before
  units existed work in mm, and a single stored unit means a bay can never be half in one unit
  and half in another. Which unit each size was *entered* in (mm, cm, m, inch or ft) is stored
  beside it, per field (`custom_length_unit` and its four siblings), as a display choice only,
  so a bay opens the way its owner wrote it and the lists and map show "12.192 m x 72 in". The
  API still takes millimetres (`create_bay`, `update_bay`, `create_bay_grid` also take an
  optional `units`); converting is the staff app's job (`src/lib/units.ts` mirrors the factors
  here: keep the two in step; the staff app has no unit-test framework). Changing a unit field — in the app or on the
  Desk — never changes the bay; changing a size in mm (from the Desk, say) just shows the new
  size in the same units. `dimensions` stays the feet label older screens append " ft" to;
  `sizeLabel` is the unit-aware one. The Desk has no unit converter yet: it shows the millimetres
  and the "Shown In" fields.
- **Stock / lots** (`stock_api.py`, `utils.list_stock_lots`) — a live aggregate over
  `Stock Ledger Entry` grouped by item+warehouse+batch. Not a doctype — Bin has no
  batch dimension, so batch-wise on-hand qty is read straight from the ledger. Each
  lot also carries `damageType`/`claimRef` (Phase 9) for lots sitting in a damage or
  insurance-claim bay — `damageType` is just that bay's `custom_bay_type`, and
  `claimRef` is traced back through the ledger to the Stock Entry that moved the lot
  there and its `custom_claim_ref` (Phase 6), the same trace the Phase 8 dashboard's
  "damage awaiting claim" count already did — now shared via `utils.claim_ref_for_lot`
  instead of duplicated. Both are `null` for lots outside a damage/claim bay.
- **Inward Truck** (`doctype/inward_truck`) — a genuinely custom doctype (gate/LR/
  ETA tracking has no ERPNext equivalent). Does not itself move stock. Its optional
  `vehicle_type` and `vehicle_number` are snapshots from the registered Transporter
  fleet; `vehicle_type` is free text because the separate `Vehicle Type` doctype is
  only for box-capacity checks on supplier Pickup Runs. LR, vehicle number and ETA can be
  entered or corrected later (`update_truck_details`) at any status, because a truck raised from a
  dispatch starts without them.
- **Several items, one supplier** — an Inward Truck holds its load in an `items` child table
  (`Inward Truck Item`), and every Bay Allocation Line names its own item, batch and PO line. One
  truck therefore becomes one slip and one Purchase Receipt, even across several orders of the same
  supplier (BRD "transactional (+ Item child)"). Another supplier's goods are refused on the same
  truck, because a Purchase Receipt has exactly one supplier. Every item on the truck must be listed
  when it is received; an item that did not arrive is entered as short, not left off, otherwise its
  order would silently stay open with no claim. `patches/move_inward_items_to_rows.py` moved the
  older one-item records into this shape.
- **Bay Allocation** (`allocation_api.py`, `doctype/bay_allocation`) — a custom
  doctype for the suggest/confirm/split-across-bays workflow (no ERPNext
  equivalent), but confirming one **posts and submits a native Purchase Receipt**
  (one row per item per bay) — that's the actual stock-effecting event. Scan-
  confirmed put-away (`confirm_putaway`, `resolve_scan`) happens after that and is a
  floor-confirmation gate only; it does not move stock again. `list_allocations`/
  `get_allocation` (Phase 9) are plain reads over the doctype — they were missing
  even though every write action already existed. `get_allocation_qr_codes`
  (Phase 13) generates one QR image per bay split on demand — nothing is stored,
  since each code is just `"PI-ITEM|<item>|<batch>|<bayCode>"` encoded as a PNG,
  the exact string `resolve_scan` already parses, so a scan straight off the
  printed slip resolves the lot with no new scan format to support. Uses `qrcode`,
  already a real ERPNext dependency (its own UPI/e-invoice QR features), not
  something this app adds.
- **Transfers** (`transfer_api.py`) — a native `Stock Entry` (Material Transfer),
  not a custom doctype. Custom Fields only for transfer type/reason/damage-type/
  claim-ref, which Stock Entry has no equivalent for — `damageType`/`claimRef`
  (Phase 14) are now returned in the serialized response too; they were accepted
  as inputs and stored from the start, just never echoed back.

## ERP Desk

The same work can be done in Desk (workspace "Bays and Inward"). Desk buttons and pages call the
staff app's server methods; nothing is reimplemented in JavaScript.

- A Desk save goes straight to the document, so rules that must always hold live on the documents:
  a Bay Allocation cannot be created without its stock or edited after receipt, a bay's capacity is
  computed on every `Warehouse` save, and Unallocated Stock Entry can only be resolved properly.
- Screens: `public/js/dms_warehouse.js` (shared dialogs), the doctype `.js` files, and the pages
  `dms-bay-map` and `dms-warehouse-scan`.
- A hand-made Stock Entry is still plain ERPNext and does not check bay capacity; use Move Stock.
  Blocking it on the doctype would also block stock arriving from other sources such as Tally sync.
- The DMS roles still have no Desk access (`setup/install.py`). Desk users need a Desk role as well.

Linking a Purchase Receipt back to a Purchase Order (so PO received-qty tracks
correctly) is deliberately deferred to Phase 4, once real POs exist in this app —
`Inward Truck Item.purchase_order`/`purchase_order_item` are informational links only for
now.

`warehouseKpis`/`warehouseAlerts` (from the frontend's `warehouse-dashboard.ts`) are
NOT built here — they're pure dashboard aggregation, several of them depending on
Picking (Phase 5), so they belong in Phase 8 (Dashboard/Analytics).
