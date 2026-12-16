"""Packing Type master: the carton allowance that goes into an item's box thickness (box_thickness.py).

Kept as a master, not a fixed list, because the client's cartons change (3-ply to 5-ply, thermocol) and
each change should be a new row, not a code change."""

import frappe
from frappe import _
from frappe.utils import flt

PACKING_WRITE_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}


def _assert_can_manage():
	if not set(frappe.get_roles(frappe.session.user)) & PACKING_WRITE_ROLES:
		frappe.throw(_("Only Purchase or Management can manage packing types."), frappe.PermissionError)


def _serialize(doc) -> dict:
	return {
		"id": doc.name,
		"name": doc.packing_type_name,
		"allowanceMm": flt(doc.allowance_mm),
		"isDefault": bool(doc.is_default),
		"notes": doc.get("description"),
	}


@frappe.whitelist(methods=["GET"])
def list_packing_types():
	names = frappe.get_all("Packing Type", pluck="name", order_by="packing_type_name asc")
	return [_serialize(frappe.get_doc("Packing Type", n)) for n in names]


@frappe.whitelist(methods=["POST"])
def create_packing_type(name: str, allowance_mm: float, is_default: int = 0, notes: str | None = None):
	_assert_can_manage()
	doc = frappe.get_doc(
		{
			"doctype": "Packing Type",
			"packing_type_name": name,
			"allowance_mm": allowance_mm,
			"is_default": 1 if frappe.parse_json(is_default) else 0,
			"description": notes,
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_packing_type(packing_type: str, patch: dict):
	_assert_can_manage()
	doc = frappe.get_doc("Packing Type", packing_type)
	for key, fieldname in {"allowanceMm": "allowance_mm", "isDefault": "is_default", "notes": "description"}.items():
		if key in patch:
			doc.set(fieldname, patch[key])
	doc.save(ignore_permissions=True)
	return _serialize(doc)
