"""Series details copied down to the items of a series (ISS-2026-00791).

Before this, a Series only filled an item's blank fields at the moment the item was created (or its
Series was picked on the form). Editing the series later, or linking existing items to it, changed
nothing, so thousands of migrated items stayed blank where their series had the answer.

Same shape as series_prices: saving a series changes no item. The preview lists, per item, each field
that would change, old beside new; someone picks the items and the fields and applies. Two modes:

- fill blanks (default): only empty item fields are written. An item that already has a finish keeps it,
  because migrated items carry hand-entered values that may be right and the series may be the wrong one.
- overwrite: the series value replaces whatever the item has. Opt-in, and the preview marks each such
  change as an overwrite so nobody replaces 855 finishes by accident.

The apply call refuses if the series changed since it was previewed, as series prices do."""

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.catalog.series_api import _assert_can_manage_series

# series field -> (item field, label shown in the preview)
FIELDS = {
	"supplier": ("custom_default_supplier", "Supplier"),
	"size": ("custom_size", "Size"),
	"thickness": ("custom_thickness", "Thickness"),
	"finish": ("custom_finish", "Finish"),
	"color": ("custom_color", "Colour"),
	"base_colour": ("custom_base_colour", "Base Colour"),
	"colour_attribute_1": ("custom_colour_attribute_1", "Colour Attribute 1"),
	"colour_attribute_2": ("custom_colour_attribute_2", "Colour Attribute 2"),
	"design_attribute_1": ("custom_design_attribute_1", "Design Attribute 1"),
	"design_attribute_2": ("custom_design_attribute_2", "Design Attribute 2"),
	"pieces_per_box": ("custom_pieces_per_box", "Pieces per Box"),
	"sqft_per_box": ("custom_sqft_per_box", "Sqft per Box"),
	"weight_per_box_kg": ("custom_weight_per_box_kg", "Weight per Box (Kg)"),
	"bulk_qty_threshold": ("custom_bulk_qty_threshold", "Bulk Qty Threshold"),
	"retail_qty_threshold": ("custom_retail_qty_threshold", "Retail Qty Threshold"),
	"reorder_frequency": ("custom_reorder_frequency", "Reorder Frequency"),
}
NUMERIC = {"pieces_per_box", "sqft_per_box", "weight_per_box_kg", "bulk_qty_threshold", "retail_qty_threshold"}


def _blank(value) -> bool:
	return value in (None, "") or (isinstance(value, (int, float)) and not value)


def _series_values(series: str) -> dict:
	doc = frappe.get_doc("Product Series", series)
	values = {}
	for field in FIELDS:
		value = doc.get(field)
		if not _blank(value):
			values[field] = flt(value) if field in NUMERIC else value
	return values


def _same(field: str, a, b) -> bool:
	if field in NUMERIC:
		return flt(a, 3) == flt(b, 3)
	return (a or "").strip().lower() == (b or "").strip().lower()


def _preview(series: str, overwrite: bool) -> dict:
	values = _series_values(series)
	item_fields = [FIELDS[f][0] for f in values]
	items = frappe.get_all(
		"Item",
		filters={"custom_series_ref": series, "disabled": 0},
		fields=["name", "item_name", *item_fields],
		order_by="item_name asc",
	)
	rows = []
	for item in items:
		changes = []
		for field, new in values.items():
			item_field, label = FIELDS[field]
			old = item.get(item_field)
			if _same(field, old, new):
				continue
			is_overwrite = not _blank(old)
			if is_overwrite and not overwrite:
				continue
			changes.append({"field": field, "label": label, "old": old if not _blank(old) else None, "new": new, "overwrite": is_overwrite})
		if changes:
			rows.append({"item": item.name, "itemName": item.item_name, "changes": changes})
	return {"series": series, "overwrite": bool(overwrite), "values": values, "itemCount": len(items), "items": rows}


@frappe.whitelist(methods=["GET"])
def preview_series_details(series: str, overwrite: bool = False) -> dict:
	"""Each item of the series whose details differ from the series' own."""
	_assert_can_manage_series()
	if not frappe.db.exists("Product Series", series):
		frappe.throw(_("Series {0} was not found.").format(series), frappe.ValidationError)
	return _preview(series, frappe.parse_json(overwrite) if isinstance(overwrite, str) else bool(overwrite))


@frappe.whitelist(methods=["POST"])
def apply_series_details(series: str, items: list[str] | str, overwrite: bool = False, fields: list[str] | str | None = None) -> dict:
	"""Writes the series' details onto the chosen items. `fields` (series field names) limits which
	details are copied; omitted means every one the preview showed. Returns {applied, preview}."""
	_assert_can_manage_series()
	overwrite = frappe.parse_json(overwrite) if isinstance(overwrite, str) else bool(overwrite)
	items = frappe.parse_json(items) if isinstance(items, str) else items
	fields = frappe.parse_json(fields) if isinstance(fields, str) else fields
	if not items:
		frappe.throw(_("Choose at least one item."), frappe.ValidationError)
	unknown = set(fields or []) - set(FIELDS)
	if unknown:
		frappe.throw(_("Unknown details: {0}").format(", ".join(sorted(unknown))), frappe.ValidationError)

	pending = {row["item"]: row for row in _preview(series, overwrite)["items"]}
	members = set(frappe.get_all("Item", filters={"custom_series_ref": series, "name": ["in", items]}, pluck="name"))
	strangers = [item for item in items if item not in members]
	if strangers:
		frappe.throw(_("These items are not in series {0}: {1}").format(series, ", ".join(strangers[:10])), frappe.ValidationError)

	series_name = frappe.db.get_value("Product Series", series, "series_name") or series
	applied = 0
	for item in dict.fromkeys(items):
		row = pending.get(item)
		if not row:
			continue
		changes = [c for c in row["changes"] if not fields or c["field"] in fields]
		if not changes:
			continue
		doc = frappe.get_doc("Item", item)
		for change in changes:
			doc.set(FIELDS[change["field"]][0], change["new"])
		listed = "; ".join(f"{c['label']}: {c['old'] if c['old'] is not None else 'blank'} to {c['new']}" for c in changes)
		doc.add_comment("Info", f"Details from series {series_name}. {listed}.")
		doc.save(ignore_permissions=True)
		applied += 1
	return {"applied": applied, "preview": _preview(series, overwrite)}
