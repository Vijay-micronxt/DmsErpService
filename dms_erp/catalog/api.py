"""Product / Item Master (BRD §6).

Item is the native ERPNext equivalent of the frontend's Product — category maps to
Item Group, leadTimeDays to Item's own lead_time_days, altItemId to the native Item
Alternative doctype (two_way=1). Only size/finish/color/series/swatch/pieces-per-box/
sqft-per-box/weight-per-box/discontinuation-status have no ERPNext equivalent, so
those (and only those) are Custom Fields (see catalog/setup.py).

stockQty is read from ERPNext's Bin (Phase 3: Warehouse, added once that phase
landed). `bay` and `lastSoldDays` are still stubbed placeholders — `bay` because a
real item can be split across several bays (a flat singular field can't represent
that; see warehouse/stock_api.py for the real per-bay breakdown), `lastSoldDays`
because it needs Sales history (Phase 5).

Creating/editing item masters and publishing a launch price are Purchase/Management
actions per the BRD flow; Sales/Warehouse only read the catalog.

BRD C.1.1 requires every item to be created against a Series master — create_product
enforces that going forward. It's deliberately enforced only on creation, not on
update_product: a handful of items created before this rule existed have no Series
attached (grandfathered), and forcing a retroactive choice on every edit of one of
those is a separate decision nobody's made yet.

custom_series (the free-text label, e.g. "Marbella") is never itself a caller-supplied
param on create_product or update_product's patch -- it's always derived from
custom_series_ref, the same way ERPNext's own "fetch_from" convention keeps a
link-derived display field in sync with its master. Letting a caller set it
independently would let it silently drift from the Series it's supposedly labeling.

hsnCode is a third category, alongside "native ERPNext field" and "our own Custom
Field": it's neither — gst_hsn_code only exists on Item when the india_compliance
app (GST/India tax compliance) is installed on a given site, which mandates it on
every Item via its own validate hook. Passed straight through as optional here
(getattr'd defensively on read) so a site with india_compliance installed can supply
it, without requiring it or assuming its existence on a site without that app.

list_products and list_item_groups are paginated (`limit`/`offset`, via dms_erp.
pagination.clamp) and return `{"items", "total", "limit", "offset"}`, not a bare
list -- reports need the whole result set, not a page of it, so they call
list_all_products (unpaginated, internal-only) instead of the whitelisted endpoint.
"""

import difflib
import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from dms_erp.catalog import dealer_codes
from dms_erp.catalog.box_thickness import apply_box_thickness
from dms_erp.catalog.utils import (
	DISCONTINUATION_STATUSES,
	derive_sqft_per_box,
	is_reorderable,
	is_sellable,
	item_default_supplier,
	status_label,
)
from dms_erp.pagination import clamp
from dms_erp.pricing import api as pricing_api
from dms_erp.purchase.po_api import in_transit_for_item, in_transit_for_items
from dms_erp.warehouse.utils import (
	available_to_promise,
	available_to_promise_for_items,
	total_stock_for_item,
)

CATALOG_WRITE_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}
MAX_BULK_ITEMS = 500
DEFAULT_STOCK_UOM = "Box"


def _assert_can_manage_products():
	if not set(frappe.get_roles(frappe.session.user)) & CATALOG_WRITE_ROLES:
		frappe.throw(_("Only Purchase or Management can manage the item master."), frappe.PermissionError)


MAX_ALTERNATIVES = 20


def _alt_items_from(forward: list[str], reverse: list[str]) -> list[str]:
	"""The alternatives an item has, in the order they were added: the ones it points at first, then the
	items that point back at it through a two-way link. One item can appear in both lists."""
	return list(dict.fromkeys([*forward, *reverse]))


def _get_alt_items(item_code: str) -> list[str]:
	forward = frappe.get_all(
		"Item Alternative", filters={"item_code": item_code}, pluck="alternative_item_code", order_by="creation asc"
	)
	reverse = frappe.get_all(
		"Item Alternative",
		filters={"alternative_item_code": item_code, "two_way": 1},
		pluck="item_code",
		order_by="creation asc",
	)
	return _alt_items_from(forward, reverse)


def _get_alt_item(item_code: str) -> str | None:
	"""The first alternative. Kept for the callers that want one (the WhatsApp reply, the sample
	reconciliation) so an item that has several still answers with the one staff added first."""
	alternatives = _get_alt_items(item_code)
	return alternatives[0] if alternatives else None


def _clean_alt_items(item_code: str, alt_item_codes) -> list[str]:
	"""The list a form sent, made safe to store: no blanks, no repeats, never the item itself, only items
	that exist. A caller may send the list as JSON text, which is how a form-encoded request carries it."""
	if isinstance(alt_item_codes, str):
		alt_item_codes = frappe.parse_json(alt_item_codes) if alt_item_codes.strip() else []
	cleaned = []
	for code in alt_item_codes or []:
		code = (code or "").strip()
		if not code or code == item_code or code in cleaned:
			continue
		if not frappe.db.exists("Item", code):
			frappe.throw(_("Unknown alternative item: {0}").format(code), frappe.ValidationError)
		cleaned.append(code)
	if len(cleaned) > MAX_ALTERNATIVES:
		frappe.throw(_("An item can have at most {0} alternatives.").format(MAX_ALTERNATIVES), frappe.ValidationError)
	return cleaned


def _set_alt_items(item_code: str, alt_item_codes):
	"""Makes the item's alternatives exactly this list. Each is its own two-way Item Alternative, which
	ERPNext allows many of per item, so replacing the list is delete-all then add-each."""
	alt_item_codes = _clean_alt_items(item_code, alt_item_codes)
	existing = frappe.get_all(
		"Item Alternative",
		or_filters={"item_code": item_code, "alternative_item_code": item_code},
		pluck="name",
	)
	for name in existing:
		frappe.delete_doc("Item Alternative", name, ignore_permissions=True)

	for alt_item_code in alt_item_codes:
		# ERPNext refuses an Item Alternative unless "Allow Alternative Item" is ticked on the
		# item -- and on the alternative too, since this link is two-way. No item in the
		# Tally-migrated data has it ticked (0 of 4,340), so without this every attempt to set
		# one from the product form failed with "Not allow to set alternative item".
		for code in (item_code, alt_item_code):
			frappe.db.set_value("Item", code, "allow_alternative_item", 1)
		frappe.get_doc(
			{
				"doctype": "Item Alternative",
				"item_code": item_code,
				"alternative_item_code": alt_item_code,
				"two_way": 1,
			}
		).insert(ignore_permissions=True)


_SIMILAR_ITEM_ATTRIBUTES = ("custom_series_ref", "custom_size", "custom_finish", "custom_base_colour")


def _suggest_similar_items(dealer: str, item_code: str, min_matches: int, limit: int = 2) -> list[dict]:
	"""comms' "smarter alternative suggestions" backlog item: when no staff-curated
	Item Alternative link exists at all (_get_alt_item above returns None), this is
	the fallback -- other items in `dealer`'s own orderable catalog (catalog_for,
	the same visibility boundary the configured-link case already uses) ranked by
	how many of _SIMILAR_ITEM_ATTRIBUTES they share with item_code. custom_series_ref
	(the real link to the Series master) is used rather than custom_series (its
	derived free-text label) specifically so "same series" means the same master,
	not two items that happen to have an identical label string.

	Deterministic attribute matching, the same spirit as resolve_item_by_name's own
	fuzzy name matching below -- just applied to item *attributes* instead of item
	*names* -- never an LLM guessing at "looks similar" (that's the explicitly later,
	separate BRD C.12.5 Wave 2 visual-similarity feature, not this one). min_matches
	is the confidence bar: an item sharing only one attribute with nothing else in
	common is a weak suggestion, not a confident one, so it's a per-site WhatsApp
	Settings threshold (comms.api._smart_alt_min_matches), not a number picked once
	here for every catalog's own tagging density. Returns [] (never raises) whenever
	the source item has nothing to match on at all, or nothing in the dealer's own
	catalog clears the bar -- "no suggestion" over a weak one, same posture every
	other matching function in this module already takes.

	Only considers candidates with real on-hand stock, same reasoning
	_alt_item_suggestion already applies to the single-configured-link case:
	suggesting another dead end isn't a suggestion at all."""
	source = frappe.db.get_value("Item", item_code, _SIMILAR_ITEM_ATTRIBUTES, as_dict=True)
	if not source:
		return []
	source_attrs = {attr: value for attr, value in source.items() if value}
	if not source_attrs:
		return []

	from dms_erp.catalog.dealer_catalog_api import catalog_for
	from dms_erp.warehouse.utils import total_stock_for_item

	candidate_codes = [code for code in catalog_for(dealer) if code != item_code]
	if not candidate_codes:
		return []

	candidates = frappe.get_all(
		"Item",
		filters={"name": ["in", candidate_codes], "disabled": 0},
		fields=["name", "item_name", *_SIMILAR_ITEM_ATTRIBUTES],
	)

	ranked = []
	for candidate in candidates:
		matches = sum(1 for attr, value in source_attrs.items() if candidate.get(attr) == value)
		if matches >= min_matches and total_stock_for_item(candidate.name) > 0:
			ranked.append((matches, candidate))

	ranked.sort(key=lambda pair: (-pair[0], pair[1].item_name or ""))
	return [{"id": candidate.name, "name": candidate.item_name} for _matches, candidate in ranked[: max(limit, 0)]]


