"""Series master (BRD C.1.1) — the central master concept the BRD describes: a
series carries a supplier, tile attributes (size/thickness/finish), UOM conversions
and retail/bulk qty thresholds, and Items belonging to it inherit those as defaults.

Item Group already covers "category" (Vitrified/Floor Tiles/...); Series is a
narrower, more specific grouping *within* a category (e.g. every SKU in Pacific's
"Marbello" range), which is why it's a new doctype rather than reusing Item Group.

Series doesn't publish prices directly — its `price_list_rates` child table is the
source Batch 2's dealer price-tier work (BRD C.1.4/C.7.1) reads from once that
lands; nothing in this module writes an Item Price yet.
"""

import frappe
from frappe import _

from dms_erp.pagination import clamp

SERIES_WRITE_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}

FINISH_DEFAULTS = ["Matt", "Glossy"]
SUB_FINISH_DEFAULTS = ["Rocker", "Carving", "Stone-Art", "GVT/PGVT"]
SIZE_DEFAULTS = ["600x600mm", "300x300mm", "600x1200mm", "800x800mm"]


def _distinct_values(fieldname: str, defaults: list[str]) -> list[str]:
	"""Distinct real values already in use across Series for the given field's
	picker (BRD C.1.1 -- finish/sub_finish are free text, not a closed list, see
	product_series.json's own field descriptions), falling back to the BRD's own
	example values when nothing's been entered yet, so the picker isn't empty on
	a fresh site."""
	values = frappe.get_all("Product Series", filters={fieldname: ["is", "set"]}, pluck=fieldname, distinct=True)
	return sorted(set(values)) or defaults


@frappe.whitelist(methods=["GET"])
def list_series_finishes():
	return _distinct_values("finish", FINISH_DEFAULTS)


@frappe.whitelist(methods=["GET"])
def list_series_sub_finishes():
	return _distinct_values("sub_finish", SUB_FINISH_DEFAULTS)


@frappe.whitelist(methods=["GET"])
def list_series_sizes():
	"""Gap-sheet item #2 (native-Desk audit, 6 Nov 2026) -- Size was plain free
	text with nothing to pick from, same "write the whole thing out by hand
	every time" gap Finish/Sub Finish already had. Same fix: distinct values
	already in use, so staff reuse an existing size or type a genuinely new one
	-- never a closed list (BRD C.1.1 doesn't make Size a master either)."""
	return _distinct_values("size", SIZE_DEFAULTS)


def _assert_can_manage_series():
	if not set(frappe.get_roles(frappe.session.user)) & SERIES_WRITE_ROLES:
		frappe.throw(_("Only Purchase or Management can manage the Series master."), frappe.PermissionError)


def _serialize(doc: "frappe.model.document.Document") -> dict:
	return {
		"id": doc.name,
		"seriesName": doc.series_name,
		"supplier": doc.supplier,
		"size": doc.size,
		"thickness": doc.thickness,
		"finish": doc.finish,
		"subFinish": doc.sub_finish,
		"color": doc.get("color") or None,
		"baseColour": doc.get("base_colour") or None,
		"colourAttribute1": doc.get("colour_attribute_1") or None,
		"colourAttribute2": doc.get("colour_attribute_2") or None,
		"designAttribute1": doc.get("design_attribute_1") or None,
		"designAttribute2": doc.get("design_attribute_2") or None,
		"piecesPerBox": doc.pieces_per_box,
		"sqftPerBox": doc.sqft_per_box,
		"weightPerBoxKg": doc.weight_per_box_kg,
		"bulkQtyThreshold": doc.bulk_qty_threshold,
		"retailQtyThreshold": doc.retail_qty_threshold,
		"reorderFrequency": doc.get("reorder_frequency") or None,
		"withdrawalAutomationEnabled": bool(doc.withdrawal_automation_enabled),
		"withdrawalNoSaleDaysThreshold": doc.withdrawal_no_sale_days_threshold,
		"withdrawalMinStoreCount": doc.withdrawal_min_store_count,
		"withdrawalMinAnnualSalesBoxes": doc.withdrawal_min_annual_sales_boxes,
		"priceListRates": [{"priceList": row.price_list, "rate": row.rate} for row in doc.price_list_rates],
	}


