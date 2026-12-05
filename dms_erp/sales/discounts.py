"""The one-click discount choices offered on quotation and order lines.

Only a convenience for typing: a chosen percentage is an ordinary line discount and goes through the
same approval gate as a typed one (approvals.api.gate_discount_over_price_list). The list lives in
DMS Sales Settings because another client on this app offers different choices.
"""

import frappe
from frappe import _
from frappe.utils import flt

DEFAULT_DISCOUNT_PRESETS = "2, 3, 5"


def parse_presets(raw: str | None) -> list[float]:
	"""Percentages between 0 and 100, in the order typed, without repeats. Anything else in the
	setting is skipped: a stray character must not take the choices off every quotation."""
	out: list[float] = []
	for part in (raw or "").replace(";", ",").split(","):
		value = flt(part.replace("%", "").strip())
		if 0 < value <= 100 and value not in out:
			out.append(value)
	return out


@frappe.whitelist(methods=["GET"])
def list_discount_presets() -> list[float]:
	from dms_erp.sales.order_api import ORDER_WRITE_ROLES
	from dms_erp.sales.quotation_api import QUOTATION_WRITE_ROLES

	if not set(frappe.get_roles(frappe.session.user)) & (ORDER_WRITE_ROLES | QUOTATION_WRITE_ROLES):
		frappe.throw(_("You don't have permission to see discount choices."), frappe.PermissionError)
	raw = frappe.db.get_single_value("DMS Sales Settings", "discount_presets")
	return parse_presets(raw) or parse_presets(DEFAULT_DISCOUNT_PRESETS)