def _dealer_catalog_vocabulary(dealer: str) -> dict:
	"""comms' "consultative clarifying questions" backlog item: the real Item Group/
	size/finish values actually present in `dealer`'s own orderable catalog
	(catalog_for, the same visibility boundary _suggest_similar_items/_get_alt_item
	already use) -- never a fixed/global list, so a clarifying question (and the
	filtered search answering it) only ever offers or matches against something
	this dealer can actually order. Deliberately scoped per-dealer rather than
	catalog-wide: two dealers with different assigned catalogs should be offered
	different categories, same as every other dealer-scoped read in this module.

	Returns {"groups": [...], "sizes": [...], "finishes": [...]}, each sorted and
	deduplicated; all three empty for a dealer with no catalog at all (never a
	throw -- an empty catalog is routine, not an error, same convention as every
	other early return in this module)."""
	from dms_erp.catalog.dealer_catalog_api import catalog_for

	codes = catalog_for(dealer)
	if not codes:
		return {"groups": [], "sizes": [], "finishes": []}
	rows = frappe.get_all("Item", filters={"name": ["in", codes]}, fields=["item_group", "custom_size", "custom_finish"])
	return {
		"groups": sorted({row.item_group for row in rows if row.item_group}),
		"sizes": sorted({row.custom_size for row in rows if row.custom_size}),
		"finishes": sorted({row.custom_finish for row in rows if row.custom_finish}),
	}


def _set_alt_item(item_code: str, alt_item_code: str | None):
	_set_alt_items(item_code, [alt_item_code] if alt_item_code else [])


def _apply_series_defaults(series_ref, finish, pieces_per_box, sqft_per_box, weight_per_box_kg):
	"""BRD C.1.1: a Series is the central master an Item is created against.
	Explicit attribute values passed to create_product still win over the Series'
	own — a Series only fills in what the caller left unset (falsy) for those.
	The series label itself and both thresholds have no caller-supplied override
	at all: they always come straight from the Series, so the label can never
	drift out of sync with the master it's linked to (mirrors ERPNext's own
	"fetch_from" convention for link-derived display fields)."""
	bulk_qty_threshold = 0
	retail_qty_threshold = 0
	series_label = None
	if series_ref:
		series_doc = frappe.get_doc("Product Series", series_ref)
		finish = finish or series_doc.finish
		series_label = series_doc.series_name
		pieces_per_box = pieces_per_box or series_doc.pieces_per_box
		sqft_per_box = sqft_per_box or series_doc.sqft_per_box
		weight_per_box_kg = weight_per_box_kg or series_doc.weight_per_box_kg
		bulk_qty_threshold = series_doc.bulk_qty_threshold
		retail_qty_threshold = series_doc.retail_qty_threshold
	return finish, series_label, pieces_per_box, sqft_per_box, weight_per_box_kg, bulk_qty_threshold, retail_qty_threshold


def _serialize_image(row) -> dict:
	return {"image": row.image, "imageType": row.image_type, "isPrimary": bool(row.is_primary)}


def _serialize(item_doc: "frappe.model.document.Document") -> dict:
	status = item_doc.custom_discontinuation_status or "Active"
	transit_stock = in_transit_for_item(item_doc.name)
	alt_ids = _get_alt_items(item_doc.name)
	return {
		"id": item_doc.name,
		"code": item_doc.item_code,
		"name": item_doc.item_name,
		"size": item_doc.custom_size,
		"thickness": item_doc.get("custom_thickness"),
		"finish": item_doc.custom_finish,
		"color": item_doc.custom_color,
		# BRD C.1.2 -- Colour (above) and Base Colour, the broad family.
		"baseColour": item_doc.get("custom_base_colour"),
		"reorderFrequency": item_doc.get("custom_reorder_frequency") or None,
		# .get(), not attribute access: a site that has this code but hasn't run `bench migrate`
		# yet lacks these Custom Fields, and a plain attribute read there turns every product
		# list/detail call into a 500. The values just come back empty until it's migrated.
		"colourAttribute1": item_doc.get("custom_colour_attribute_1"),
		"colourAttribute2": item_doc.get("custom_colour_attribute_2"),
		"designAttribute1": item_doc.get("custom_design_attribute_1"),
		"designAttribute2": item_doc.get("custom_design_attribute_2"),
		"series": item_doc.custom_series,
		"seriesRef": item_doc.custom_series_ref,
		"bulkQtyThreshold": item_doc.custom_bulk_qty_threshold,
		"retailQtyThreshold": item_doc.custom_retail_qty_threshold,
		"category": item_doc.item_group,
		"swatch": item_doc.custom_swatch_color,
		# Total on-hand qty across every bay, now that Phase 3 (Warehouse) exists. `bay`
		# stays a placeholder — a real item can be split across several bays (see
		# stock_api.list_stock for the per-bay breakdown), which this flat singular
		# field from the frontend's Product type can't represent on its own.
		"stockQty": total_stock_for_item(item_doc.name),
		# Client finding "stock accuracy" -- the dealer-facing "available" number; excludes
		# damage/insurance-claim and display-bay stock (see warehouse.utils for why), and now
		# (BRD C.3.1) whatever's already committed to another dealer's own open order too --
		# stockQty above stays the genuine physical total for staff/warehouse/reorder uses.
		"availableStockQty": available_to_promise(item_doc.name),
		# BRD C.3.2 -- "Transit Warehouse": not real stock, never added to
		# availableStockQty above -- just visibility into what's already on an
		# open Purchase Order for this item, so staff/dealers see "more is
		# coming" instead of a dead-end "out of stock". None/None (not 0/today)
		# when nothing's in transit.
		"inTransitQty": transit_stock.get("qty") if transit_stock else None,
		"inTransitEta": transit_stock.get("eta") if transit_stock else None,
		"bay": "—",
		# Last-sold comes from Phase 5 (Sales) — stubbed for now.
		"lastSoldDays": 0,
		"dealerPrice": pricing_api.get_dealer_price(item_doc.name),
		"status": status,
		"statusLabel": status_label(status),
		"isReorderable": is_reorderable(status),
		"isSellable": is_sellable(status),
		"piecesPerBox": item_doc.custom_pieces_per_box,
		"stockUom": item_doc.stock_uom,
		"sqftPerBox": item_doc.custom_sqft_per_box,
		"weightPerBoxKg": item_doc.custom_weight_per_box_kg,
		"heightMm": item_doc.get("custom_height_mm"),
		"widthMm": item_doc.get("custom_width_mm"),
		"boxThicknessMm": item_doc.get("custom_box_thickness_mm"),
		"packingType": item_doc.get("custom_packing_type"),
		"boxThicknessAdjustmentMm": item_doc.get("custom_box_thickness_adjustment_mm"),
		# BRD D.2 -- the item's own custom_default_supplier if set, else its Series'
		# supplier (see catalog.utils.item_default_supplier).
		"defaultSupplier": item_default_supplier(item_doc.name),
		"leadTimeDays": item_doc.lead_time_days,
		# BRD C.4.2 -- the floor this item itself carries; falls back to its Supplier's,
		# then the company-wide default, when 0/unset (see purchase.utils.resolve_moq).
		"moq": item_doc.custom_moq or 0,
		"productionMoq": item_doc.custom_production_moq or 0,
		"altItemId": alt_ids[0] if alt_ids else None,
		"altItemIds": alt_ids,
		"dealerCodes": dealer_codes.of_item(item_doc),
		"images": [_serialize_image(row) for row in item_doc.custom_images],
		# gst_hsn_code isn't a dms_erp field at all -- it's added to Item by the
		# india_compliance app when installed (mandatory there for GST invoicing
		# on Indian sites). getattr() rather than direct access since the field
		# simply doesn't exist in the doc's meta on a site without that app.
		"hsnCode": getattr(item_doc, "gst_hsn_code", None),
	}


