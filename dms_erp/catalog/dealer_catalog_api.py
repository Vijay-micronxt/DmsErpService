"""Dealer-specific catalog visibility (BRD §6.4 — "required from go-live").

No ERPNext doctype models per-customer item visibility, so Dealer Catalog is a
genuine custom doctype: one row per dealer (Customer), holding a child table of the
items they're allowed to order. Every dealer starts with EVERY item enabled (a catalog made when
the customer is created, and each new item added to every catalog; see enable_everything), and
Purchase or Management switch items off per dealer or per category. DMS Sales Settings "Enable
all items for every dealer" turns that default off, and then a dealer with no Dealer Catalog has
nothing enabled. Switching an item on also makes that dealer's code row for it, when the
"Generate Dealer Code" setting is on (catalog.dealer_codes.ensure_rows).

Per the BRD flow, Purchase (and Management) confirm/maintain catalog assignments;
Sales only needs read access (the /inquiries item picker filters against it).

BRD C.1.5: "a dealer can only access items for which a sample has been issued to
that dealer... driven by the dealer's issued-sample list, not a manual assignment."
catalog.sample_api.issue_sample is now that path -- it calls _set_product_visibility
directly the moment a sample is actually issued, so day-to-day visibility follows
sample issuance rather than a separate manual step. set_product_visibility /
set_category_visibility stay whitelisted as Purchase/Management admin overrides
(bulk category grants, manual correction) -- the assignment mechanism itself didn't
change, only what normally drives it.

`is_visible` stays a pure per-dealer assignment check — whether Purchase has opted an
item into this dealer's catalog, independent of the item's own lifecycle (the Dealer
Catalog editor still needs to show/toggle a Pulled Back item that's currently
assigned, so an admin can remove it). `catalog_for` is different: per its own
docstring it's "what a dealer is allowed to inquire/quote for", and a Pulled Back
item can't be quoted for *any* dealer regardless of assignment — so it's filtered by
`catalog.utils.is_sellable` on top of the assignment/fallback logic (Phase 11; this
was previously visibility-only, letting a discontinued item stay in an "effective
catalog" it should never have appeared in).
"""

from html import escape as _esc

import frappe
from frappe import _
from frappe.utils import now_datetime, sbool

from dms_erp.catalog import dealer_codes
from dms_erp.catalog.utils import is_sellable
from dms_erp.pricing.api import get_price_for_dealer

CATALOG_WRITE_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}


def _sellable_item_codes(item_codes: list[str]) -> list[str]:
	"""Client report, 2 Nov 2026 -- a malformed Item (a real document, but with
	item_code/item_name left blank -- bad import or a record created outside the
	normal form) was passing this check since only discontinuation status was
	looked at, and surfaced to a dealer as a blank, nameless "Out of stock" card
	(dealer_portal_api.resolve_code's own exact-code fallback has the same guard
	for the same reason). A real catalog entry always has both set; one that
	doesn't isn't a sellable product regardless of its status field."""
	if not item_codes:
		return []
	rows = frappe.get_all(
		"Item", filters={"name": ["in", item_codes]}, fields=["name", "item_code", "item_name", "custom_discontinuation_status"]
	)
	return [
		r.name
		for r in rows
		if r.item_code and r.item_name and is_sellable(r.custom_discontinuation_status or "Active")
	]


def _assert_can_manage_catalog():
	if not set(frappe.get_roles(frappe.session.user)) & CATALOG_WRITE_ROLES:
		frappe.throw(_("Only Purchase or Management can manage dealer catalogs."), frappe.PermissionError)


def all_items_by_default() -> bool:
	"""DMS Sales Settings "Enable all items for every dealer", on unless a client has switched it off.
	Read from the Singles table because a Check that has never been saved has no row, and
	get_single_value would call that "off" rather than the field's default of on."""
	rows = frappe.db.sql(
		"select value from `tabSingles` where doctype = 'DMS Sales Settings' and field = 'enable_all_items_for_dealers'"
	)
	return True if not rows else bool(frappe.utils.cint(rows[0][0]))


