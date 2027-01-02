"""Purchase Requirements: what has to be bought, recorded before (or as) a Purchase Order is placed.

A requirement is ERPNext's own Material Request of type Purchase, not a custom doctype: it already
exists in Desk, and ERPNext already tracks how much of each line has been ordered against it.

Two ways in. Staff raise one on its own and order against it later. Or an order raised straight from
an inquiry, the reorder suggestions, a reorder plan or a vendor enquiry records one when it is
submitted (record_on_order_submit). Waiting for submission is deliberate: a draft order may be
deleted, and a requirement created with it would then sit open with nothing behind it.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, today

from dms_erp.document_api import _as_system
from dms_erp.loaded import fetch_rows
from dms_erp.pagination import clamp, date_range_filter
from dms_erp.purchase import po_api
from dms_erp.warehouse.utils import default_company

REQUIREMENT_ROLES = {"DMS Purchase", "DMS Management", "System Manager"}
# Sales raise a requirement from a dealer's inquiry; they never order against it.
RAISE_ROLES = REQUIREMENT_ROLES | {"DMS Sales"}
READ_ROLES = RAISE_ROLES | {"DMS Warehouse", "DMS Finance"}

# What ERPNext leaves a submitted requirement in while some of it is still to be ordered.
_OPEN_STATUSES = ("Pending", "Partially Ordered")


def _assert_role(roles: set, message: str):
	if not set(frappe.get_roles(frappe.session.user)) & roles:
		frappe.throw(message, frappe.PermissionError)


def _warehouse_for(item: str) -> str:
	company = default_company()
	warehouse = frappe.db.get_value("Item Default", {"parent": item, "company": company}, "default_warehouse")
	if not warehouse:
		warehouse = frappe.db.get_single_value("Stock Settings", "default_warehouse")
		if warehouse and frappe.db.get_value("Warehouse", warehouse, "company") != company:
			warehouse = None
	if not warehouse:
		frappe.throw(
			_("Set a Default Warehouse in Stock Settings, or on item {0}, before raising a requirement.").format(item),
			frappe.ValidationError,
		)
	return warehouse


def _ordered_in_drafts(requirement_item_names: list[str]) -> dict:
	"""ERPNext counts only submitted orders against a requirement. A draft order already raised for a
	line has to be shown too, or the same boxes get ordered twice."""
	if not requirement_item_names:
		return {}
	totals: dict = {}
	for row in frappe.get_all(
		"Purchase Order Item",
		filters={"material_request_item": ["in", requirement_item_names], "docstatus": 0},
		fields=["material_request_item", "qty"],
		order_by=None,
	):
		totals[row.material_request_item] = totals.get(row.material_request_item, 0) + flt(row.qty)
	return totals


def _purchase_orders_of(requirements: list[str]) -> dict:
	found: dict = {}
	if requirements:
		for row in frappe.get_all(
			"Purchase Order Item",
			filters={"material_request": ["in", requirements], "docstatus": ["!=", 2]},
			fields=["material_request", "parent"],
			order_by=None,
		):
			found.setdefault(row.material_request, set()).add(row.parent)
	return {name: sorted(orders) for name, orders in found.items()}


def _serialize_many(names: list[str]) -> list[dict]:
	if not names:
		return []
	headers = {
		d.name: d
		for d in frappe.get_all(
			"Material Request",
			filters={"name": ["in", names]},
			fields=[
				"name",
				"transaction_date",
				"creation",
				"schedule_date",
				"status",
				"docstatus",
				"per_ordered",
				"owner",
				"amended_from",
				"custom_source_inquiry",
				"custom_remarks",
			],
		)
	}
	lines: dict = {}
	for row in fetch_rows(
		"Material Request Item",
		["name", "parent", "item_code", "item_name", "qty", "uom", "ordered_qty", "schedule_date", "warehouse"],
		{"parent": ["in", names]},
		order_by="idx asc",
	):
		lines.setdefault(row.parent, []).append(row)
	drafts = _ordered_in_drafts([row.name for rows in lines.values() for row in rows])
	orders = _purchase_orders_of(names)

	result = []
	for name in names:
		doc = headers[name]
		status = "Draft" if doc.docstatus == 0 else "Cancelled" if doc.docstatus == 2 else doc.status
		items = []
		for row in lines.get(name, []):
			in_draft = drafts.get(row.name, 0)
			pending = max(flt(row.qty) - flt(row.ordered_qty) - in_draft, 0) if doc.docstatus == 1 else 0
			items.append(
				{
					"id": row.name,
					"item": row.item_code,
					"itemName": row.item_name,
					"qty": row.qty,
					"uom": row.uom,
					"orderedQty": row.ordered_qty,
					"draftOrderQty": in_draft,
					"pendingQty": pending if status != "Stopped" else 0,
					"requiredBy": str(row.schedule_date) if row.schedule_date else None,
					"warehouse": row.warehouse,
				}
			)
		result.append(
			{
				"id": name,
				"date": str(doc.transaction_date),
				"createdAt": str(doc.creation),
				"requiredBy": str(doc.schedule_date) if doc.schedule_date else None,
				"status": status,
				"docstatus": doc.docstatus,
				"orderedPct": doc.per_ordered,
				"raisedBy": doc.owner,
				"amendedFrom": doc.amended_from,
				"inquiry": doc.custom_source_inquiry,
				"remarks": doc.custom_remarks,
				"purchaseOrders": orders.get(name, []),
				"lines": items,
			}
		)
	return result


@frappe.whitelist(methods=["GET"])
def list_requirements(
	search: str | None = None,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	"""`search` matches the requirement number, its inquiry, or an item on it."""
	_assert_role(READ_ROLES, _("Only staff can see purchase requirements."))
	limit, offset = clamp(limit, offset)
	filters: dict = {"material_request_type": "Purchase"}
	if status == "Draft":
		filters["docstatus"] = 0
	elif status == "Cancelled":
		filters["docstatus"] = 2
	elif status:
		filters.update({"docstatus": 1, "status": status})
	date_range_filter(filters, "transaction_date", from_date, to_date)
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		matches = set(
			frappe.get_all(
				"Material Request", filters=filters, or_filters={"name": pattern, "custom_source_inquiry": pattern}, pluck="name"
			)
		)
		for field in ("item_code", "item_name"):
			matches |= set(frappe.get_all("Material Request Item", filters={field: pattern}, pluck="parent"))
		filters["name"] = ["in", list(matches) or [""]]

	total = frappe.db.count("Material Request", filters=filters)
	names = frappe.get_all(
		"Material Request", filters=filters, pluck="name", order_by="creation desc", limit_start=offset, limit_page_length=limit
	)
	return {"items": _serialize_many(names), "total": total, "limit": limit, "offset": offset}


def _load(requirement: str):
	doc = frappe.get_doc("Material Request", requirement)
	if doc.material_request_type != "Purchase":
		frappe.throw(_("{0} is not a purchase requirement.").format(requirement), frappe.ValidationError)
	return doc


def _load_draft(requirement: str):
	doc = _load(requirement)
	if doc.docstatus != 0:
		frappe.throw(_("{0} is not a draft.").format(requirement), frappe.ValidationError)
	if doc.amended_from:
		frappe.throw(_("{0} is an amendment: edit and submit it from its Amendment panel.").format(requirement), frappe.ValidationError)
	return doc


@frappe.whitelist(methods=["GET"])
def get_requirement(requirement: str):
	_assert_role(READ_ROLES, _("Only staff can see purchase requirements."))
	_load(requirement)
	return _serialize_many([requirement])[0]


def _requirement_lines(lines: list[dict], required_by) -> list[dict]:
	rows = []
	for line in lines or []:
		item, qty = line.get("item"), flt(line.get("qty"))
		if not item or qty <= 0:
			frappe.throw(_("Each line needs an item and a quantity greater than 0."), frappe.ValidationError)
		date = line.get("required_by") or required_by
		if not date:
			frappe.throw(_("Say when this is required by."), frappe.ValidationError)
		stock_uom = frappe.db.get_value("Item", item, "stock_uom")
		rows.append(
			{
				"item_code": item,
				"qty": qty,
				"uom": stock_uom,
				"stock_uom": stock_uom,
				"conversion_factor": 1,
				"schedule_date": getdate(date),
				"warehouse": _warehouse_for(item),
			}
		)
	if not rows:
		frappe.throw(_("At least one item is required."), frappe.ValidationError)
	return rows


def _new_requirement(rows: list[dict], inquiry: str | None, remarks: str | None, submit: bool):
	"""Unguarded core: callers have already checked who is asking. Run as the system because ERPNext
	checks stock permissions that Sales and Purchase staff don't hold."""
	author = frappe.session.user
	with _as_system():
		doc = frappe.get_doc(
			{
				"doctype": "Material Request",
				"material_request_type": "Purchase",
				"company": default_company(),
				"transaction_date": today(),
				"schedule_date": min(getdate(row["schedule_date"]) for row in rows),
				"custom_source_inquiry": inquiry,
				"custom_remarks": remarks,
				"items": rows,
			}
		)
		doc.flags.ignore_permissions = True
		doc.insert(ignore_permissions=True)
		if submit:
			doc.submit()
	doc.db_set("owner", author, update_modified=False)
	return doc