def _product_filters(
	dealer: str | None,
	search: str | None,
	category: str | None = None,
	status: str | None = None,
	supplier: str | None = None,
	color: str | None = None,
	colour_attribute_1: str | None = None,
	colour_attribute_2: str | None = None,
	design_attribute_1: str | None = None,
	design_attribute_2: str | None = None,
) -> dict:
	from dms_erp.catalog.dealer_catalog_api import catalog_for

	filters = {}
	if search:
		filters["item_name"] = ["like", f"%{search}%"]
	if category:
		filters["item_group"] = category
	if status:
		filters["custom_discontinuation_status"] = status
	# ISS-2026-00632 -- colour/design attributes filterable alongside category/status,
	# both here (staff Products list) and in dealer_portal_api.get_catalog.
	if color:
		filters["custom_color"] = color
	if colour_attribute_1:
		filters["custom_colour_attribute_1"] = colour_attribute_1
	if colour_attribute_2:
		filters["custom_colour_attribute_2"] = colour_attribute_2
	if design_attribute_1:
		filters["custom_design_attribute_1"] = design_attribute_1
	if design_attribute_2:
		filters["custom_design_attribute_2"] = design_attribute_2

	# dealer and supplier can only be expressed as explicit item-code lists (dealer
	# via catalog_for; supplier via Item Price Proposal -- name==item, autoname
	# "field:item", so plucking Item Price Proposal.name for that supplier already
	# gives item codes directly, no join needed). Both given at once must intersect,
	# not overwrite one another -- an empty result is a real "nothing matches", not
	# "no filter", so it's given a sentinel that matches no real item code rather
	# than an empty ["in", []] (Frappe doesn't guarantee that shape short-circuits).
	id_restrictions = []
	if dealer:
		id_restrictions.append(set(catalog_for(dealer)))
	if supplier:
		id_restrictions.append(set(frappe.get_all("Item Price Proposal", filters={"supplier": supplier}, pluck="name")))
	if id_restrictions:
		filters["name"] = ["in", list(set.intersection(*id_restrictions)) or [""]]

	return filters


def list_all_products(
	dealer: str | None = None,
	search: str | None = None,
	category: str | None = None,
	status: str | None = None,
	supplier: str | None = None,
	color: str | None = None,
	colour_attribute_1: str | None = None,
	colour_attribute_2: str | None = None,
	design_attribute_1: str | None = None,
	design_attribute_2: str | None = None,
) -> list[dict]:
	"""Unpaginated -- for internal callers (reports) that need the full result set,
	not a page of it. list_products (the whitelisted endpoint) is the paginated one."""
	filters = _product_filters(
		dealer, search, category, status, supplier, color, colour_attribute_1, colour_attribute_2, design_attribute_1, design_attribute_2
	)
	codes = frappe.get_all("Item", filters=filters, pluck="name", order_by="item_code asc")
	return _serialize_many(codes)


