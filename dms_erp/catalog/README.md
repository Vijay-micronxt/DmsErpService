# Catalog

Phase 2: Product / Item Master (5-state discontinuation lifecycle) and dealer-specific
catalog visibility. Implemented.

- **Product / Item Master** (`api.py`) — backed by ERPNext's native `Item` doctype
  plus Custom Fields for the attributes ERPNext has no equivalent for (size, thickness, finish,
  color, series, swatch color, pieces/sqft/weight per box, discontinuation status).
  `category` is the native `Item Group`; `leadTimeDays` is Item's own
  `lead_time_days`; `altItemIds` (many; `altItemId` is just the first) are the native `Item Alternative`
  doctype, one two-way row per alternative — none of those needed a custom field. `list_item_groups` is the read endpoint for
  `category`'s options — the native `Item Group` tree, filtered to `is_group: 0`
  (the leaf categories `catalog/setup.py` seeds; the root "All Item Groups" is
  excluded), for populating the category field on product forms. No new doctype
  or field, and no separate detail endpoint — a category has nothing beyond its
  name and parent worth a second call for. `list_products` and `list_item_groups`
  both take `search`/`limit`/`offset` and return `{"items", "total", "limit",
  "offset"}` rather than a bare array (`dms_erp.pagination.clamp` caps `limit` at
  100) — `reports/catalog_reports.py` needs the whole result set, not a page of
  it, so it calls the unpaginated `list_all_products` instead of the whitelisted
  endpoint. `list_products` also takes `category`/`status` (plain `Item` columns)
  and `supplier` — the one filter that isn't a column on `Item` at all, since
  supplier is only ever recorded on `Item Price Proposal` (autonamed `field:item`,
  so its `name` already *is* the item code — no join needed, just a second
  `get_all` intersected with any `dealer` restriction already in play).
- **Whole-catalog load** (`list_all_products_bulk` / `_serialize_many`) — the staff
  app keeps every product in one shared in-memory store (29 screens read it, and its
  pickers/search are client-side), but it was loading that store from
  `list_products`' first page, so every screen saw 20 of ~4,500 migrated items.
  `_serialize_many` builds the exact `_serialize` dict for any number of items in a
  fixed handful of queries (Item, Bin, Item Price, Product Series, Item Alternative
  and the two child tables) — about 1–2 s for all 4,340 migrated items, versus ~95 s
  one-by-one. It must stay key-for-key identical to `_serialize` (one `Product` type
  on the frontend); `test_products.test_bulk_serializer_matches_one_by_one` pins
  that, and it was also checked item-by-item against all 4,340 migrated items. Note
  `get_all` skips `Document`'s numeric casting, so numeric columns are cast the same
  way a loaded doc would be.
