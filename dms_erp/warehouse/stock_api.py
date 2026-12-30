"""Stock visibility (BRD §8-9) and the bay-suggestion/validation logic used by Bay
Allocation. Everything here is a read/compute over Warehouse+Bin+Stock Ledger Entry —
no data is owned or stored by this file.
"""

import frappe

from dms_erp.warehouse import utils


@frappe.whitelist(methods=["GET"])
def list_stock(bay: str | None = None, item: str | None = None):
	return utils.list_stock_lots_cached(bay=bay, item=item)


@frappe.whitelist(methods=["GET"])
def top_batches(item: str, n: int = 3):
	return utils.top_batches(item, n)


@frappe.whitelist(methods=["GET"])
def suggest_batch_combination(item: str, required_qty: float):
	return utils.suggest_batch_combination(item, required_qty)


@frappe.whitelist(methods=["GET"])
def suggest_bays(category: str, qty: float, kind: str = "normal", item: str | None = None):
	return utils.suggest_bays(category, qty, kind, item)


@frappe.whitelist(methods=["GET"])
def validate_allocation(bay: str, qty: float, category: str, item: str | None = None, batch: str | None = None):
	return utils.validate_allocation(bay, qty, category, item, batch)