def enable_everything(dealer: str):
	"""A Dealer Catalog holding every item, for a dealer that has none. Items are switched on by default
	(client decision, 30 Dec 2026, reversing the December "everything off" rule), and staff narrow it
	per dealer or per category. It is written as a catalog rather than as a "no catalog means everything"
	fallback because every reader (the staff app, the dealer portal, the WhatsApp flow, the SQL listings)
	already treats a missing catalog as nothing switched on; one real catalog needs none of them changed.
	The old fallback also needed a workaround to avoid a first *hide* leaving a dealer with nothing.

	The rows are bulk-inserted: saving a catalog document inserts its child rows one at a time, and a
	full catalog is thousands of them."""
	if frappe.db.exists("Dealer Catalog", dealer):
		return
	frappe.get_doc({"doctype": "Dealer Catalog", "dealer": dealer, "items": []}).insert(ignore_permissions=True)
	now, user = frappe.utils.now(), frappe.session.user
	frappe.db.bulk_insert(
		"Dealer Catalog Item",
		fields=["name", "owner", "creation", "modified", "modified_by", "docstatus", "idx", "parent", "parenttype", "parentfield", "item"],
		values=[
			(frappe.generate_hash(length=24), user, now, now, user, 0, idx, dealer, "Dealer Catalog", "items", item)
			for idx, item in enumerate(frappe.get_all("Item", pluck="name", order_by="name asc"), start=1)
		],
	)


def on_customer_insert(doc, method=None):
	"""A new dealer starts with every item enabled. A failure here must not stop the customer being
	created: the catalog can be made later (any first edit of it makes one)."""
	if not all_items_by_default():
		return
	try:
		enable_everything(doc.name)
	except Exception:  # noqa: BLE001 -- a catalog that fails to build must not stop the customer being created
		frappe.log_error(title="Dealer catalog default", message=frappe.get_traceback())


def on_item_insert(doc, method=None):
	"""A new item is enabled for every dealer that already has a catalog, in one statement (an item
	import runs this per item, and there is a catalog per dealer). A dealer with no catalog has none
	to add it to, and gets the whole set, this item included, when one is made."""
	if not all_items_by_default():
		return
	user = frappe.session.user
	frappe.db.sql(
		"""insert into `tabDealer Catalog Item`
			(name, owner, creation, modified, modified_by, docstatus, idx, parent, parenttype, parentfield, item)
		select md5(concat(c.name, %(item)s, uuid())), %(user)s, now(6), now(6), %(user)s, 0,
			ifnull((select max(d.idx) from `tabDealer Catalog Item` d where d.parent = c.name), 0) + 1,
			c.name, 'Dealer Catalog', 'items', %(item)s
		from `tabDealer Catalog` c
		where not exists (select 1 from `tabDealer Catalog Item` x where x.parent = c.name and x.item = %(item)s)""",
		{"item": doc.name, "user": user},
	)


def _ensure_catalog(dealer: str) -> None:
	"""The dealer's Dealer Catalog exists afterwards (every item on, or empty, as the default says), without
	loading it. Loading a full catalog pulls ~4,500 child rows into memory."""
	if all_items_by_default():
		enable_everything(dealer)
	if not frappe.db.exists("Dealer Catalog", dealer):
		frappe.get_doc({"doctype": "Dealer Catalog", "dealer": dealer, "items": []}).insert(ignore_permissions=True)


def _add_items(dealer: str, items) -> None:
	"""Switch items on for a dealer by inserting only the rows that are missing. Saving the catalog document
	re-writes every child row, which is thousands once all items are on by default: one tap on an item's switch
	took 5 to 9 seconds and the screen looked as if nothing had happened."""
	items = list(dict.fromkeys(items))
	if not items:
		return
	have = set(frappe.get_all("Dealer Catalog Item", filters={"parent": dealer, "item": ["in", items]}, pluck="item"))
	new = [i for i in items if i not in have]
	if not new:
		return
	idx = frappe.db.sql("select coalesce(max(idx), 0) from `tabDealer Catalog Item` where parent = %s", dealer)[0][0]
	now, user = frappe.utils.now(), frappe.session.user
	frappe.db.bulk_insert(
		"Dealer Catalog Item",
		fields=["name", "owner", "creation", "modified", "modified_by", "docstatus", "idx", "parent", "parenttype", "parentfield", "item"],
		values=[
			(frappe.generate_hash(length=24), user, now, now, user, 0, idx + n, dealer, "Dealer Catalog", "items", item)
			for n, item in enumerate(new, start=1)
		],
	)
	_touch_catalog(dealer)


def _remove_items(dealer: str, items) -> None:
	items = list(dict.fromkeys(items))
	if not items:
		return
	frappe.db.delete("Dealer Catalog Item", {"parent": dealer, "parenttype": "Dealer Catalog", "item": ["in", items]})
	_touch_catalog(dealer)


