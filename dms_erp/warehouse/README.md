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
  reference figure for screens that have no item in hand. Stacks going up are the bay's height plus its
  top clearance (extra height allowed above the bay's support rod, so a box a little taller than the bay still
  fits), over the item's box height (its tile height, since a box stands on its long side): 8 ft
  plus 15 mm holds two 1,200 mm boxes, one 1,800 mm box, none if the box is taller than the bay. Past two,
  each further stack counts as the upper one (an assumption, as the sheet only shows two); without a box
  height the agreed two are used and the figure is approximate.

- **Buffer bays** (`bay_api.on_warehouse_validate`, `utils.suggest_bays`) -- a bay is a buffer bay when its
  code ends in A after its number (B6A, C10A) or it is marked a door bay; this is only the default when the bay is created or its code changes, so the type can be edited afterwards
  from Desk or the staff app. Only a bay still typed main is promoted (a damage or
  insurance bay at a door stays what it is), and stray spaces are removed from codes ("B6 A" -> "B6A") so
  scans and stickers agree. A buffer bay lists the main bays it serves (`Linked Main Bay` child table,
  replacing the single link; the first is still returned as `linkedMainBay`); a main bay's "nearest buffer"
  is read back from those lists rather than typed a second time. `suggest_bays` now also returns `split`: a
  lot at or under the small-lot limit (`DMS Warehouse Settings`, default 50) goes to bays ticked "Takes small
  lots", then main bays; a bigger lot goes to the best main bay, then other main bays. A buffer bay is used only
  for a small lot of short tiles (longest side under 4 ft, `buffer_max_tile_mm`) and only if ticked; a big lot or
  a long tile (or one with no sizes) never goes to a buffer. The door tick is a label and does not change
  allocation. The small-lot bays are a per-bay tick, not hardcoded to any letter, so the
  client's sheet decides them. Allowed placement (vertical/horizontal/both) is stored and shown; nothing
  acts on it until the flat-storage rules.

- **Buildings** (`utils.SERIES_WAREHOUSE`, `setup.PHYSICAL_WAREHOUSES`) -- the client's two buildings are the warehouse
  groups `Godown No 256/6 Kalkere` (every A and B bay) and `Godown No 256/7 Kalkere` (every C and D bay), the
  names they came over from Tally with. A bay made without a warehouse (staff app,
  Desk or the bay sheet's Parent Warehouse column left blank) takes it from the letters its code starts with; E and
  CP have no building yet and must be given one. The Warehouse Map shows one card per building (bays, empty,
  % full) and the bays under a heading per building. No existing bay is moved by the migration.
- **Bay sizes are locked** once saved: length, width and height change only through a Bay Size Change approval
  (see `approvals/README.md`). Management's own change applies at once and is logged; staff must give a reason and the
  owner signs before it takes effect. The staff app form asks for the reason when a size is edited, and Desk has a
  Request size change button on the bay.
- **Desk screens** -- the staff app's Warehouse Map and Bay Configuration are also in ERP Desk (workspace Bays and
  Inward): the page `dms-bay-map` (a card per building, the floor plan or the tile list, same ordering rule) and
  `dms-bay-configs` (the configurations in three sections, by height, extra support and buffer). Both read and write
  through the same endpoints as the staff app, so the two never disagree. The plain Bay Configuration list is still
  there for anything the page doesn't show.