@frappe.whitelist(methods=["POST"])
def create_requirement(
	lines: list[dict],
	required_by=None,
	inquiry: str | None = None,
	remarks: str | None = None,
	submit: bool = True,
):
	_assert_role(RAISE_ROLES, _("Only Sales, Purchase or Management can raise a purchase requirement."))
	if inquiry and not frappe.db.exists("Inquiry", inquiry):
		frappe.throw(_("Inquiry {0} was not found.").format(inquiry), frappe.DoesNotExistError)
	doc = _new_requirement(_requirement_lines(lines, required_by), inquiry, remarks, bool(cint(submit)))
	return _serialize_many([doc.name])[0]


@frappe.whitelist(methods=["POST"])
def update_draft_requirement(requirement: str, lines: list[dict], required_by=None, remarks: str | None = None):
	_assert_role(REQUIREMENT_ROLES, _("Only Purchase or Management can change a purchase requirement."))
	doc = _load_draft(requirement)
	rows = _requirement_lines(lines, required_by)
	with _as_system():
		doc.set("items", rows)
		doc.schedule_date = min(getdate(row["schedule_date"]) for row in rows)
		doc.custom_remarks = remarks
		doc.save(ignore_permissions=True)
	return _serialize_many([doc.name])[0]


@frappe.whitelist(methods=["POST"])
def submit_draft_requirement(requirement: str):
	_assert_role(REQUIREMENT_ROLES, _("Only Purchase or Management can submit a purchase requirement."))
	doc = _load_draft(requirement)
	with _as_system():
		doc.flags.ignore_permissions = True
		doc.submit()
	return _serialize_many([doc.name])[0]