def _touch_catalog(dealer: str) -> None:
	"""The catalog's own "last changed" moves when its rows do, as it did when the document was saved."""
	frappe.db.set_value("Dealer Catalog", dealer, "modified", frappe.utils.now(), update_modified=False)


@frappe.whitelist(methods=["GET"])
def is_visible(dealer: str, item: str) -> bool:
	return frappe.db.exists("Dealer Catalog Item", {"parent": dealer, "item": item}) is not None


@frappe.whitelist(methods=["GET"])
def catalog_for(dealer: str):
	"""Item codes a dealer is allowed to order/quote for — what has been switched on for
	them, narrowed to currently-sellable items; none for a dealer nothing was switched on
	for. This is the ORDERABLE set; see browsable_catalog_for for the wider, view-only one."""
	assigned = frappe.get_all("Dealer Catalog Item", filters={"parent": dealer}, pluck="item")
	return _sellable_item_codes(assigned)


@frappe.whitelist(methods=["GET"])
def list_catalog_assignments() -> dict:
	"""{dealer: [assigned item codes]} for every dealer that HAS a Dealer Catalog --
	a dealer absent from the map has nothing switched on. One call for every dealer,
	in place of one catalog_for each. Raw assignment, not sellable-filtered: the
	frontend already applies isSellable itself everywhere it builds an orderable list.

	A dealer holding every Item comes back as "*" instead of its codes. With all items on by default
	(30 Dec 2026) the full map was 434 dealers x 4,672 codes, about 2 million strings in one response;
	it failed to load, and the staff app (which treats a failed load as "nothing assigned") showed every
	dealer at 0 assigned and could not order or quote for anyone."""
	# One grouped count over the catalog rows (the Link on `item` already keeps them pointing at real Items), not a
	# join against Item: with every dealer holding every item that table is about 2 million rows, the join took
	# 22 s and the whole call 33 s, which is how long a dealer's catalog page sat on its loading skeleton.
	total_items = frappe.db.count("Item")
	counts = frappe.db.sql("select parent, count(*) from `tabDealer Catalog Item` group by parent")
	out = {parent: "*" for parent, n in counts if n == total_items}
	partial = [parent for parent, n in counts if n != total_items]
	if partial:
		for row in frappe.get_all(
			"Dealer Catalog Item", filters={"parent": ["in", partial]}, fields=["parent", "item"], order_by="parent asc, idx asc"
		):
			out.setdefault(row.parent, []).append(row.item)
	for dealer in frappe.get_all("Dealer Catalog", pluck="name"):
		out.setdefault(dealer, [])
	return out


@frappe.whitelist(methods=["GET"])
def browsable_catalog_for(dealer: str):
	"""ISS-2026-00644 — "dealers can see unassigned items too, but can only inquire,
	not order, on them." Every currently-sellable item in the system, regardless of
	this dealer's own Dealer Catalog assignment: a dealer may always see/inquire on
	any sellable item, but catalog_for's narrower assigned set is still what's
	actually orderable (dealer_portal_api.convert_to_order and comms.flow_api's
	WhatsApp order-placement path both still gate on catalog_for/is_visible)."""
	return _sellable_item_codes(frappe.get_all("Item", pluck="name"))


def _set_product_visibility(dealer: str, item: str, visible: bool) -> dict:
	"""Unguarded core of set_product_visibility -- also called directly by
	catalog.sample_api.issue_sample, whose own DMS Warehouse/Management role check is
	the actual authorization for that path (see this module's docstring).

	Showing an item also generates the dealer's code for it when that setting is on
	(catalog.dealer_codes); hiding one keeps the code. With every item enabled by default, hiding
	from a dealer who has no catalog yet makes the full one first and then removes the item;
	with that default switched off, nothing was on and there is nothing to do."""
	if not visible and not all_items_by_default() and not frappe.db.exists("Dealer Catalog", dealer):
		return {"success": True}
	_ensure_catalog(dealer)
	if visible:
		_add_items(dealer, [item])
	else:
		_remove_items(dealer, [item])

	if visible:
		dealer_codes.ensure_rows(dealer, [item])
	return {"success": True}


@frappe.whitelist(methods=["POST", "PUT"])
def set_product_visibility(dealer: str, item: str, visible: bool):
	_assert_can_manage_catalog()
	return _set_product_visibility(dealer, item, sbool(visible))