- **White-labeled discontinuation status labels** (`DMS Catalog Settings` /
  `DMS Catalog Status Label`, `catalog.utils.status_label`) — BRD C.10.5 wants 4
  client-specific display labels (Pacific's own wording: "PDC"/"Against Order")
  over the real, unchanged 5-state internal lifecycle above. "PDC" literally
  stands for "Pacific-discontinued" — this app is white-labeled across clients
  (`CLAUDE.md`), so that wording is config, not code. Every status's *internal*
  value (what `is_reorderable`/`is_sellable`/`withdrawal_api`/filters all match
  on) is untouched; only the *displayed* label is configurable, via a per-status
  row on the new `DMS Catalog Settings` Single. Unconfigured — including on
  every fresh site — is a no-op: `status_label()` falls back to the raw internal
  value, never a blank or a Pacific-branded default. `_serialize`/
  `_serialize_many` carry the resolved label as `statusLabel` alongside the raw
  `status`; `sales.inquiry_api`/`quotation_api`'s quoting-rejection message,
  `purchase.reorder_api`'s reorder-suggestion reasons, and
  `reports.warehouse_reports`'s display-replacement reasons all route their
  status-naming text through the same resolver instead of embedding the raw
  value. `get_status_label_map` is the read endpoint for screens that need the
  whole set (filter dropdowns, the item edit form) rather than one resolved
  label already riding on a loaded product.
- **All price lists for an item** (`get_item_prices`) — every *selling* Price List
  rate the item has, view-only, for the item page and pricing screen. The three tier
  rows (`pricing.api.get_dealer_tier_prices`) hid the Tally-migrated lists, including
  the one a dealer is tagged to via `Customer.default_price_list` — so the rate a
  tagged dealer is actually billed was visible nowhere. Filters on the Price List's
  own `selling` flag rather than the copy on each Item Price row, since bulk-imported
  rows aren't guaranteed to carry it.
- **Dealer Catalog** (`dealer_catalog_api.py` + `doctype/dealer_catalog`) — a custom
  doctype (no ERPNext equivalent) mapping a dealer (`Customer`) to the set of items
  they're allowed to order. No assignment yet = full catalog visible/orderable,
  matching the frontend's fallback behavior. `is_visible` is a pure assignment check;
  `catalog_for` — "what a dealer can actually order/quote for" — additionally filters
  to currently-sellable items (Phase 11), since a Pulled Back item can't be quoted for
  any dealer regardless of assignment. `sales/quotation_api.create_quotation` also
  enforces sellability directly at the line level, because assignment isn't
  retroactively cleaned up when an item's lifecycle status changes later.
  `browsable_catalog_for` (ISS-2026-00644) is the wider, assignment-blind sibling —
  every currently-sellable item, period — that `sales/inquiry_api._create_inquiry`,
  the dealer portal's `get_catalog`/`get_item`/`resolve_code`, and WhatsApp's
  `resolve_item_by_name` (catalog/api.py) now use so a dealer can see and inquire on
  an unassigned item; `catalog_for`'s narrower assigned set is still what gates
  actually *ordering* it (`dealer_portal_api.convert_to_order`, comms.flow_api's
  WhatsApp order-placement path, and quotation_api unchanged).
- **Every item starts switched on for every dealer** (client decision, 30 Dec 2026; this reverses the
  December "everything off" rule). It is done by *making* a full catalog, not by a fallback: a new
  Customer gets a Dealer Catalog holding every item (`dealer_catalog_api.on_customer_insert`), a new
  Item is added to every existing catalog (`on_item_insert`, one SQL statement), and the patch
  `enable_all_items_for_every_dealer` gave one to each existing dealer who had none (a catalog staff
  had already chosen is left as it is). Every reader still treats a missing catalog as "nothing on",
  so the staff app, dealer portal, WhatsApp flow and SQL listings needed no change. Staff switch items
  off per dealer or per category; hiding from a dealer with no catalog yet makes the full one first,
  so a first hide never leaves them with zero. `DMS Sales Settings` → *Enable all items for every
  dealer* (on unless unticked) turns the default off, and then the older "nothing on until switched
  on" behaviour applies. Browsing is unchanged (ISS-2026-00644). `list_catalog_assignments` returns
  every catalog in one call.
- **Switching an item on generates the dealer's code, only while "Generate Dealer Code" is ticked**
  (`dealer_codes.ensure_rows`, client requirement; the setting is `DMS Sales Settings.show_dealer_item_code`): an `Item Customer Detail` row for that dealer with a code made from the first three
  letters or digits of their name and a per-dealer running number (`7SP-0001`). Issuing a sample
  does the same. Switching an item off keeps the code, and a code already there is never changed, so
  a dealer's own code typed over the generated one stays. `patches/generate_dealer_codes` replaced
  the earlier placeholder (the item's own code) on existing rows.

`stockQty`, `bay` and `lastSoldDays` are stubbed in API responses — they come from
Phase 3 (Warehouse/Stock) and Phase 5 (Sales) respectively.

- **Categories** — `list_item_group_names` returns every leaf category unpaginated (the staff app had been
  using `list_item_groups`' first page of 20 as "all categories", so Dealer Catalogs missed every item outside
  them on a migrated site with ~1,100); `create_item_group` adds one from the product form's picker.

## Colour and Base Colour (BRD C.1.2)

"Colour is captured as both Colour and Base Colour." `custom_color` is **Colour** -- the item's own colour,
the one the item name is composed from (series + colour + finish, client requirement 8.5). It used to be
labelled "Base Colour" in Desk; it was empty on every migrated item, so the relabel moved no data.
`custom_base_colour` is **Base Colour**, the broad family for filtering; its picker
(`list_item_base_colours`) falls back to `COLOR_DEFAULTS`, which are families. ISS-2026-00632's
`custom_colour_attribute_1/2` stay as they were.


## Top Dealers (BRD C.10.4), sample_api.top_dealers

"Top dealers for sample/display planning are identified from retail sales over the last six
months, excluding bulk/project sales." Pacific, 26 Oct 2026: ranked by the invoices already in
the system -- the migrated Tally `Sales Invoice` records -- not this app's own Sales Orders,
which don't yet cover six months of history. Those carry no retail/bulk tag, so bulk/project is
excluded by the dealer's own `custom_dealer_type` (Bulk / Project), the same field BRD C.1.4's
dealer type uses; once an invoice posted from this app carries `custom_order_channel` (see the
billing work, `sales/README.md`), that's checked too. Credit notes, opening entries and
proformas (`invoice_api._type_condition`) don't count -- only real sales. An optional `item`
narrows it to dealers who bought that item, to decide whose display it should be.


## UOM conversion and tile dimensions (sheet 7.8, 26 Oct 2026), catalog.utils

Order/quotation lines no longer have to be entered in boxes. `ORDER_UOMS` (Box/Pcs/Sqft/Sqm/
Kg/Gram) and `convert_qty_to_boxes(item, qty, uom)` are the single conversion point, called once
by `sales.order_api.create_order` and `sales.quotation_api.create_quotation` -- before
`auto_classify_channel`, the credit-limit estimate, or pricing ever see `qty`, since every one of
those is a box-qty rule. Conversion uses the item's own existing per-box figures
(`custom_pieces_per_box`/`custom_sqft_per_box`/`custom_weight_per_box_kg`; Sqm derives from Sqft
via `SQFT_TO_SQM`, Gram from the Kg figure); an item missing the figure a given unit needs throws
a clear `ValidationError` naming it, rather than guessing. Whatever doesn't divide evenly into a
whole box rounds **up** (`math.ceil`) -- a dealer can end up with slightly more tile than asked
for, never less, since a box can't be physically split.

`normalize_order_line_uoms(lines)` runs the conversion over a whole `lines` payload and tags each
line with `entered_qty`/`entered_uom` *only* when a non-Box unit was actually used (left out
entirely for a plain box order) -- these land on `custom_entered_qty`/`custom_entered_uom`
(Sales Order Item / Quotation Item) purely for display, e.g. "entered as 50 Sqft" next to the
real box qty. `qty` itself is always the box-equivalent; nothing downstream (stock, picking,
invoicing) ever needs to know what unit a line was entered in.

`custom_height_mm`/`custom_width_mm` (Item, Float) capture the physical tile dimensions.
Tile Width and Height (mm) are filled from the Size text on every Item save (`tile_size.py`): staff see and type the Size, bay allocation reads the numbers, and entered separately they drifted apart.

`custom_box_thickness_mm` is no longer typed: `box_thickness.py` works it out on every Item save as
tile thickness x pieces per box + the allowance of the item's **Packing Type** + a per-item
adjustment (negative down to -150 mm, result must stay above 0). Packing Type is a master (cotton 8,
thermocol 10 as the starting rows, one marked default) instead of a fixed list, because the client's
cartons change; an item with none takes the default. `custom_thickness` is free text ("9mm"), so it is
parsed, and where it or pieces per box cannot be read the old figure is left alone rather than guessed.
Changing a type's allowance refreshes its items in the background.
`derive_sqft_per_box(height_mm, width_mm, pieces_per_box)` is used once, at `create_product`
time, to fill in `custom_sqft_per_box` automatically when it's left blank and the three inputs
are all known -- never overrides an explicitly supplied value, and never retrofits existing
items. No Series-level mirroring yet (unlike pieces/sqft/weight per box) -- a deliberate v1 scope
cut; items created from a Series without their own height/width still need `custom_sqft_per_box`
set directly, same as before this existed.

## Series colour/design and bulk sheets

- Series carry optional colour and design fields; a new item copies whatever it was not given.
- `dms_erp/bulk_sheet_api.py` fills in Series, item attributes and bays from Excel: blank cells keep
  the value, one bad row applies nothing, items are never created.

## Product withdrawal (BRD C.10.5)

`withdrawal_api.py`. Qualifies: on display for at least N months in at least N stores AND yearly
retail sales below the series limit. The daily job only notifies; a status moves when Management
confirms that one item, which then lists the displays to pull back and what to put up instead.

- **Candidates are computed, not stored**, so there is no stale queue and nothing to clean up.
- **Sales come from submitted invoices**, so migrated Tally history counts. The retail definition is
  `sample_api.retail_invoice_filter`, shared with Top Dealers.
- **Still short of the BRD:** the four BRD statuses (Active, PDC, Against Order, Discontinued) are
  not adopted, so a first-step item is still visible to dealers and still reorderable. Needs
  Pacific's sign-off, as it changes item data across sales, purchase and the staff app.

## Dealer codes are ERPNext's Customer Items

A dealer's own code for an item lives in `Item Customer Detail` (the Customer Items table on the Item),
with two custom fields for the sample issued mark and date. All reads and writes go through
`catalog/dealer_codes.py`. This is what lets ERPNext fill the dealer's code onto their quotation, order and
invoice lines. The old `Item Dealer Code` doctype is unused; `patches/move_dealer_codes_to_customer_items`
copied its rows and left them in place.

Whether dealer codes exist at all is a per-client choice: `DMS Sales Settings.show_dealer_item_code`
("Generate Dealer Code"), off by default. One switch: off means no code is made (enabling an item or
issuing a sample leaves the row as the item's own code, the stand-in) and only the item name shows in ERP
Desk, the staff app, the dealer portal, the sample sticker, print formats and the catalog export. On
makes a code for every item enabled for a dealer and shows it. Ticking it queues
`dealer_codes.generate_for_all_dealers` in the long queue: with every item on for every dealer that is
one row per dealer per item, too many for the save request. It is safe to re-run (an existing code is
never changed) and commits per dealer. The ERP Desk column is shown by property setters on the five
line doctypes, applied when the settings are saved, and the staff app asks `dealer_item_code_shown`.

## Series details applied to items

`series_details.py` copies a series' details (supplier, size, thickness, finish, colours, designs, pieces/sqft/weight per box, thresholds, reorder frequency) onto its items, after the fact. Before it, a series only filled an item's blanks when the item was created, so editing a series or linking migrated items to it changed nothing. Same shape as series prices: saving a series changes no item; `preview_series_details` lists each item and field that would change, and `apply_series_details` writes the ticked ones. It fills blanks only unless `overwrite` is set, because migrated items carry hand-entered values (855 differ from their series' finish) that may be right and the series wrong. Overwrites are marked in the preview and each applied item gets a comment recording old and new.


## Display reminders (BRD C.10.2 / C.10.3), display_monitoring.py

- **Why a module of its own.** The daily job used to live in `sample_api` with the 3/6/12 months hard-coded. The months and the two channels now sit in DMS Catalog Settings > Display Reminders, so a client changes them in Desk. A bad list in the database falls back to 3, 6, 12 rather than stopping the job.
- **E-mail answer is two steps on purpose.** The mail links to a page, and the page's buttons POST. Mail scanners and link previews open every link in a message; if the link itself recorded the answer, the scanner would answer for the dealer. The link is signed over the slip and the reminder interval, so it cannot be guessed, is useless for another slip, and stops working once the next reminder is sent.
- **WhatsApp answer** is only the three phrases, and only when that is the whole message and a reminder is waiting (30 days). Anything longer reaches the normal handling, so "I removed the old one, send me 20 boxes" is not read as an answer. It is checked first in `comms.api._maybe_auto_reply`.
- **Reminder delivery on WhatsApp is not built.** The reminder is written to the WhatsApp Message log as before. whats91's free-form send only works within 24 hours of the dealer's own message, so a reminder months later needs an approved template first; that is also what real buttons need.
- **Photo.** `sample_api.attach_placement_photo` takes the file as multipart and checks that it opens as a picture (the browser's word for the type is not trusted). It is a separate call from `issue_sample` because the staff app sends a picture as a file, and because the photo is often taken later at the dealer's.
- **What staff see (`display_reconciliation.py`).** Three reads for the staff app's Reconciliation tab: the answers on record, the displays reminded with no answer yet, and the put-up list. The put-up list is the other half of `withdrawal_api`'s removal list: that one starts from an item leaving the range, this one from a display coming down for any reason (the dealer said removed or loose, staff marked it "Put-up Replacement", or it was pulled back). Suggestions are other sellable items of the same series (the same size and base colour when there is no series) that the dealer is not already showing, newest first, the mapped alternative before them. A row leaves the list once the dealer has another design of that series on display since it came down. `list_dealer_displays` and `record_reconciliations_bulk` back the one-dealer "Reconcile dealer samples" screen (staff app, and Desk from the Customer form / reconciliation list): the bulk save validates every row first and then records each as its own reconciliation, so a bad row leaves nothing half written while every sample still keeps its own history. An answer from the dealer that means work for staff (anything but "still displayed") is announced to the display roles; staff's own entries are not.
