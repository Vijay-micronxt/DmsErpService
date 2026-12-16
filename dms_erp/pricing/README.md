# Pricing

Phase 2: Product launch pricing. Implemented.

`get_price_for_dealer` (BRD C.1.4) normally keys off a dealer's automatic
Standard/Dealer/Master classification tier. `Customer.default_price_list`
(ERPNext's own native field, otherwise unused in this app) is a manual
override that **always wins** over the tier when staff set it, via
`sales.dealer_api.create_dealer`/`update_dealer`'s `priceList` field — for a
dealer with a genuine reason to bill off a specific list (export, a project
rate, any other selling Price List on the site) rather than their volume
tier. Still falls back to the flat "Dealer" list if the tagged list has no
rate for an item yet, same safety net the classification path already has.
The nightly classification recompute keeps running regardless — it just
has no effect on pricing for a tagged dealer.

`api.py` + `doctype/item_price_proposal` — a custom doctype (no ERPNext equivalent
for a proposed landing-cost/margin breakdown awaiting approval, with an audit trail).
Once approved, the live price is published to the standard ERPNext `Item Price` (on
the "Dealer" selling Price List) — everything downstream reads the native object, not
a custom field.

`approve_price` takes a `price_list` (Standard Dealer / Dealer / Master Dealer, default
"Dealer") because BRD C.7.1 derives three lists from one cost build-up with a different
margin on each. Approving a list other than "Dealer" writes only that list's rate: it does
not mark the proposal "Approved" (that status means the launch price on the Dealer list is
approved -- marking it on a Master Dealer rate would leave an "Approved" item with no Dealer
price, which is exactly what blocks quoting) and it does not re-run the Series rate publish
(which would overwrite the rate just approved). Each history row records its list; rows from
before the field existed read as "Dealer". Rates on any *other* selling Price List (a
dealer's tagged export/project list) are still maintained in ERPNext, not here.

`price_list` also accepts "MRP" (BRD C.7.1 / C.14.2). It is typed by the approver, with no suggested
figure, because the BRD gives no formula for it. It is not one of the dealer tiers, so it is absent
from tier prices, series rates and dealer classification. The dealer price list prints an MRP column
once at least one of its items has an approved MRP.

Landing cost follows BRD C.7.1: purchase cost + freight + loading + insurance (`insurance_pct` of the purchase cost)
+ handling + other costs (`ItemPriceProposal.landing_cost`). `save_cost_inputs` leaves `loading`/`insurance_pct`
unchanged when a caller doesn't send them.

`save_cost_inputs` creates the proposal if the item has none yet. Proposals were only
ever seeded by `catalog.api.create_product`, so every Tally-migrated item (all of them,
on a migrated site) has live Item Prices but no proposal — and the pricing screen,
which now lists every item rather than only those with a proposal, had no way to start
one. The read side for those items' real rates is `catalog.api.get_item_prices`.

`suggest_price_from_history` (ISS-2026-00623) — a purchase-cost + margin %
*suggestion* for a new Item Price Proposal, derived from that item's own
historical Purchase Invoice/Sales Invoice lines (Tally migration; this app posts
neither doctype itself, live, so every line in them is real historical data, not
something the app's own workflow could have polluted). Median, not mean — a live
check against the real migrated site turned up genuine outliers (a non-tile
ledger-adjustment code, a couple of discontinued items cleared below cost) that
would skew an average. Deliberately one blended margin, not per-tier
(Standard/Dealer/Master, which is what ISS-2026-00623 actually asks for): the
same live check found every migrated Customer classified "Standard Dealer" —
`pricing.dealer_classification.recompute_dealer_classifications` has never
actually differentiated a dealer into "Dealer"/"Master Dealer" yet, so there's no
tier-tagged sales history to derive three separate margins from. Returns `None`
(never a guessed number) for an item with fewer than 2 real data points on either
side — most commonly a brand-new item with no Tally history at all.

## Series prices applied to items

`series_prices.py` sets a series' Standard Dealer, Dealer and Master Dealer rates and applies them
to its items. Saving the series changes no item: `preview_series_prices` lists every item whose
price differs, and `apply_series_prices` changes only the ones chosen, refusing if the series rates
moved since they were shown. A list the series leaves blank is left alone on the items.

Applying is a price approval. An item with a price proposal gets a history row (and is marked
Approved when its Dealer price is applied); most migrated items have none, and get the price plus a
comment on the Item instead of a proposal with an invented cost. Rates below landing cost are
pointed out, not blocked. A new item in the series appears in the preview until applied; approving
its Dealer price still copies the series' Standard and Master rates, as before.

`get_dealer_price_list` gives ERP Desk the list a dealer is billed from (the Customer's tagged list, else their tier). ERPNext's own default list for a customer ignores the tier, so `public/js/dms_dealer_price_list.js` switches a Quotation's or Sales Order's Selling Price List to it when the customer is chosen. Server-created documents are unaffected: they already price through `get_price_for_dealer`.