@frappe.whitelist(methods=["POST", "PUT"])
def set_category_visibility(dealer: str, item_group: str, visible: bool):
	_assert_can_manage_catalog()
	visible = sbool(visible)

	# Switching a category off for a dealer with no catalog has nothing to undo, unless every item is on by default.
	if not visible and not all_items_by_default() and not frappe.db.exists("Dealer Catalog", dealer):
		return {"success": True}
	_ensure_catalog(dealer)
	category_items = sorted(frappe.get_all("Item", filters={"item_group": item_group}, pluck="name"))
	if visible:
		_add_items(dealer, category_items)
	else:
		_remove_items(dealer, category_items)

	# The dealer-code rows follow, as they do one item at a time (_set_product_visibility).
	if visible:
		dealer_codes.ensure_rows(dealer, sorted(category_items))
	return {"success": True}


@frappe.whitelist(methods=["GET"])
def category_coverage(dealer: str, item_group: str):
	total = frappe.db.count("Item", {"item_group": item_group})
	if not frappe.db.exists("Dealer Catalog", dealer):
		return {"total": total, "visible": 0}

	visible = frappe.db.count(
		"Dealer Catalog Item",
		{"parent": dealer, "item": ["in", frappe.get_all("Item", filters={"item_group": item_group}, pluck="name")]},
	)
	return {"total": total, "visible": visible}


_CATALOG_EXPORT_CSS = """
	body { margin: 0; padding: 24px; font-family: -apple-system, Helvetica, Arial, sans-serif; color: #1b2024; }
	h1 { font-size: 18px; margin: 0 0 2px; }
	.meta { font-size: 12px; color: #545c61; margin: 0 0 20px; }
	table { width: 100%; border-collapse: collapse; font-size: 12px; }
	th, td { border-bottom: 1px solid #dce0df; padding: 8px 10px; text-align: left; vertical-align: middle; }
	th { font-size: 10.5px; text-transform: uppercase; letter-spacing: .04em; color: #545c61; }
	td.price, th.price { text-align: right; white-space: nowrap; }
	td.imgs { width: 1%; }
	.imgs-row { display: flex; flex-wrap: wrap; gap: 6px; width: 260px; }
	figure { margin: 0; display: grid; gap: 2px; justify-items: center; }
	figure img { width: 48px; height: 48px; object-fit: cover; border-radius: 4px; background: #f5f6f5; display: block; }
	figure.main img { width: 72px; height: 72px; }
	figcaption { font-size: 9px; color: #8a9196; text-transform: uppercase; letter-spacing: .04em; }
	.more { align-self: center; font-size: 10px; color: #8a9196; }
	@media print { body { padding: 0; } }
"""


# Shown under each thumbnail so a dealer can tell the room shot from the product shot.
_IMAGE_CAPTIONS = {"Product": "Product", "Application": "Room", "Additional": "More"}
_MAX_EXPORT_IMAGES = 6


def _absolute_file_url(path: str) -> str:
	"""Image paths are stored site-relative (/files/...). The export is opened from the
	staff app, which may live on another host, so a relative path would point there."""
	return frappe.utils.get_url(path) if path.startswith("/") else path


def _images_cell(images: list) -> str:
	if not images:
		return ""
	shown = images[:_MAX_EXPORT_IMAGES]
	figures = []
	for i, img in enumerate(shown):
		caption = _IMAGE_CAPTIONS.get(img.image_type or "", img.image_type or "")
		figures.append(
			f'<figure class="{"main" if i == 0 else ""}"><img src="{_esc(_absolute_file_url(img.image))}" alt="{_esc(caption)}">'
			f"<figcaption>{_esc(caption)}</figcaption></figure>"
		)
	extra = len(images) - len(shown)
	more = f'<span class="more">+{extra} more</span>' if extra > 0 else ""
	return f'<div class="imgs-row">{"".join(figures)}{more}</div>'


@frappe.whitelist(methods=["GET"])
def dealer_catalog_export(dealer: str, include_price: str | int | bool = True) -> str:
	"""Staff-only wrapper over _dealer_catalog_export_html. It takes any `dealer` plus a
	price toggle and had no check of its own. A dealer's portal (JWT) session is already
	confined to the dealer-portal API by auth.middleware; this is the second layer, for a
	session that middleware never sees (e.g. Frappe's own cookie login with the portal
	password), which could otherwise pull another dealer's priced catalogue. Dealers get
	their own catalogue, never priced, through dealer_portal_api.my_catalog_export."""
	from dms_erp.auth.api import STAFF_ROLES

	if not set(frappe.get_roles(frappe.session.user)) & set(STAFF_ROLES):
		frappe.throw(_("Only staff can export a dealer's catalog."), frappe.PermissionError)
	return _dealer_catalog_export_html(dealer, include_price)