@frappe.whitelist(methods=["GET"])
def list_products(
	dealer: str | None = None,
	search: str | None = None,
	category: str | None = None,
	status: str | None = None,
	supplier: str | None = None,
	color: str | None = None,
	colour_attribute_1: str | None = None,
	colour_attribute_2: str | None = None,
	design_attribute_1: str | None = None,
	design_attribute_2: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	limit, offset = clamp(limit, offset)
	filters = _product_filters(
		dealer, search, category, status, supplier, color, colour_attribute_1, colour_attribute_2, design_attribute_1, design_attribute_2
	)
	total = frappe.db.count("Item", filters=filters)
	codes = frappe.get_all(
		"Item", filters=filters, pluck="name", order_by="item_code asc", limit_start=offset, limit_page_length=limit
	)
	return {
		"items": _serialize_many(codes),
		"total": total,
		"limit": limit,
		"offset": offset,
	}


_BULK_ITEM_FIELDS = (
	"name",
	"item_code",
	"item_name",
	"stock_uom",
	"item_group",
	"lead_time_days",
	"custom_size",
	"custom_thickness",
	"custom_finish",
	"custom_color",
	"custom_base_colour",
	"custom_reorder_frequency",
	"custom_colour_attribute_1",
	"custom_colour_attribute_2",
	"custom_design_attribute_1",
	"custom_design_attribute_2",
	"custom_series",
	"custom_series_ref",
	"custom_bulk_qty_threshold",
	"custom_retail_qty_threshold",
	"custom_swatch_color",
	"custom_discontinuation_status",
	"custom_pieces_per_box",
	"custom_sqft_per_box",
	"custom_weight_per_box_kg",
	"custom_height_mm",
	"custom_width_mm",
	"custom_box_thickness_mm",
	"custom_packing_type",
	"custom_box_thickness_adjustment_mm",
	"custom_default_supplier",
	"custom_moq",
	"custom_production_moq",
	"gst_hsn_code",
)


def _serialize_many(codes: list[str]) -> list[dict]:
	"""The same dict _serialize builds, for many items at once, in a fixed handful of
	queries instead of ~10 per item. The staff app needs the *whole* catalog in memory
	(29 screens share one product store, and pickers/search all work client-side), and
	list_products' one-by-one path took minutes for the ~4,500 Tally-migrated items --
	it was only ever asked for its first page of 20, so every screen silently showed
	20 products. Output must stay key-for-key identical to _serialize (the frontend
	shares one Product type for both); test_api.py's bulk test pins that.

	Item rows come from get_all, which skips Document's numeric casting -- a NULL Int/
	Float column reads as None here but 0 on a loaded doc -- so numeric fields are cast
	the same way BaseDocument does. Fields missing from this site's Item meta (custom
	fields not yet migrated, gst_hsn_code without india_compliance) read as None, same
	as _serialize's .get()/getattr fallbacks."""
	if not codes:
		return []

	meta = frappe.get_meta("Item")
	fields = [f for f in _BULK_ITEM_FIELDS if f in ("name", "item_code") or meta.has_field(f)]
	numeric = {}
	for f in fields:
		df = meta.get_field(f)
		if df and df.fieldtype in ("Int", "Check"):
			numeric[f] = cint
		elif df and df.fieldtype in ("Float", "Currency", "Percent"):
			numeric[f] = flt
	items = {}
	for row in frappe.get_all("Item", filters={"name": ["in", codes]}, fields=fields):
		for f, cast in numeric.items():
			row[f] = cast(row.get(f))
		items[row.name] = row

	stock = {
		r.item_code: float(r.qty or 0)
		for r in frappe.db.sql(
			"select item_code, sum(actual_qty) as qty from `tabBin` where item_code in %s group by item_code",
			(codes,),
			as_dict=True,
		)
	}

	dealer_price = {}
	for r in frappe.get_all(
		"Item Price",
		filters={"item_code": ["in", codes], "price_list": pricing_api.DEALER_PRICE_LIST},
		fields=["item_code", "price_list_rate"],
		# Newest *modified* first, which is the row get_dealer_price (and so the one-item serializer) reads.
		# It was ordered by creation, so an item with two rates on the list could show one rate in a list
		# and another on its own page.
		order_by="modified desc",
	):
		dealer_price.setdefault(r.item_code, r.price_list_rate)

	series_refs = {row.custom_series_ref for row in items.values() if row.get("custom_series_ref")}
	series_supplier = (
		dict(frappe.get_all("Product Series", filters={"name": ["in", list(series_refs)]}, fields=["name", "supplier"], as_list=True))
		if series_refs
		else {}
	)

	alt_forward, alt_reverse = {}, {}  # item -> [alternatives], oldest first
	for r in frappe.get_all(
		"Item Alternative",
		or_filters={"item_code": ["in", codes], "alternative_item_code": ["in", codes]},
		fields=["item_code", "alternative_item_code", "two_way"],
		order_by="creation asc",
	):
		alt_forward.setdefault(r.item_code, []).append(r.alternative_item_code)
		if r.two_way:
			alt_reverse.setdefault(r.alternative_item_code, []).append(r.item_code)

	def alt_ids_of(code):
		return _alt_items_from(alt_forward.get(code, []), alt_reverse.get(code, []))

	codes_by_item, images = dealer_codes.of_items(codes), {}
	for r in frappe.get_all(
		"Product Image",
		filters={"parent": ["in", codes], "parenttype": "Item", "parentfield": "custom_images"},
		fields=["parent", "image", "image_type", "is_primary"],
		order_by="idx asc",
	):
		images.setdefault(r.parent, []).append(_serialize_image(r))

	# Resolved once for the whole call, not per item -- same "fixed handful of queries"
	# mandate as everything else in this function; a per-item status_label() call here
	# would reintroduce exactly the N-query blowup this function exists to avoid.
	label_map = {s: status_label(s) for s in DISCONTINUATION_STATUSES}

	# Availability and what is on order, for every item in two stock queries and one read of the open PO
	# lines. These two were missing from this function while _serialize carried them, which is why the
	# paginated list could not use it: the per-item form read every open PO line once per product.
	available = available_to_promise_for_items(codes)
	in_transit = in_transit_for_items(codes)

	out = []
	for code in codes:
		row = items.get(code)
		if not row:
			continue
		status = row.get("custom_discontinuation_status") or "Active"
		out.append(
			{
				"id": row.name,
				"code": row.item_code,
				"name": row.item_name,
				"size": row.get("custom_size"),
				"thickness": row.get("custom_thickness"),
				"finish": row.get("custom_finish"),
				"color": row.get("custom_color"),
				"baseColour": row.get("custom_base_colour"),
				"reorderFrequency": row.get("custom_reorder_frequency") or None,
				"colourAttribute1": row.get("custom_colour_attribute_1"),
				"colourAttribute2": row.get("custom_colour_attribute_2"),
				"designAttribute1": row.get("custom_design_attribute_1"),
				"designAttribute2": row.get("custom_design_attribute_2"),
				"series": row.get("custom_series"),
				"seriesRef": row.get("custom_series_ref"),
				"bulkQtyThreshold": row.get("custom_bulk_qty_threshold"),
				"retailQtyThreshold": row.get("custom_retail_qty_threshold"),
				"category": row.item_group,
				"swatch": row.get("custom_swatch_color"),
				"stockQty": stock.get(code, 0.0),
				"availableStockQty": available.get(code, 0.0),
				"inTransitQty": in_transit[code]["qty"] if in_transit.get(code) else None,
				"inTransitEta": in_transit[code]["eta"] if in_transit.get(code) else None,
				"bay": "—",
				"lastSoldDays": 0,
				"dealerPrice": dealer_price.get(code),
				"status": status,
				"statusLabel": label_map[status],
				"isReorderable": is_reorderable(status),
				"isSellable": is_sellable(status),
				"piecesPerBox": row.get("custom_pieces_per_box"),
				"stockUom": row.get("stock_uom"),
				"sqftPerBox": row.get("custom_sqft_per_box"),
				"weightPerBoxKg": row.get("custom_weight_per_box_kg"),
				"heightMm": row.get("custom_height_mm"),
				"widthMm": row.get("custom_width_mm"),
				"boxThicknessMm": row.get("custom_box_thickness_mm"),
				"packingType": row.get("custom_packing_type"),
				"boxThicknessAdjustmentMm": row.get("custom_box_thickness_adjustment_mm"),
				"defaultSupplier": row.get("custom_default_supplier")
				or (series_supplier.get(row.custom_series_ref) if row.get("custom_series_ref") else None),
				"leadTimeDays": row.lead_time_days,
				"moq": row.get("custom_moq") or 0,
				"productionMoq": row.get("custom_production_moq") or 0,
				"altItemId": (alt_ids_of(code) or [None])[0],
				"altItemIds": alt_ids_of(code),
				"dealerCodes": codes_by_item.get(code, []),
				"images": images.get(code, []),
				"hsnCode": row.get("gst_hsn_code"),
			}
		)
	return out


@frappe.whitelist(methods=["GET"])
def list_all_products_bulk(
	search: str | None = None,
	category: str | None = None,
	status: str | None = None,
	supplier: str | None = None,
):
	"""Every matching product in one response, for the staff app's shared product
	store (see _serialize_many for why that store needs the whole catalog, not a
	page). Unpaginated on purpose -- list_products stays the paginated endpoint for
	anything that genuinely wants pages."""
	filters = _product_filters(None, search, category, status, supplier)
	codes = frappe.get_all("Item", filters=filters, pluck="name", order_by="item_code asc")
	return _serialize_many(codes)


def _orderable_conditions(dealer: str) -> tuple[list[str], dict]:
	"""WHERE conditions (on `tabItem` aliased `i`) for "an item this dealer can be quoted or sold":
	what has been switched on for the dealer in their Dealer Catalog (nothing, for a dealer with
	none), minus anything not sellable (Pulled Back) or malformed (blank code or name). Same set
	as dealer_catalog_api.catalog_for, resolved in SQL."""
	from dms_erp.auth.api import STAFF_ROLES
	from dms_erp.catalog.utils import _NOT_SELLABLE

	if not set(frappe.get_roles(frappe.session.user)) & set(STAFF_ROLES):
		frappe.throw(_("Only staff can search a dealer's items."), frappe.PermissionError)
	conds = [
		"i.item_code is not null and i.item_code != ''",
		"i.item_name is not null and i.item_name != ''",
		"ifnull(i.custom_discontinuation_status, 'Active') not in %(not_sellable)s",
	]
	params: dict = {"not_sellable": tuple(_NOT_SELLABLE), "dealer": dealer}
	conds.append("i.name in (select item from `tabDealer Catalog Item` where parent = %(dealer)s)")
	return conds, params


@frappe.whitelist(methods=["GET"])
def search_orderable_items(dealer: str, search: str | None = None, limit: int = 20, offset: int = 0):
	"""One page of the items a dealer can be quoted or sold, for the staff app's "Add item" pickers.
	The pickers used to take the whole catalog (about 4,500 items) out of the browser's memory, draw
	every one as a row, and search it locally. Only the requested page is built (_serialize_many, a
	fixed handful of queries). `search` is every word matched against code, name and series."""
	limit, offset = clamp(limit, offset)
	conds, params = _orderable_conditions(dealer)
	for n, word in enumerate(w for w in (search or "").split() if w):
		key = f"w{n}"
		params[key] = f"%{word}%"
		conds.append(
			f"(i.item_code like %({key})s or i.item_name like %({key})s or i.custom_series like %({key})s)"
		)
	where = " and ".join(conds)

	total = frappe.db.sql(f"select count(*) from `tabItem` i where {where}", params)[0][0]
	codes = frappe.db.sql(
		f"select i.name from `tabItem` i where {where} order by i.item_code asc limit %(limit)s offset %(offset)s",
		{**params, "limit": limit, "offset": offset},
		pluck=True,
	)
	return {"items": _serialize_many(codes), "total": total, "limit": limit, "offset": offset}


@frappe.whitelist(methods=["POST"])
def resolve_orderable_codes(dealer: str, codes: list[str] | str):
	"""The items for a pasted list of item codes (Orders -> Add item -> Bulk add), looked up on
	the server instead of in a copy of the whole catalog held in the browser. Exact code match
	(case-insensitive), restricted to what this dealer can be sold; a code that isn't returned
	is "not found" for that dealer. Up to 1,000 codes."""
	codes = frappe.parse_json(codes) if isinstance(codes, str) else codes
	wanted = sorted({str(c).strip() for c in (codes or []) if str(c).strip()})[:1000]
	if not wanted:
		return []
	conds, params = _orderable_conditions(dealer)
	conds.append("i.item_code in %(wanted)s")
	params["wanted"] = tuple(wanted)
	names = frappe.db.sql(
		f"select i.name from `tabItem` i where {' and '.join(conds)} order by i.item_code asc", params, pluck=True
	)
	return _serialize_many(names)


@frappe.whitelist(methods=["GET"])
def get_item_prices(item: str) -> list[dict]:
	"""Every selling Price List rate this item has -- the Tally-migrated lists
	(e.g. a party-specific list a dealer is tagged to via Customer.default_price_list)
	as well as the three tier lists -- view-only, for the item page and the pricing
	screen. get_dealer_tier_prices only ever covered the three tier lists, so a rate
	that actually bills a tagged dealer was invisible anywhere in the staff app."""
	frappe.get_doc("Item", item)  # 404s an unknown item rather than returning [].
	# Keyed off the Price List's own selling flag, not the copy on each Item Price row --
	# rows bulk-imported from Tally aren't guaranteed to carry it.
	selling_lists = frappe.get_all("Price List", filters={"selling": 1}, pluck="name")
	if not selling_lists:
		return []
	rows = frappe.get_all(
		"Item Price",
		filters={"item_code": item, "price_list": ["in", selling_lists]},
		fields=["price_list", "price_list_rate", "currency", "uom", "valid_from", "creation"],
		order_by="price_list asc, creation desc",
	)
	seen, out = set(), []
	for r in rows:
		if r.price_list in seen:
			continue
		seen.add(r.price_list)
		out.append(
			{
				"priceList": r.price_list,
				"rate": r.price_list_rate,
				"currency": r.currency,
				"uom": r.uom,
				"validFrom": r.valid_from,
			}
		)
	return out


@frappe.whitelist(methods=["GET"])
def get_product(item: str):
	return _serialize(frappe.get_doc("Item", item))


@frappe.whitelist(methods=["GET"])
def get_excluded_stock(item: str) -> list[dict]:
	"""Client finding "stock accuracy" -- the "View more" breakdown behind availableStockQty:
	what's sitting in a damage/insurance-claim or display bay for this item, which
	availableStockQty (and therefore the dealer portal's "available" number) already
	excludes. Read-only, no role gate -- same convention as get_product itself; a dealer
	session reaches this through dealer_portal_api's own delegation."""
	from dms_erp.warehouse.utils import excluded_stock_for_item

	return excluded_stock_for_item(item)


@frappe.whitelist(methods=["GET"])
def get_reserved_stock(item: str) -> list[dict]:
	"""BRD C.3.1 -- staff-only breakdown behind availableStockQty's own gap vs.
	the physical count: which open Sales Order(s) are holding this item, and how
	much. Deliberately NOT delegated through dealer_portal_api (unlike
	get_excluded_stock above) -- which dealer/order is holding stock is exactly
	the kind of internal detail _dealer_order already strips from every other
	order response a dealer can see."""
	from dms_erp.warehouse.utils import reserving_orders_for_item

	return reserving_orders_for_item(item)


COLOR_DEFAULTS = ["White", "Beige", "Grey", "Black", "Brown"]


@frappe.whitelist(methods=["GET"])
def list_item_colors():
	"""Distinct `custom_color` values already in use across Items, for the item-form
	colour picker (client requirement 8.6 -- dropdown over existing values with an
	inline "create new", same free-text-picker pattern as Series' finish/sub_finish;
	colour has no master doctype of its own either), falling back to a short default
	list so the picker isn't empty on a fresh site."""
	values = frappe.get_all("Item", filters={"custom_color": ["is", "set"]}, pluck="custom_color", distinct=True)
	return sorted(set(values)) or COLOR_DEFAULTS


@frappe.whitelist(methods=["GET"])
def list_item_base_colours():
	"""Distinct Base Colour values in use, for its dropdown-with-create (client requirement
	8.6). Falls back to COLOR_DEFAULTS, which are colour families -- what Base Colour holds."""
	return _distinct_item_values("custom_base_colour") or COLOR_DEFAULTS


@frappe.whitelist(methods=["GET"])
def get_status_label_map() -> dict:
	"""BRD C.10.5 -- the configured label (DMS Catalog Settings) for each of the 5 real
	discontinuation statuses, for screens needing the whole set (filter dropdowns, the
	item edit form) rather than one resolved label already riding on a loaded product
	(_serialize/_serialize_many's own statusLabel key covers that case)."""
	return {s: status_label(s) for s in DISCONTINUATION_STATUSES}


def _distinct_item_values(fieldname: str) -> list[str]:
	"""Same free-text-picker pattern as list_item_colors/list_series_finishes -- distinct
	real values already in use, no fallback defaults (ISS-2026-00632's colour/design
	attributes have no BRD-given example list the way finish/sub_finish or colour do)."""
	values = frappe.get_all("Item", filters={fieldname: ["is", "set"]}, pluck=fieldname, distinct=True)
	return sorted(set(values))


@frappe.whitelist(methods=["GET"])
def list_item_colour_attribute_1():
	return _distinct_item_values("custom_colour_attribute_1")


@frappe.whitelist(methods=["GET"])
def list_item_colour_attribute_2():
	return _distinct_item_values("custom_colour_attribute_2")


@frappe.whitelist(methods=["GET"])
def list_item_design_attribute_1():
	return _distinct_item_values("custom_design_attribute_1")


@frappe.whitelist(methods=["GET"])
def list_item_design_attribute_2():
	return _distinct_item_values("custom_design_attribute_2")


@frappe.whitelist(methods=["POST"])
def create_product(
	code: str,
	name: str,
	category: str,
	supplier: str,
	purchase_cost: float,
	margin_pct: float,
	effective_date,
	series_ref: str | None = None,
	size: str | None = None,
	finish: str | None = None,
	color: str | None = None,
	base_colour: str | None = None,
	reorder_frequency: str | None = None,
	colour_attribute_1: str | None = None,
	colour_attribute_2: str | None = None,
	design_attribute_1: str | None = None,
	design_attribute_2: str | None = None,
	swatch: str | None = None,
	status: str = "Active",
	pieces_per_box: float = 0,
	sqft_per_box: float = 0,
	weight_per_box_kg: float = 0,
	box_thickness_mm: float | None = None,
	packing_type: str | None = None,
	box_thickness_adjustment_mm: float = 0,
	height_mm: float = 0,
	width_mm: float = 0,
	# BRD D.2 — independent of `supplier` above (which is only who this launch price came
	# from): lets Purchase name a different default supplier at creation time, e.g. when
	# the launch quote and the intended ongoing source aren't the same company. Falls back
	# to `supplier` when not given, same as before this param existed.
	default_supplier: str | None = None,
	lead_time_days: int = 0,
	alt_item: str | None = None,
	alt_items: list[str] | str | None = None,
	hsn_code: str | None = None,
	moq: int = 0,
	production_moq: int = 0,
	thickness: str | None = None,
):
	_assert_can_manage_products()

	if status not in DISCONTINUATION_STATUSES:
		frappe.throw(_("Invalid status: {0}").format(status), frappe.ValidationError)

	# BRD C.1.1 — every new item must be created against a Series master; only existing
	# items created before this was enforced are grandfathered without one (see the
	# module docstring). update_product still allows leaving seriesRef unset when
	# editing one of those, since retroactively forcing a choice there is a separate,
	# not-yet-made call.
	if not series_ref or not frappe.db.exists("Product Series", series_ref):
		frappe.throw(_("A Series master is required to create a new item."), frappe.ValidationError)

	# The series label isn't a caller-supplied param at all -- it's always derived from the
	# Series master itself, so it can never drift out of sync with the link (see
	# _apply_series_defaults). Since series_ref is mandatory above, series_label is always set.
	finish, series_label, pieces_per_box, sqft_per_box, weight_per_box_kg, bulk_qty_threshold, retail_qty_threshold = _apply_series_defaults(
		series_ref, finish, pieces_per_box, sqft_per_box, weight_per_box_kg
	)
	# Sheet item -- Height/Width (mm): only derives Sqft per Box when the caller left it
	# unset (0) and both dimensions plus pieces_per_box are known. Never overrides an
	# explicitly supplied sqft_per_box.
	sqft_per_box = sqft_per_box or derive_sqft_per_box(height_mm, width_mm, pieces_per_box) or 0

	# Descriptive attributes the caller left empty come from the Series, like finish above.
	series_doc = frappe.get_cached_doc("Product Series", series_ref)
	size = size or series_doc.get("size")
	thickness = thickness or series_doc.get("thickness")
	color = color or series_doc.get("color")
	base_colour = base_colour or series_doc.get("base_colour")
	colour_attribute_1 = colour_attribute_1 or series_doc.get("colour_attribute_1")
	colour_attribute_2 = colour_attribute_2 or series_doc.get("colour_attribute_2")
	design_attribute_1 = design_attribute_1 or series_doc.get("design_attribute_1")
	design_attribute_2 = design_attribute_2 or series_doc.get("design_attribute_2")

	item = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": code,
			"item_name": name,
			"item_group": category,
			"stock_uom": DEFAULT_STOCK_UOM,
			"is_stock_item": 1,
			"custom_size": size,
			"custom_thickness": thickness,
			"custom_finish": finish,
			"custom_color": color,
			"custom_base_colour": base_colour,
			# BRD C.4.1/D.2 -- item-level reorder frequency, from the Series unless given.
			"custom_reorder_frequency": reorder_frequency
			or frappe.db.get_value("Product Series", series_ref, "reorder_frequency")
			or None,
			"custom_colour_attribute_1": colour_attribute_1,
			"custom_colour_attribute_2": colour_attribute_2,
			"custom_design_attribute_1": design_attribute_1,
			"custom_design_attribute_2": design_attribute_2,
			"custom_series": series_label,
			"custom_series_ref": series_ref,
			"custom_bulk_qty_threshold": bulk_qty_threshold,
			"custom_retail_qty_threshold": retail_qty_threshold,
			"custom_swatch_color": swatch,
			"custom_discontinuation_status": status,
			"custom_pieces_per_box": pieces_per_box,
			"custom_sqft_per_box": sqft_per_box,
			"custom_weight_per_box_kg": weight_per_box_kg,
			"custom_height_mm": height_mm or None,
			"custom_width_mm": width_mm or None,
			"custom_box_thickness_mm": box_thickness_mm or None,
			"custom_packing_type": packing_type or None,
			"custom_box_thickness_adjustment_mm": box_thickness_adjustment_mm or 0,
			# BRD D.2 -- defaults to the launch-pricing supplier when default_supplier isn't
			# given explicitly, so every item created through this endpoint always gets one;
			# Purchase can still re-source it later via update_product's "defaultSupplier" patch.
			"custom_default_supplier": default_supplier or supplier,
			"lead_time_days": lead_time_days,
			"custom_moq": moq,
			"custom_production_moq": production_moq,
			# Only meaningful (and only mandatory) when india_compliance is
			# installed -- harmless to set on a site without it (Frappe just
			# ignores a value for a field that doesn't exist in the doctype's
			# meta on that site).
			"gst_hsn_code": hsn_code,
		}
	)
	item.insert(ignore_permissions=True)

	if alt_items or alt_item:
		_set_alt_items(item.name, alt_items if alt_items else [alt_item])

	# Seeds a Pending price proposal for the launch team to approve — the dealer price
	# only goes live once Purchase/Management calls pricing.approve_price (BRD §7.4),
	# it is never set directly from the item-master form.
	pricing_api.ensure_price_record(item.name, supplier, purchase_cost, margin_pct, effective_date)

	return _serialize(item)