- **Placement by tile height** (`placement.py`) -- each part of a suggested split says how to keep it: flat,
  interlocked or standing, and the stacks. Under 610 mm interlocked (30 a stack, pile up to 2,134 mm), up to 4 ft flat
  (50 a stack), 6 ft and over in a stand bay only, narrow tiles flat with their own limit. All limits are fields in DMS Warehouse Settings. Where the client's sheet
  disagrees with itself (600x1200 is both a flat size and on a stand bay's list) a stand bay that lists the size
  stands it. Heights between 4 and 6 ft are not covered and get no instruction. Flat stacking does not change a bay's
  capacity figure: the client has not said how many flat stacks a bay holds. Wall tile arrangements are not built.
- **Wall bays** -- the space beside an A or B bay (never a buffer bay), where a small lot is stacked starting at the
  wall. Each main bay has at most one, a sub-bay of its own: a bay of type `wall` whose "Wall Bay Of" field names the main
  bay (A1W for A1). Its stock is held in its own warehouse (ledger and Tally unchanged) but shown inside the parent:
  the Desk map has no tile for it, the parent's tile and tooltip say "Wall 6/8", and opening the parent lists the wall
  lots too; `serialize_bay` gives `wallBay` on the main bay and `wallOf` on the wall bay. "Create Wall Bays" on the Bay
  Map (`bay_api.create_wall_bays`) makes one for every A and B main bay that has none; it is a button, not a patch, so
  a migrate never creates a warehouse per bay. A wall bay has no size: its capacity is the "Boxes A Wall Bay
  Holds" figure on the Bay Configuration row whose Applies To is "wall" (seeded as 8, series A, B, any tile size until
  the client lists them). A wall bay is only allowed in the series on that row. `suggest_bays` tries wall bays first,
  then the alternative bays, then buffer (the order in the client's walkthrough); a lot bigger than the limit, or a
  size not on the row, is never offered one. They are exempt from the small-lot series rule, which sends small lots
  to C and D and would otherwise leave the wall unused for the very lots it is for. They are ERP-only: no Tally
  godown is made for them, so stock reaches them by an ERP transfer, not a Tally voucher.
- **Which bays take a tile: floor against stand** (`bay_config.tile_home`, applied in `suggest_bays` and as a warning in
  `validate_allocation`), with no series letters named in code: a tile whose long side is under the Interlocked floor
  row's size (610 mm: 600 and under) goes to floor bays only; a size some stand row lists goes to stand bays only
  (the bay height decides, through the sizes it lists); any other size is left to the floor rows (the Flat row's
  highest tile still limits it). Applies to main bays; wall and buffer bays keep their own rules. Which series are
  floor bays is the floor rows' Only These Bay Series (data, editable).
- **Series rules** (Bay Configuration rows with Applies To "series rule") -- an optional extra restriction to a client's
  own series. Nothing is seeded any more (the patch `drop_default_series_rules` removes the two old defaults, "tiles
  under 3 ft" and "lots of 50 boxes or fewer", if still unedited): they named C and D in data and would fight the rule
  above. Suggestions offer only the series a matching rule names.
- **Bay Configuration** (`bay_config.py`, `bay_config_api.py`) -- the tile sizes each kind of bay takes and its
  highest tile, as rows the client edits (Desk: Bay Configuration; staff app: Warehouse > Bay Configuration). Seeded
  from the client's stand-bay table: 7 ft 8 in (600x1200, 1200x2400, 1200x1200, up to 2,500 mm), 6 ft 4 in (600x600,
  1200x1800, 300x600, up to 1,900), 10 ft 3 in (six tall sizes, up to 3,300), the 6 ft extra-support bays (398x800,
  800x800, 800x1600; only the bays it is picked on) and one for buffer bays (300x300, 300x600, 400x400 -- still to be
  confirmed with the client). A stand bay holds a tile standing, so it takes the sizes its row lists and
  nothing else, however short the tile is (client report: a 300x1200 tile was accepted into a 10 ft bay with no
  warning), and it gives no stacking instruction. Interlocked and flat stacking belong to floor bays only. The old
  Refuse Flat Tiles tick is no longer used (hidden).
  A buffer bay has no stand either: `bay_config.bay_placement` always says floor for it, so its capacity is `utils.floor_capacity` from its floor area and the floor rows (`config_for_bay` returns the buffer row, which lists the sizes it takes, with the floor rows under `floor_rows`). No data is set per bay; the patch `buffer_bays_are_floor_bays` recomputes the stored capacity.
  Floor bays (Applies To: floor): a bay with no stand, for short tiles that lie flat or interlocked. C and D are floor
  bays by default: the floor rows' Only These Bay Series is C, D, and a main bay in those series is a floor bay
  unless the bay's own Placement says Stand (or it picks a stand configuration). `bay_config.bay_placement` resolves it:
  a picked configuration, then the bay's Placement, then its series. A floor bay is asked only for length and width
  (no height, gap, margins or clearance) and its capacity is not the slots-and-levels formula but `utils.floor_capacity`:
  stacks that fit its floor area (the tile's footprint when flat; for an interlocked stack a square of the larger
  of the tile's long side and one tier's width) times the boxes a stack allows, from the floor rows (else the
  site-wide figures). An interlocked tier is a full layer: one group of boxes on edge side by side, as long as the
  tile, so it holds long side / box thickness boxes (`placement.stack_limit`, with the item's box thickness; a count
  entered for the size under Boxes In One Tier overrides it), and the next tier is turned a right angle. The most
  boxes in a stack is the lower of the row's figure and tiers that fit the highest pile x boxes in a tier. That footprint rule is ours, not the client's, so the
  figure is always marked approximate. Different lots never share a stack (a stack is its slot). A bay with this configuration needs no height (create_bay/update_bay accept 0,
  and a blank gap, margin or clearance starts at the usual value, since the capacity figure is still worked out the
  same way for every bay). A floor bay has two configurations, one per Stacking Method: Interlocked
  (Interlock Tiles Under, Highest Pile, Most Boxes In A Stack, boxes in a tier by size) and Flat (Most Boxes In A
  Stack, sizes kept flat with their own limit). A lot uses the one that fits its tile size (`config_for_bay` returns
  the Flat row with both under `floor_rows`; `placement.floor_settings` lays them over the DMS Warehouse Settings
  figures, which remain the fallback for a field a row leaves empty, and which the patch
  `floor_interlocked_and_flat_rows` copied into the rows). The Flat row's highest tile (4 ft in the seeded row) keeps
  tall tiles out. Not yet: a capacity rule of its own, which waits on how the client counts a C or D bay.
  Space and categories: a bay with no categories ticked takes any category (size and free space decide). A bay with
  categories ticked is strict: `utils.category_allowed` drops it from suggestions for other categories and
  `validate_allocation` refuses them (error). Either way different batches and categories never share a slot or stack. `utils.free_in_new_slots`
  counts the free space for a new lot as the empty slots, plus the unfilled end of the same lot's own slot, rather
  than capacity minus boxes on hand (which counted the loose end of another lot's slot). A wall strip is one stack.
  A bay with no length or width has no slots, so it keeps the old figure. Suggestions only see stock per item (Bin
  has no batch), so they count a same-item slot as topped up by the same lot; `validate_allocation` takes the batch
  and checks it against the batch-wise stock. Transfers call `validate_allocation` for the destination, so they follow the same rules (strict
  categories, size list, slot rule, wall and floor capacity) and refuse a move into the same bay.
  A main bay finds its configuration from its own pick, else from its height (within
  25 mm); a buffer bay from its pick, else the buffer one; a bay with none has no size rule. Allocation reads it
  everywhere: `suggest_bays` leaves out bays that do not list the item's tile size (either way round) or whose
  highest tile it exceeds, `validate_allocation` returns an error for such a bay, and a tile up to the highest tile
  gets at least one stack even if it stands a little over the bay's own height. An item with no tile size cannot be
  checked, so it is not offered bays that have a size list. Adding a size is a row, not a code change.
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
  insurance-claim bay — `damageType` is just that bay's `custom_bay_type` (screens and
  claims read it as "set aside as damaged", so its meaning is kept; the type staff chose,
  Broken/Chipped/..., is the separate `recordedDamageType`, read off the moving Stock Entry), and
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
  even though every write action already existed. `_lot_qr_rows`
  (Phase 13, internal — no longer an endpoint) generates one QR image per bay split on demand — nothing is stored,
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

## Stacking rules under Bay Configuration

The figures `placement.py` uses (interlock and stand thresholds, stack limits, sizes with their own limit)
are shown and edited under Bay Configuration as well as in DMS Warehouse Settings. Both write the same
fields. Interlocked boxes stand on edge (from the warehouse photos, not the client's "flat"); boxes per tier
is entered per size once counted, and only then are tiers and the 7 ft limit applied. A tile under 610 mm, which includes 600x600, is interlocked; to stack one such size flat, add it
to the sizes list (`600x600=50`) rather than lowering the threshold, which would also flatten 300x600.

- **Weight per box when receiving is a setting, off by default.** DMS Warehouse Settings > Receiving > "Require Weight Per Box When Receiving". On, `create_allocation` refuses a batch that has no weight typed, none on the Batch and no standard weight on the Item. It is off because an item with no standard weight would otherwise not be receivable until someone typed one; turn it on once the items carry weights (BRD C.1.3 says the weight is captured at inward, not that it is required).
