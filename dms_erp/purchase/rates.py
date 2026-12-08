"""What an item is expected to cost, for an order or receipt that nobody has priced.

Orders raised in the app carried no rate at all, so stock was received at zero value: the item had no
buying Item Price, and ERPNext's `last_purchase_rate` is blank on many items migrated from Tally even
where their purchase invoices carry a rate. The rate here is only a starting figure the buyer can
change, never forced onto a line that already has one. Where nothing is known the line stays at zero
and the screens warn before it is submitted, instead of guessing."""

import frappe
from frappe import _
from frappe.utils import flt, formatdate

# Cost prices: not for every role that can open an order.
RATE_ROLES = {"DMS Purchase", "DMS Management", "DMS Finance", "System Manager"}


def can_see_rates() -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & RATE_ROLES)


def _invoice_rates(items: list[str], supplier: str | None = None) -> dict:
	"""Each item's most recent purchase invoice line with a price, in stock units. Returns are left
	out: their rate repeats an older purchase."""
	rows = frappe.db.sql(
		f"""
		select i.item_code, p.posting_date, p.supplier,
			i.base_net_rate / ifnull(nullif(i.conversion_factor, 0), 1) as rate
		from `tabPurchase Invoice Item` i
		inner join `tabPurchase Invoice` p on p.name = i.parent
		where p.docstatus = 1 and p.is_return = 0 and i.base_net_rate > 0 and i.item_code in %(items)s
			{"and p.supplier = %(supplier)s" if supplier else ""}
		order by p.posting_date desc, p.creation desc
		""",
		{"items": items, "supplier": supplier},
		as_dict=True,
	)
	latest = {}
	for row in rows:
		latest.setdefault(row.item_code, row)
	return latest


def suggested_rates(items, supplier: str | None = None) -> dict[str, dict]:
	"""{item: {"rate", "source"}} for the items something is known about, taking the first of: the
	approved purchase cost, the last price this supplier invoiced, the last price anyone invoiced,
	the item's last purchase rate, and a price proposal still awaiting approval."""
	items = list(dict.fromkeys(i for i in items or [] if i))
	if not items:
		return {}
	proposals = {
		row.name: row
		for row in frappe.get_all("Item Price Proposal", filters={"name": ["in", items]}, fields=["name", "status", "purchase_cost"])
	}
	theirs = _invoice_rates(items, supplier) if supplier else {}
	anyone = _invoice_rates(items)
	last = dict(
		frappe.get_all("Item", filters={"name": ["in", items]}, fields=["name", "last_purchase_rate"], as_list=True)
	)

	found = {}
	for item in items:
		proposal = proposals.get(item)
		cost = flt(proposal.purchase_cost) if proposal else 0
		if cost > 0 and proposal.status == "Approved":
			found[item] = {"rate": cost, "source": _("Approved purchase cost")}
		elif item in theirs:
			found[item] = {"rate": theirs[item].rate, "source": _("Last purchase, {0}").format(formatdate(theirs[item].posting_date))}
		elif item in anyone:
			row = anyone[item]
			found[item] = {"rate": row.rate, "source": _("Last purchase from {0}, {1}").format(row.supplier, formatdate(row.posting_date))}
		elif flt(last.get(item)) > 0:
			found[item] = {"rate": flt(last[item]), "source": _("Last purchase rate")}
		elif cost > 0:
			found[item] = {"rate": cost, "source": _("Proposed cost, not approved yet")}
	for value in found.values():
		value["rate"] = flt(value["rate"], 2)
	return found


def suggested_rate(item: str, supplier: str | None = None) -> float:
	return (suggested_rates([item], supplier).get(item) or {}).get("rate") or 0


def fill_missing_rates(lines: list[dict], supplier: str) -> None:
	"""Prices the order lines the caller left unpriced. One with no known cost is left alone, so
	ERPNext can still take a buying price list rate."""
	unpriced = [line for line in lines if flt(line.get("rate")) <= 0]
	found = suggested_rates([line["item_code"] for line in unpriced], supplier)
	for line in unpriced:
		if line["item_code"] in found:
			line["rate"] = found[line["item_code"]]["rate"]


@frappe.whitelist(methods=["GET", "POST"])
def get_purchase_rates(items: list[str] | str, supplier: str | None = None) -> dict:
	if not can_see_rates():
		frappe.throw(_("You don't have access to purchase rates."), frappe.PermissionError)
	items = frappe.parse_json(items) if isinstance(items, str) else items
	return suggested_rates(items, supplier)


@frappe.whitelist(methods=["GET"])
def unpriced_inward_items(inward_truck: str | None = None, items: list[str] | str | None = None, supplier: str | None = None) -> list[str]:
	"""The items a put-away would receive at zero value, so the screen can warn first. Names only:
	warehouse staff put goods away without seeing cost prices."""
	from dms_erp.warehouse.allocation_api import _assert_can_allocate

	_assert_can_allocate()
	items = frappe.parse_json(items) if isinstance(items, str) else items or []
	ordered = {}
	if inward_truck:
		for row in frappe.get_all(
			"Inward Truck Item",
			filters={"parent": inward_truck, "parenttype": "Inward Truck"},
			fields=["item", "purchase_order_item"],
		):
			if row.purchase_order_item:
				ordered[row.item] = flt(frappe.db.get_value("Purchase Order Item", row.purchase_order_item, "rate"))
	known = suggested_rates([i for i in items if i not in ordered], supplier)
	return [i for i in dict.fromkeys(items) if (ordered[i] <= 0 if i in ordered else i not in known)]