@frappe.whitelist(methods=["GET"])
def list_series(search: str | None = None, limit: int = 20, offset: int = 0):
	limit, offset = clamp(limit, offset)
	filters = {"series_name": ["like", f"%{search}%"]} if search else {}
	total = frappe.db.count("Product Series", filters=filters)
	names = frappe.get_all("Product Series", filters=filters, pluck="name", order_by="series_name asc", limit_start=offset, limit_page_length=limit)
	return {
		"items": [_serialize(frappe.get_doc("Product Series", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_series(series: str):
	return _serialize(frappe.get_doc("Product Series", series))


@frappe.whitelist(methods=["POST"])
def create_series(
	series_name: str,
	supplier: str | None = None,
	size: str | None = None,
	thickness: str | None = None,
	finish: str | None = None,
	sub_finish: str | None = None,
	pieces_per_box: float = 0,
	sqft_per_box: float = 0,
	weight_per_box_kg: float = 0,
	bulk_qty_threshold: int = 0,
	retail_qty_threshold: int = 0,
	reorder_frequency: str | None = None,
	withdrawal_automation_enabled: bool = False,
	withdrawal_no_sale_days_threshold: int = 0,
	withdrawal_min_store_count: int = 0,
	withdrawal_min_annual_sales_boxes: int = 0,
	price_list_rates: list[dict] | None = None,
	color: str | None = None,
	base_colour: str | None = None,
	colour_attribute_1: str | None = None,
	colour_attribute_2: str | None = None,
	design_attribute_1: str | None = None,
	design_attribute_2: str | None = None,
):
	_assert_can_manage_series()

	doc = frappe.get_doc(
		{
			"doctype": "Product Series",
			"series_name": series_name,
			"supplier": supplier,
			"size": size,
			"thickness": thickness,
			"finish": finish,
			"sub_finish": sub_finish,
			"color": color,
			"base_colour": base_colour,
			"colour_attribute_1": colour_attribute_1,
			"colour_attribute_2": colour_attribute_2,
			"design_attribute_1": design_attribute_1,
			"design_attribute_2": design_attribute_2,
			"pieces_per_box": pieces_per_box,
			"sqft_per_box": sqft_per_box,
			"weight_per_box_kg": weight_per_box_kg,
			"bulk_qty_threshold": bulk_qty_threshold,
			"retail_qty_threshold": retail_qty_threshold,
			"reorder_frequency": reorder_frequency or None,
			"withdrawal_automation_enabled": 1 if withdrawal_automation_enabled else 0,
			"withdrawal_no_sale_days_threshold": withdrawal_no_sale_days_threshold,
			"withdrawal_min_store_count": withdrawal_min_store_count,
			"withdrawal_min_annual_sales_boxes": withdrawal_min_annual_sales_boxes,
			"price_list_rates": price_list_rates or [],
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_series(series: str, patch: dict):
	_assert_can_manage_series()

	field_map = {
		"supplier": "supplier",
		"size": "size",
		"thickness": "thickness",
		"finish": "finish",
		"subFinish": "sub_finish",
		"color": "color",
		"baseColour": "base_colour",
		"colourAttribute1": "colour_attribute_1",
		"colourAttribute2": "colour_attribute_2",
		"designAttribute1": "design_attribute_1",
		"designAttribute2": "design_attribute_2",
		"piecesPerBox": "pieces_per_box",
		"sqftPerBox": "sqft_per_box",
		"weightPerBoxKg": "weight_per_box_kg",
		"bulkQtyThreshold": "bulk_qty_threshold",
		"retailQtyThreshold": "retail_qty_threshold",
		"reorderFrequency": "reorder_frequency",
		"withdrawalAutomationEnabled": "withdrawal_automation_enabled",
		"withdrawalNoSaleDaysThreshold": "withdrawal_no_sale_days_threshold",
		"withdrawalMinStoreCount": "withdrawal_min_store_count",
		"withdrawalMinAnnualSalesBoxes": "withdrawal_min_annual_sales_boxes",
		"priceListRates": "price_list_rates",
	}

	doc = frappe.get_doc("Product Series", series)
	for key, value in patch.items():
		fieldname = field_map.get(key)
		if fieldname:
			doc.set(fieldname, value)
	doc.save(ignore_permissions=True)
	return _serialize(doc)
