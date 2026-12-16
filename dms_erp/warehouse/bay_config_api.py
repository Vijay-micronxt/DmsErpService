"""Bay Configuration endpoints: the tile sizes each kind of bay takes (see bay_config.py)."""

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.warehouse.bay_api import BAY_WRITE_ROLES
from dms_erp.warehouse.bay_config import load_configs


def _assert_can_manage():
	if not set(frappe.get_roles(frappe.session.user)) & BAY_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can manage bay configurations."), frappe.PermissionError)


def _serialize(config: dict, bay_counts: dict[str, int]) -> dict:
	return {
		"id": config["name"],
		"name": config["name"],
		"appliesTo": config["applies_to"],
		"bayHeightMm": config["bay_height_mm"] or None,
		"highestTileMm": config["highest_tile_mm"] or None,
		"matchByHeight": bool(config["match_by_height"]),
		"extraSupport": bool(config["extra_support"]),
		"sizes": [{"widthMm": w, "heightMm": h} for w, h in config["sizes"]],
		"notes": config.get("notes"),
		"baysChosen": bay_counts.get(config["name"], 0),
	}


def _counts() -> dict[str, int]:
	rows = frappe.db.sql(
		"select custom_bay_config, count(*) from `tabWarehouse` where ifnull(custom_bay_config,'')!='' group by 1"
	)
	return {name: n for name, n in rows}


def _sizes(value) -> list[dict]:
	value = frappe.parse_json(value) if isinstance(value, str) else value
	return [{"width_mm": flt(s.get("widthMm")), "height_mm": flt(s.get("heightMm"))} for s in (value or [])]


@frappe.whitelist(methods=["GET"])
def list_bay_configs():
	counts = _counts()
	return [_serialize(c, counts) for c in load_configs()]


@frappe.whitelist(methods=["POST"])
def create_bay_config(
	name: str,
	applies_to: str = "stand",
	bay_height_mm: float | None = None,
	highest_tile_mm: float | None = None,
	match_by_height: int | bool = 1,
	extra_support: int | bool = 0,
	sizes: list | str | None = None,
	notes: str | None = None,
):
	_assert_can_manage()
	frappe.get_doc(
		{
			"doctype": "Bay Configuration",
			"config_name": name,
			"applies_to": applies_to,
			"bay_height_mm": bay_height_mm or None,
			"highest_tile_mm": highest_tile_mm or None,
			"match_by_height": 1 if frappe.parse_json(match_by_height) else 0,
			"extra_support": 1 if frappe.parse_json(extra_support) else 0,
			"sizes": _sizes(sizes),
			"notes": notes,
		}
	).insert(ignore_permissions=True)
	return next(_serialize(c, _counts()) for c in load_configs() if c["name"] == name)


@frappe.whitelist(methods=["POST", "PUT"])
def update_bay_config(config: str, patch: dict):
	_assert_can_manage()
	doc = frappe.get_doc("Bay Configuration", config)
	field_map = {
		"appliesTo": "applies_to",
		"bayHeightMm": "bay_height_mm",
		"highestTileMm": "highest_tile_mm",
		"matchByHeight": "match_by_height",
		"extraSupport": "extra_support",
		"notes": "notes",
	}
	for key, fieldname in field_map.items():
		if key in patch:
			doc.set(fieldname, (patch[key] or None) if key.endswith("Mm") else patch[key])
	if "sizes" in patch:
		doc.set("sizes", _sizes(patch["sizes"]))
	doc.save(ignore_permissions=True)
	return next(_serialize(c, _counts()) for c in load_configs() if c["name"] == doc.name)


@frappe.whitelist(methods=["DELETE", "POST"])
def delete_bay_config(config: str):
	_assert_can_manage()
	if _counts().get(config):
		frappe.throw(_("Some bays use {0}. Choose another configuration for them first.").format(config), frappe.ValidationError)
	frappe.delete_doc("Bay Configuration", config, ignore_permissions=True)
	return {"deleted": config}