@frappe.whitelist(methods=["POST", "PUT"])
def update_product(item: str, patch: dict):
	_assert_can_manage_products()

	if "status" in patch and patch["status"] not in DISCONTINUATION_STATUSES:
		frappe.throw(_("Invalid status: {0}").format(patch["status"]), frappe.ValidationError)

	# "series" (the display label) is deliberately not in this map -- like create_product, it's
	# never caller-settable directly, only ever derived from seriesRef below, so it can't drift
	# out of sync with the master it's linked to.
	field_map = {
		"name": "item_name",
		"category": "item_group",
		"size": "custom_size",
		"thickness": "custom_thickness",
		"finish": "custom_finish",
		"color": "custom_color",
		"baseColour": "custom_base_colour",
		"reorderFrequency": "custom_reorder_frequency",
		"colourAttribute1": "custom_colour_attribute_1",
		"colourAttribute2": "custom_colour_attribute_2",
		"designAttribute1": "custom_design_attribute_1",
		"designAttribute2": "custom_design_attribute_2",
		"swatch": "custom_swatch_color",
		"status": "custom_discontinuation_status",
		"piecesPerBox": "custom_pieces_per_box",
		"sqftPerBox": "custom_sqft_per_box",
		"weightPerBoxKg": "custom_weight_per_box_kg",
		"heightMm": "custom_height_mm",
		"widthMm": "custom_width_mm",
		"boxThicknessMm": "custom_box_thickness_mm",
		"packingType": "custom_packing_type",
		"boxThicknessAdjustmentMm": "custom_box_thickness_adjustment_mm",
		"leadTimeDays": "lead_time_days",
		"hsnCode": "gst_hsn_code",
		"images": "custom_images",
		"seriesRef": "custom_series_ref",
		"bulkQtyThreshold": "custom_bulk_qty_threshold",
		"retailQtyThreshold": "custom_retail_qty_threshold",
		"defaultSupplier": "custom_default_supplier",
		"moq": "custom_moq",
		"productionMoq": "custom_production_moq",
	}

	if "seriesRef" in patch and patch["seriesRef"] and not frappe.db.exists("Product Series", patch["seriesRef"]):
		frappe.throw(_("Unknown Series master: {0}").format(patch["seriesRef"]), frappe.ValidationError)

	doc = frappe.get_doc("Item", item)
	alt_change = None
	for key, value in patch.items():
		if key in ("altItemId", "altItemIds"):
			# Applied after the save below: _set_alt_item ticks "Allow Alternative Item" on this
			# item, and doing that first would be undone (or hit a timestamp conflict) when
			# doc.save() writes back the copy loaded above.
			alt_change = (value if key == "altItemIds" else ([value] if value else []),)
			continue
		if key == "dealerCodes":
			dealer_codes.replace(doc, value)
			continue
		fieldname = field_map.get(key)
		if fieldname:
			doc.set(fieldname, value)

	if "seriesRef" in patch and patch["seriesRef"]:
		doc.custom_series = frappe.db.get_value("Product Series", patch["seriesRef"], "series_name")

	# Checked before saving anything, so a refused price change doesn't leave the
	# rest of the edit half-applied.
	new_price = _dealer_price_change(doc.name, patch.get("dealerPrice"))

	doc.save(ignore_permissions=True)

	if alt_change is not None:
		_set_alt_items(doc.name, alt_change[0])
		doc.reload()

	if new_price is not None:
		_update_dealer_price(doc.name, new_price)

	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def set_packing_type(items: list[str] | str, packing_type: str | None = None):
	"""Tag many items with one packing type (blank puts them back on the default) and work their box
	thickness out again. Written straight to the item rather than through a full save: a save runs every
	validation on the item, and one old item missing an unrelated field (an HSN code, say) would then
	block a tagging it has nothing to do with. Returns what changed and which items could not be done."""
	_assert_can_manage_products()
	items = frappe.parse_json(items) if isinstance(items, str) else items
	if len(items) > MAX_BULK_ITEMS:
		frappe.throw(_("Send at most {0} items at a time.").format(MAX_BULK_ITEMS), frappe.ValidationError)
	if packing_type and not frappe.db.exists("Packing Type", packing_type):
		frappe.throw(_("Unknown packing type: {0}").format(packing_type), frappe.ValidationError)

	updated, failed = 0, []
	for name in items:
		try:
			doc = frappe.get_doc("Item", name)
			doc.custom_packing_type = packing_type or None
			apply_box_thickness(doc)
			frappe.db.set_value(
				"Item",
				name,
				{"custom_packing_type": doc.custom_packing_type, "custom_box_thickness_mm": doc.custom_box_thickness_mm},
			)
			updated += 1
		except Exception as e:  # noqa: BLE001 -- one bad item must not stop the rest; it is reported back
			failed.append({"item": name, "error": str(e)})
	return {"updated": updated, "failed": failed}