def _dealer_catalog_export_html(dealer: str, include_price: str | int | bool = True) -> str:
	"""BRD C.14 — a per-dealer catalog sheet limited to what catalog_for(dealer)
	already resolves as visible-and-sellable for that dealer, rendered as printable
	HTML the same way allocation_api.render_box_stickers_html renders sticker sheets
	(plain HTML in the ordinary JSON envelope, not a Desk Print Format — this
	API-only app never redirects into /app). `include_price` is the BRD's
	price-inclusive/exclusive format toggle; the price shown, when included, is this
	dealer's own tier rate (pricing.get_price_for_dealer) rather than a flat list
	price, so a Master Dealer's export doesn't leak a Standard Dealer's number or
	vice versa."""
	include_price_flag = str(include_price).strip().lower() in {"1", "true", "yes"}
	item_codes = catalog_for(dealer)
	dealer_name = frappe.db.get_value("Customer", dealer, "customer_name") or dealer

	items = (
		frappe.get_all(
			"Item",
			filters={"name": ["in", item_codes]},
			fields=["name", "item_name", "custom_size", "custom_finish", "custom_series", "item_group"],
			order_by="item_group asc, item_name asc",
		)
		if item_codes
		else []
	)

	item_codes_by_dealer = dealer_codes.codes_for(dealer, item_codes) if item_codes else {}
	# Every image, not just the primary one: BRD C.14.1 has each catalog entry carry the
	# product image, the application/room image and the additional images. Primary first,
	# then the rest in the order staff arranged them.
	images_by_item: dict[str, list] = {}
	if item_codes:
		for row in frappe.get_all(
			"Product Image",
			filters={"parent": ["in", item_codes], "parenttype": "Item", "parentfield": "custom_images"},
			fields=["parent", "image", "image_type", "is_primary"],
			order_by="is_primary desc, idx asc",
		):
			if row.image:
				images_by_item.setdefault(row.parent, []).append(row)

	price_header = "<th class=\"price\">Price / box</th>" if include_price_flag else ""
	rows = []
	for it in items:
		price_cell = ""
		if include_price_flag:
			rate = get_price_for_dealer(it.name, dealer)
			price_cell = f"<td class=\"price\">{f'₹{rate:,.2f}' if rate is not None else '—'}</td>"
		thumb = _images_cell(images_by_item.get(it.name, []))
		# A code equal to the item's own is only the stand-in made when the item was switched on.
		dealer_code = item_codes_by_dealer.get(it.name) if dealer_codes.shown() else None
		if dealer_code == it.name:
			dealer_code = None
		code_display = f"{_esc(it.name)}<br><span style=\"color:#8a9196\">{_esc(dealer_code)}</span>" if dealer_code else _esc(it.name)
		rows.append(
			f"""<tr>
	<td class="imgs">{thumb}</td>
	<td>{code_display}</td>
	<td>{_esc(it.item_name or '')}</td>
	<td>{_esc(it.custom_series or '—')}</td>
	<td>{_esc(it.custom_size or '—')} / {_esc(it.custom_finish or '—')}</td>
	{price_cell}
</tr>"""
		)

	table = f"""<table>
	<thead><tr><th></th><th>Item code</th><th>Name</th><th>Series</th><th>Size / Finish</th>{price_header}</tr></thead>
	<tbody>{''.join(rows) if rows else f'<tr><td colspan="{6 if include_price_flag else 5}">No items are currently visible in this dealer’s catalog.</td></tr>'}</tbody>
</table>"""

	return (
		f"<!doctype html><html><head><meta charset='utf-8'><title>Catalog — {_esc(dealer_name)}</title>"
		f"<style>{_CATALOG_EXPORT_CSS}</style></head><body>"
		f"<h1>Pacific Inc — Dealer Catalog</h1>"
		f"<p class=\"meta\">{_esc(dealer_name)} &middot; {len(items)} items"
		f"{' &middot; price-inclusive format' if include_price_flag else ' &middot; price-exclusive format'}"
		f" &middot; generated {now_datetime().strftime('%d %b %Y')}</p>"
		f"{table}</body></html>"
	)