@frappe.whitelist(methods=["POST"])
def delete_draft_requirement(requirement: str):
	_assert_role(REQUIREMENT_ROLES, _("Only Purchase or Management can delete a purchase requirement."))
	_load_draft(requirement)
	frappe.delete_doc("Material Request", requirement, ignore_permissions=True)
	return {"deleted": requirement}


@frappe.whitelist(methods=["POST"])
def order_requirement(
	requirement: str,
	expected_ready_date,
	supplier: str | None = None,
	lines: list[dict] | None = None,
	submit: bool = True,
):
	"""A Purchase Order against a submitted requirement. `lines` is [{id, qty}] of the requirement's
	own rows; left out, everything still to be ordered goes on it. More than the pending quantity is
	allowed on purpose (a supplier's minimum, a full truck), as ERPNext allows it."""
	_assert_role(REQUIREMENT_ROLES, _("Only Purchase or Management can order a purchase requirement."))
	doc = _load(requirement)
	if doc.docstatus != 1 or doc.status == "Stopped":
		frappe.throw(_("{0} has to be submitted and open before it can be ordered.").format(requirement), frappe.ValidationError)

	pending = {line["id"]: line for line in _serialize_many([requirement])[0]["lines"]}
	if lines is None:
		lines = [{"id": row_id, "qty": line["pendingQty"]} for row_id, line in pending.items() if line["pendingQty"] > 0]
	if not lines:
		frappe.throw(_("Everything on {0} is already on a purchase order.").format(requirement), frappe.ValidationError)

	po_lines = []
	for line in lines:
		row = pending.get(line.get("id"))
		if not row:
			frappe.throw(_("That line is not on {0}.").format(requirement), frappe.ValidationError)
		po_lines.append(
			{
				"item": row["item"],
				"ordered_qty": flt(line.get("qty")),
				"material_request": requirement,
				"material_request_item": row["id"],
			}
		)

	order = po_api.create_purchase_order(
		lines=po_lines,
		expected_ready_date=expected_ready_date,
		supplier=supplier,
		source_inquiry=doc.custom_source_inquiry,
		submit=submit,
	)
	if doc.custom_source_inquiry and frappe.db.get_value("Inquiry", doc.custom_source_inquiry, "status") == "Open":
		frappe.db.set_value("Inquiry", doc.custom_source_inquiry, "status", "Mapped to PO")
	return order


def record_on_order_submit(po, method=None):
	"""Purchase Order before_submit. Only orders marked custom_raise_requirement, and only for lines
	not already against a requirement -- an order made from one, or an amendment of such an order,
	keeps the link it has. Goods sent straight to a dealer are left out: they are bought for that
	dealer's own order, not to meet a stock requirement."""
	if not po.get("custom_raise_requirement") or po.get("custom_drop_ship_sales_order"):
		return
	missing = [row for row in po.items if not row.material_request and not row.delivered_by_supplier]
	if not missing:
		return
	requirement = _new_requirement(
		[
			{
				"item_code": row.item_code,
				"qty": row.qty,
				"uom": row.uom,
				"stock_uom": row.stock_uom,
				"conversion_factor": row.conversion_factor or 1,
				"schedule_date": max(getdate(row.schedule_date), getdate(today())),
				"warehouse": row.warehouse or _warehouse_for(row.item_code),
			}
			for row in missing
		],
		po.get("custom_source_inquiry"),
		_("Recorded when {0} was ordered.").format(po.name),
		True,
	)
	for row, made in zip(missing, requirement.items, strict=True):
		row.material_request = requirement.name
		row.material_request_item = made.name


def open_requirements_by_item() -> dict:
	"""item -> a requirement still waiting to be ordered, so the reorder suggestions don't invite
	someone to raise a second one."""
	names = frappe.get_all(
		"Material Request",
		filters={"material_request_type": "Purchase", "docstatus": ["in", [0, 1]], "status": ["in", ["Draft", *_OPEN_STATUSES]]},
		pluck="name",
	)
	if not names:
		return {}
	found: dict = {}
	for row in frappe.get_all(
		"Material Request Item",
		filters={"parent": ["in", names]},
		fields=["parent", "item_code", "qty", "ordered_qty"],
		order_by="creation asc",
	):
		if flt(row.ordered_qty) < flt(row.qty):
			found.setdefault(row.item_code, row.parent)
	return found