def _dealer_price_change(item: str, value) -> float | None:
	"""The product form's Dealer price box. It used to be silently dropped by
	update_product, so staff saw their new price "not save". Returns the new rate
	when it actually differs from the live "Dealer" price, else None -- so an
	ordinary edit that leaves the price alone still saves for someone without a
	pricing role. A real change is a pricing change and needs a pricing role
	(pricing_api.PRICING_WRITE_ROLES), not just product edit rights."""
	if value in (None, ""):
		return None
	rate = flt(value)
	if rate <= 0:
		frappe.throw(_("Dealer price must be greater than zero."), frappe.ValidationError)
	if flt(pricing_api.get_dealer_price(item)) == rate:
		return None
	pricing_api._assert_can_manage_pricing()
	return rate


def _update_dealer_price(item: str, rate: float):
	"""With an Item Price Proposal, goes through approve_price, which keeps the price
	history and republishes Series tier rates, same as approving on the Pricing
	screen. Tally-migrated items have no proposal, so they get the "Dealer" Item
	Price set directly."""
	if frappe.db.exists("Item Price Proposal", item):
		pricing_api.approve_price(item, rate, reason="Changed from the product form")
	else:
		pricing_api.set_dealer_price(item, rate)


@frappe.whitelist(methods=["POST"])
def upload_product_image(item: str, image_type: str = "Product", is_primary: str | int | bool = False):
	"""BRD D.4 item image gallery — multipart upload (form field "file"), saved as a
	real Frappe File attached to the Item, then appended as a new row on
	custom_images. update_product's images patch already lets a caller replace the
	whole gallery at once with URLs it already has; this is the missing write path
	that actually gets a browser-picked file onto the server and into a URL in the
	first place, one row at a time rather than round-tripping the whole array."""
	_assert_can_manage_products()

	if "file" not in frappe.request.files:
		frappe.throw(_("No file uploaded."), frappe.ValidationError)
	if image_type not in {"Product", "Application", "Additional"}:
		frappe.throw(_("Invalid image_type: {0}").format(image_type), frappe.ValidationError)

	from frappe.utils.file_manager import save_file

	uploaded = frappe.request.files["file"]
	file_doc = save_file(uploaded.filename, uploaded.stream.read(), "Item", item, is_private=0)

	# multipart/form-data always arrives as a string (not JSON-typed) -- parsed
	# leniently rather than relying on frappe's whitelist arg coercion for this.
	is_primary_flag = str(is_primary).strip().lower() in {"1", "true", "yes"}

	doc = frappe.get_doc("Item", item)
	doc.append("custom_images", {"image": file_doc.file_url, "image_type": image_type, "is_primary": 1 if is_primary_flag else 0})
	doc.save(ignore_permissions=True)

	return _serialize(doc)


@frappe.whitelist(methods=["POST", "DELETE"])
def remove_product_image(item: str, image: str):
	"""Drops one row from the gallery by its file URL — the uploaded File document
	itself is left alone (same "detach, don't delete the underlying file" choice
	Frappe's own attachment UI makes) since other records could in principle still
	reference it."""
	_assert_can_manage_products()

	doc = frappe.get_doc("Item", item)
	doc.custom_images = [row for row in doc.custom_images if row.image != image]
	doc.save(ignore_permissions=True)

	return _serialize(doc)


@frappe.whitelist(methods=["GET"])
def resolve_dealer_code(dealer: str, code: str) -> dict | None:
	"""BRD C.1.5/D.4: resolve a dealer's own customer_item_code back to the Item it
	refers to. The hard prerequisite for the WhatsApp flow and for dealer-app catalog
	gating to mean what the BRD says — a dealer only ever types/scans their own code,
	never the internal item_code. Returns None (not a throw) when the code doesn't
	resolve for that dealer, since "not found" is an expected, routine outcome here
	(a mistyped code), not an error condition."""
	item_code = dealer_codes.item_for(dealer, code)
	if not item_code:
		return None
	return _serialize(frappe.get_doc("Item", item_code))


_MENTION_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*")
# A single token like "GVT6013" (no hyphen, no space -- typed as one word) has no
# natural split point to recover "GVT-6013" from except this common item-code shape:
# a letter run immediately followed by a digit run.
_LETTER_DIGIT_BOUNDARY_RE = re.compile(r"^([A-Za-z]+)(\d[\dA-Za-z]*)$")


def _candidate_variants(s: str) -> set[str]:
	# Dealer codes are conventionally uppercase, but a message typed on a phone
	# keyboard is not -- try both rather than requiring the dealer to match case.
	return {s, s.upper()}


@frappe.whitelist(methods=["GET"])
def resolve_item_mention(dealer: str, text: str) -> dict | None:
	"""Finds a dealer's own item code somewhere inside a free-text message (a WhatsApp
	enquiry, not a bare code lookup like resolve_dealer_code above) — e.g. "GVT 6013
	stock hai kya" should resolve the same as if the dealer had typed "GVT-6013" or
	"GVT6013" alone. Deterministic substring matching only, no fuzzy/NLU matching:
	dealer codes are exact identifiers the dealer chose, not natural language, so
	exact-match candidates generated from the raw text are the right tool here —
	unlike *whether* a message is an availability question at all, which is a
	language-understanding problem this function deliberately doesn't attempt (see
	comms/api.py's inbound-webhook handling for that side of it).

	Returns None (not a throw) when nothing resolves, same convention as
	resolve_dealer_code — "no code found in this text" is routine, not an error."""
	tokens = _MENTION_TOKEN_RE.findall(text or "")
	if not tokens:
		return None

	candidates: list[str] = []
	# Longer, more specific candidates first (adjacent-token pairs, joined the ways a
	# dealer code might actually be split across words: hyphenated, concatenated, or
	# space-separated), then fall back to single tokens.
	for i in range(len(tokens) - 1):
		a, b = tokens[i], tokens[i + 1]
		for pair in (f"{a}-{b}", f"{a}{b}", f"{a} {b}"):
			candidates.extend(_candidate_variants(pair))
	for token in tokens:
		candidates.extend(_candidate_variants(token))
		boundary = _LETTER_DIGIT_BOUNDARY_RE.match(token)
		if boundary:
			candidates.extend(_candidate_variants(f"{boundary.group(1)}-{boundary.group(2)}"))

	seen: set[str] = set()
	for candidate in candidates:
		if candidate in seen:
			continue
		seen.add(candidate)
		item = resolve_dealer_code(dealer, candidate)
		if item:
			return item
	return None


_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z\-]*")

# BRD C.2.1: "a closest-match search (target ~85-90% confidence) is applied; on a
# mismatch or multiple candidates, the user/dealer is prompted to confirm the exact
# code rather than the system guessing (this prevents the variant-confusion errors
# seen in the past, e.g. one finish or sub-type mistaken for another)." A candidate
# below this ratio is a "mismatch" even when it's the only plausible one; a runner-up
# within _AMBIGUOUS_MATCH_GAP of the winner is "multiple candidates" even when the
# winner alone would have cleared the bar -- either case must ask, never guess.
_MIN_SUBSTRING_CHARS = 3
# How many matches the WhatsApp reply lists when a typed word fits several items. A reply is
# one message the dealer reads and answers by typing a code, so it can't list hundreds.
_MAX_LISTED_MATCHES = 8
_CONFIDENT_MATCH_RATIO = 0.85
_AMBIGUOUS_MATCH_GAP = 0.05


def resolve_item_by_name(dealer: str, text: str) -> dict:
	"""Fallback for comms.flow_api.get_item_info, tried only once resolve_item_mention's
	exact private-dealer-code match has already failed. Scoped to
	dealer_catalog_api.browsable_catalog_for(dealer) -- every currently-sellable item,
	not just this dealer's own assigned subset -- not just items they have an Item
	Dealer Code for either: those are two genuinely separate mechanisms (an Item Dealer
	Code is an optional private shorthand code layered on top of browsability), and a
	dealer routinely asks about an item they were never assigned a private code for at
	all. ISS-2026-00644: a dealer can see/ask about ANY sellable item this way, assigned
	or not -- dealer_catalog_api.catalog_for's narrower assigned set is what still gates
	actually *ordering* it (comms.flow_api's WhatsApp order-placement path), not whether
	a dealer can ask about it at all.

	Two matching strategies, tried in order:
	1. Exact, case-insensitive substring containment against the item's own code
	   ("RUSTIC-GREY" inside "PT-4040-RUSTIC-GREY") -- a dealer shortens the real
	   item code at least as often as they type its name, and this needs no fuzzy
	   tolerance since it's already an exact match once case is ignored. Confident
	   only when exactly one item's code contains it -- two or more codes sharing
	   the typed fragment (e.g. "BCH" inside both "BCH-001" and "BCH-002") is
	   BRD C.2.1's "multiple candidates" case, not a free pass to answer with
	   whichever one happened to be first in an unordered query result.
	2. A fuzzy match against the item's name, tolerant of a minor typo ("Royal Glass"
	   for "Royal Glassy") and of the name being wrapped inside a full sentence --
	   often in Hindi/Hinglish, with the item name itself still typed in Latin script
	   ("क्या आप ... Royal Glossy ... सकते हैं?"). Fuzzy-matching that whole sentence
	   against a two-word item name washes the match out with unrelated surrounding
	   text, so this extracts just the Latin-script words and fuzzy-matches short
	   windows of them (1-3 consecutive words -- the shape an item name actually
	   takes) rather than the raw text as one blob; the raw text is still tried too.
	   Every plausible name is ranked (not just the single best), so a close runner-up
	   is never silently thrown away -- see _CONFIDENT_MATCH_RATIO/_AMBIGUOUS_MATCH_GAP.

	comms/api.py's _maybe_auto_reply (the free-text LLM path) only trusts this
	function's "matched" status, as a fallback once resolve_item_mention's exact
	private-code match has failed -- never "ambiguous"/its ranked candidates,
	since there's no dealer turn to ask them to confirm/retype against (unlike
	the menu-driven flow.get_item_info below, which can). There, item_mention is
	an arbitrary phrase pulled out of a longer, unprompted sentence, so even a
	single "matched" hit already carries one LLM guess underneath it; stacking
	ambiguous-candidate guessing on top of that would be guessing twice. Here in
	get_item_info, the dealer's entire reply is a single, deliberate answer to a
	single question, so a close match is worth ranking at all -- though per BRD
	C.2.1, still not worth guessing on when it isn't close enough.

	Returns one of three shapes, discriminated by "status":
	  {"status": "matched", "item": {...}}          -- confident enough to answer directly.
	  {"status": "ambiguous", "candidates": [...]}  -- BRD's "mismatch or multiple
	      candidates" case: the best fuzzy match didn't clear the confidence bar, or a
	      close runner-up exists. Never guesses here -- candidates is the top 1-3
	      plausible items, for the caller to ask the dealer to confirm/retype instead.
	  {"status": "none"}                            -- nothing plausible at all."""
	text = (text or "").strip()
	if not text:
		return {"status": "none"}

	from dms_erp.catalog.dealer_catalog_api import browsable_catalog_for

	item_codes = browsable_catalog_for(dealer)
	if not item_codes:
		return {"status": "none"}
	items = frappe.get_all("Item", filters={"name": ["in", item_codes]}, fields=["name", "item_name"])
	if not items:
		return {"status": "none"}

	upper_text = text.upper()
	# An exact code or name always wins -- typing the full name of one item must not turn
	# into a pick-list just because a longer item name happens to contain it.
	exact = [item for item in items if upper_text in (item.name.upper(), (item.item_name or "").upper())]
	if len(exact) == 1:
		return {"status": "matched", "item": _serialize(frappe.get_doc("Item", exact[0].name))}

	# The typed text appearing anywhere in the item's code OR name. This used to look at
	# the code only, so "royal" -- inside exactly one code but in the NAME of many items --
	# was answered with that one item and the rest never came up. Skipped under 3
	# characters: "a" or "12" would match most of the catalog.
	code_matches = (
		[
			item
			for item in items
			if upper_text in item.name.upper() or upper_text in (item.item_name or "").upper()
		]
		if len(upper_text) >= _MIN_SUBSTRING_CHARS
		else []
	)
	if len(code_matches) == 1:
		return {"status": "matched", "item": _serialize(frappe.get_doc("Item", code_matches[0].name))}
	if len(code_matches) > 1:
		code_matches.sort(key=lambda item: item.name)
		return {
			"status": "ambiguous",
			"candidates": [_serialize(frappe.get_doc("Item", item.name)) for item in code_matches[:_MAX_LISTED_MATCHES]],
			"total": len(code_matches),
		}

	by_lower_name = {item.item_name.lower(): item.name for item in items if item.item_name}
	if not by_lower_name:
		return {"status": "none"}

	words = _LATIN_WORD_RE.findall(text)
	candidate_phrases = {
		" ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, min(i + 4, len(words) + 1))
	}
	candidate_phrases.add(text)  # covers a name that doesn't split cleanly into separate words

	# Every plausible item name's own best score against any candidate phrase -- not
	# just the single overall winner -- so a close runner-up is visible below, rather
	# than being silently overwritten the way a single best_name/best_ratio pair would.
	scores: dict[str, float] = {}
	for phrase in candidate_phrases:
		for match in difflib.get_close_matches(phrase.lower(), by_lower_name.keys(), n=3, cutoff=0.6):
			ratio = difflib.SequenceMatcher(None, phrase.lower(), match).ratio()
			if ratio > scores.get(match, 0.0):
				scores[match] = ratio

	if not scores:
		return {"status": "none"}

	ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
	best_name, best_ratio = ranked[0]
	runner_up_is_close = len(ranked) > 1 and (best_ratio - ranked[1][1]) < _AMBIGUOUS_MATCH_GAP

	if best_ratio < _CONFIDENT_MATCH_RATIO or runner_up_is_close:
		return {
			"status": "ambiguous",
			"candidates": [_serialize(frappe.get_doc("Item", by_lower_name[name])) for name, _ in ranked[:3]],
		}

	return {"status": "matched", "item": _serialize(frappe.get_doc("Item", by_lower_name[best_name]))}


@frappe.whitelist(methods=["GET"])
def list_item_groups(search: str | None = None, limit: int = 20, offset: int = 0):
	# is_group: 0 excludes the root ("All Item Groups") -- catalog/setup.py seeds
	# every category as a leaf under that root, so this is the full, flat list of
	# categories a product form should offer, with no separate detail endpoint
	# needed (there's nothing more to a category than its name and parent).
	limit, offset = clamp(limit, offset)
	filters = {"is_group": 0}
	if search:
		filters["item_group_name"] = ["like", f"%{search}%"]
	total = frappe.db.count("Item Group", filters=filters)
	rows = frappe.get_all(
		"Item Group",
		filters=filters,
		fields=["name", "item_group_name", "parent_item_group"],
		order_by="item_group_name asc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return {
		"items": [
			{"id": r.name, "name": r.item_group_name, "parentItemGroup": r.parent_item_group} for r in rows
		],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def list_categories(search: str | None = None, used_only: bool = False, limit: int = 50, offset: int = 0):
	"""The Categories settings page: every leaf category with how many items and how many
	distinct Series sit in it. A Tally-migrated site has ~1,200 categories of which only
	~650 hold items, so `used_only` hides the empty ones. Counts skip disabled items, matching
	what the product list shows by default. Paginated -- unlike list_item_group_names this
	carries counts, so it is not meant to be fetched whole."""
	limit, offset = clamp(limit, offset)
	filters: dict = {"is_group": 0}
	if search:
		filters["item_group_name"] = ["like", f"%{search}%"]
	if cint(used_only):
		used = frappe.db.sql_list("select distinct item_group from `tabItem` where disabled = 0 and ifnull(item_group, '') != ''")
		filters["name"] = ["in", used or [""]]
	total = frappe.db.count("Item Group", filters=filters)
	rows = frappe.get_all(
		"Item Group",
		filters=filters,
		fields=["name", "item_group_name", "parent_item_group"],
		order_by="item_group_name asc",
		limit_start=offset,
		limit_page_length=limit,
	)
	counts = {}
	if rows:
		for r in frappe.db.sql(
			"""select item_group, count(*) as item_count, count(distinct custom_series_ref) as series_count
			from `tabItem` where disabled = 0 and item_group in %(names)s group by item_group""",
			{"names": [r.name for r in rows]},
			as_dict=True,
		):
			counts[r.item_group] = r
	return {
		"items": [
			{
				"id": r.name,
				"name": r.item_group_name,
				"parentItemGroup": r.parent_item_group,
				"itemCount": counts[r.name].item_count if r.name in counts else 0,
				"seriesCount": counts[r.name].series_count if r.name in counts else 0,
			}
			for r in rows
		],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def list_category_items(category: str, limit: int = 100, offset: int = 0):
	"""The items inside one category, for the Categories page's expandable rows. Disabled
	items are left out, matching the counts list_categories shows. Stock is the sum of the
	item's warehouse quantities, rounded to two places: a fractional-box balance such as
	0.111111 (one piece of a nine-piece box) is noise on screen, not a figure anyone acts on."""
	limit, offset = clamp(limit, offset)
	filters = {"item_group": category, "disabled": 0}
	total = frappe.db.count("Item", filters=filters)
	rows = frappe.get_all(
		"Item",
		filters=filters,
		fields=["name", "item_name", "custom_series_ref", "custom_discontinuation_status"],
		order_by="item_name asc",
		limit_start=offset,
		limit_page_length=limit,
	)
	stock = {}
	if rows:
		for r in frappe.db.sql(
			"select item_code, sum(actual_qty) as qty from `tabBin` where item_code in %(codes)s group by item_code",
			{"codes": [r.name for r in rows]},
			as_dict=True,
		):
			stock[r.item_code] = round(float(r.qty or 0), 2)
	return {
		"items": [
			{
				"code": r.name,
				"name": r.item_name,
				"series": r.custom_series_ref,
				"status": r.custom_discontinuation_status or "Active",
				"stock": stock.get(r.name, 0),
			}
			for r in rows
		],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def list_item_group_names() -> list[str]:
	"""Every leaf category name, unpaginated. The staff app used list_item_groups' first
	page (20) as "all categories", but a Tally-migrated site has ~1,100 of them -- so the
	Dealer Catalogs screen, which built its sections from that list, silently left out
	every item in any other category. Names only, so even 1,100 is a small response."""
	return frappe.get_all("Item Group", filters={"is_group": 0}, pluck="name", order_by="name asc")


@frappe.whitelist(methods=["POST"])
def create_item_group(name: str) -> str:
	"""Client requirement 3.2 / 8.6 -- "every dropdown has 'create new'". A new leaf
	category under the root, the same place catalog/setup.py seeds them."""
	_assert_can_manage_products()
	name = (name or "").strip()
	if not name:
		frappe.throw(_("An item group name is required."), frappe.ValidationError)
	if frappe.db.exists("Item Group", name):
		frappe.throw(_("Item Group {0} already exists.").format(name), frappe.DuplicateEntryError)
	root = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["is", "not set"]}, "name") or "All Item Groups"
	doc = frappe.get_doc({"doctype": "Item Group", "item_group_name": name, "parent_item_group": root, "is_group": 0})
	doc.insert(ignore_permissions=True)
	return doc.name


@frappe.whitelist()
def dealer_item_code_shown() -> bool:
	"""The staff app has no settings screen; it asks this to decide whether to print dealer codes."""
	return dealer_codes.shown()
