"""Purchase Invoices for the staff app: the supplier's bill as a draft, submit, and (through
document_api) cancel and amend, as in ERPNext.

Most invoices on the site are supplier bills brought over from Tally. One is raised here only from
a Purchase Order or a Purchase Receipt, so its quantities, rates and taxes are ERPNext's own mapping
of what was ordered or received, and a bill typed in Tally should not be typed here as well: the
two would book the purchase twice.

A line that doesn't take stock in needs a purchase account. Items brought over from Tally mostly
have none set, so the account used last time for that item, or for any purchase, is offered and can
be changed before saving; nothing is posted to an account nobody saw."""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from dms_erp.document_drafts import (
	STATES,
	advance_of,
	apply_order_advances,
	assert_not_amendment,
	assert_roles,
	from_tally,
	load_app_draft,
	save_as_system,
)
from dms_erp.pagination import clamp, date_range_filter

PURCHASE_INVOICE_READ_ROLES = {"DMS Purchase", "DMS Finance", "DMS Management", "System Manager"}

# ERPNext's own payment-state vocabulary for a posted bill, plus Cancelled.
STATUSES = ["Unpaid", "Overdue", "Partly Paid", "Paid", "Return", "Debit Note Issued", "Cancelled"]


def _assert_can_read():
	if not set(frappe.get_roles(frappe.session.user)) & PURCHASE_INVOICE_READ_ROLES:
		frappe.throw(_("You don't have access to Purchase Invoices."), frappe.PermissionError)


# Finance posts bills as much as Purchase raises them.
PURCHASE_INVOICE_WRITE_ROLES = {"DMS Purchase", "DMS Finance", "DMS Management", "System Manager"}


def _assert_can_write():
	assert_roles(PURCHASE_INVOICE_WRITE_ROLES, _("Only Purchase, Finance or Management can record a purchase invoice."))


def _is_app_draft(doc) -> bool:
	return not from_tally(doc) and any(row.purchase_order or row.purchase_receipt for row in doc.items)


def _app_drafts() -> list[str]:
	"""Drafts raised from an order or receipt that didn't come from Tally."""
	rows = frappe.db.sql(
		"""select distinct parent from `tabPurchase Invoice Item`
		where docstatus = 0 and (ifnull(purchase_order, '') != '' or ifnull(purchase_receipt, '') != '')"""
	)
	return [name for (name,) in rows if not from_tally(frappe.get_cached_doc("Purchase Invoice", name))]


def _serialize_row(row) -> dict:
	return {
		"id": row.name,
		"date": row.posting_date,
		"createdAt": row.creation,
		"supplier": row.supplier,
		"supplierName": row.supplier_name,
		"billNo": row.bill_no,
		"status": row.status,
		"total": row.grand_total,
		"outstanding": row.outstanding_amount,
		"msmeRemindedOn": row.get("custom_msme_reminded_on"),
	}


@frappe.whitelist(methods=["GET"])
def list_purchase_invoices(
	search: str | None = None,
	supplier: str | None = None,
	status: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	purchase_order: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	"""One page of purchase invoices. Status, the bill date range and search (our number, the
	supplier's bill number, the supplier, the Tally voucher) are all applied here. The only drafts
	listed are those raised from an order or receipt; others are someone mid-entry in the desk."""
	_assert_can_read()
	limit, offset = clamp(limit, offset)
	if status and status not in [*STATUSES, "Draft"]:
		frappe.throw(_("Invalid status: {0}").format(status), frappe.ValidationError)

	filters: dict = {"docstatus": ["in", [0, 1, 2]]}
	if supplier:
		filters["supplier"] = supplier
	drafts = _app_drafts()
	if status == "Draft":
		filters["docstatus"] = 0
		filters["name"] = ["in", drafts or [""]]
	elif status == "Cancelled":
		filters["docstatus"] = 2
	elif status:
		filters["docstatus"] = 1
		filters["status"] = status
	date_range_filter(filters, "posting_date", from_date, to_date)
	if purchase_order:
		billing = frappe.get_all("Purchase Invoice Item", filters={"purchase_order": purchase_order}, pluck="parent", order_by=None)
		allowed = set(billing) & set(drafts) if status == "Draft" else set(billing)
		filters["name"] = ["in", list(allowed) or [""]]
	if search and search.strip():
		pattern = ["like", f"%{search.strip()}%"]
		matches: set[str] = set()
		for field in ("name", "bill_no", "supplier", "supplier_name", "tally_voucher_no"):
			if frappe.get_meta("Purchase Invoice").has_field(field) or field == "name":
				matches |= set(frappe.get_all("Purchase Invoice", filters={**filters, field: pattern}, pluck="name"))
		if status == "Draft":
			matches &= set(drafts)
		if purchase_order:
			matches &= set(billing)
		filters["name"] = ["in", list(matches) or [""]]

	# Leaves out every draft that isn't ours, whatever else is being filtered.
	hidden = set(frappe.get_all("Purchase Invoice", filters={"docstatus": 0}, pluck="name")) - set(drafts)
	if hidden:
		if "name" in filters:
			filters["name"] = ["in", [n for n in filters["name"][1] if n not in hidden] or [""]]
		else:
			filters["name"] = ["not in", list(hidden)]

	total = frappe.db.count("Purchase Invoice", filters=filters)
	rows = frappe.get_all(
		"Purchase Invoice",
		filters=filters,
		fields=[
			"name", "posting_date", "creation", "supplier", "supplier_name", "bill_no", "status", "grand_total", "outstanding_amount", "docstatus",
			*(["custom_msme_reminded_on"] if frappe.get_meta("Purchase Invoice").has_field("custom_msme_reminded_on") else []),
		],
		order_by="posting_date desc, name desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	items = []
	for r in rows:
		item = _serialize_row(r)
		if r.docstatus == 2:
			item["status"] = "Cancelled"
		elif r.docstatus == 0:
			item["status"] = "Draft"
		items.append(item)
	return {"items": items, "total": total, "limit": limit, "offset": offset}


@frappe.whitelist(methods=["GET"])
def get_purchase_invoice(purchase_invoice: str):
	_assert_can_read()
	doc = frappe.get_doc("Purchase Invoice", purchase_invoice)
	if doc.docstatus == 0 and not (doc.amended_from or _is_app_draft(doc)):
		frappe.throw(_("{0} is a draft that wasn't raised from here.").format(purchase_invoice), frappe.DoesNotExistError)
	return _detail(doc)


def _row_key(row) -> str | None:
	"""A line not yet saved has no name of its own; the receipt or order line it came from does."""
	return row.name or row.get("pr_detail") or row.get("po_detail")


def _detail(doc) -> dict:
	def tally(field):
		return doc.get(field) or None

	return {
		**_serialize_row(doc),
		"status": {0: "Draft", 2: "Cancelled"}.get(doc.docstatus, doc.status),
		"state": STATES[doc.docstatus or 0],
		"editable": doc.docstatus == 0 and not doc.amended_from and _is_app_draft(doc),
		"amendedFrom": doc.amended_from,
		"billDate": doc.bill_date,
		"supplierIsMsme": bool(frappe.db.get_value("Supplier", doc.supplier, "custom_msme")),
		"dueDate": doc.due_date,
		"company": doc.company,
		"supplierGstin": doc.get("supplier_gstin") or None,
		"companyGstin": doc.get("company_gstin") or None,
		"placeOfSupply": doc.get("place_of_supply") or None,
		"paymentTerms": doc.get("payment_terms_template") or None,
		"creditTo": doc.get("credit_to") or None,
		"currency": doc.get("currency"),
		"roundingAdjustment": doc.get("rounding_adjustment") or 0,
		"roundedTotal": doc.get("rounded_total") or doc.grand_total,
		"netTotal": doc.net_total,
		"taxTotal": doc.total_taxes_and_charges,
		"paid": (doc.grand_total or 0) - (doc.outstanding_amount or 0),
		# Money already paid on the purchase order and taken off this bill.
		"advance": advance_of(doc),
		"purchaseOrders": sorted({r.purchase_order for r in doc.items if r.get("purchase_order")}),
		"purchaseReceipts": sorted({r.purchase_receipt for r in doc.items if r.get("purchase_receipt")}),
		"voucherNo": tally("tally_voucher_no"),
		"transporter": tally("tally_transporter"),
		"vehicleNo": tally("tally_vehicle_no"),
		"lrNo": tally("tally_lr_no"),
		"ewayBillNo": tally("tally_eway_bill_no"),
		"taxes": [
			{"description": t.description or t.account_head, "rate": t.rate, "amount": t.tax_amount} for t in doc.taxes or []
		],
		"items": [
			{
				"rowId": _row_key(r),
				"expenseAccount": r.expense_account,
				"itemCode": r.item_code,
				"itemName": r.item_name,
				"hsn": r.get("gst_hsn_code"),
				"qty": r.qty,
				"uom": r.uom,
				"rate": r.rate,
				"amount": r.amount,
			}
			for r in doc.items
		],
	}


# ---------------- raising one from an order or receipt ----------------

_SOURCES = {"Purchase Order": "purchase_order", "Purchase Receipt": "purchase_receipt"}


def _map_from(source_doctype: str, source: str):
	"""ERPNext's own mapper: what is still unbilled, with its rates, taxes and links."""
	if source_doctype == "Purchase Order":
		from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice
	else:
		from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

	from dms_erp.document_api import _as_system

	with _as_system():
		return make_purchase_invoice(source)


def _source_problem(source_doctype: str, source: str) -> str | None:
	if source_doctype not in _SOURCES:
		return _("A purchase invoice is raised from a purchase order or a purchase receipt.")
	row = frappe.db.get_value(source_doctype, source, ["docstatus", "per_billed"], as_dict=True)
	if not row:
		return _("{0} was not found.").format(source)
	if row.docstatus != 1:
		return _("Submit {0} first.").format(source)
	if flt(row.per_billed) >= 99.999:
		return _("{0} is already billed in full.").format(source)
	field = _SOURCES[source_doctype]
	draft = frappe.get_all("Purchase Invoice Item", filters={field: source, "docstatus": 0}, pluck="parent", limit=1)
	if draft:
		return _("{0} is already a draft invoice for it. Submit or delete that first.").format(draft[0])
	return None


def _purchase_accounts(company: str) -> list[str]:
	return frappe.get_all(
		"Account",
		filters={"company": company, "root_type": "Expense", "is_group": 0, "disabled": 0},
		pluck="name",
		order_by="name asc",
	)


def _last_account(company: str, item: str | None = None) -> str | None:
	condition = "and i.item_code = %(item)s" if item else ""
	rows = frappe.db.sql(
		f"""select i.expense_account from `tabPurchase Invoice Item` i
		join `tabPurchase Invoice` p on p.name = i.parent
		join `tabAccount` a on a.name = i.expense_account and a.root_type = 'Expense' and a.disabled = 0
		where p.docstatus = 1 and p.company = %(company)s and p.is_return = 0 {condition}
		order by p.posting_date desc, p.creation desc limit 1""",
		{"company": company, "item": item},
	)
	return rows[0][0] if rows else None


def _fill_accounts(doc, chosen: str | None, required: bool = True):
	"""An account the user chose goes on every line; otherwise only lines ERPNext left blank are
	filled, from that item's last purchase, then the company's default, then the last purchase of
	anything."""
	if chosen and chosen not in _purchase_accounts(doc.company):
		frappe.throw(_("{0} is not a purchase account of {1}.").format(chosen, doc.company), frappe.ValidationError)
	for row in doc.items:
		if chosen:
			row.expense_account = chosen
		elif not row.expense_account:
			row.expense_account = (
				_last_account(doc.company, row.item_code)
				or frappe.get_cached_value("Company", doc.company, "default_expense_account")
				or _last_account(doc.company)
			)
		if required and not row.expense_account:
			frappe.throw(_("Choose the purchase account to book {0} to.").format(row.item_code), frappe.ValidationError)


@frappe.whitelist(methods=["GET"])
def get_purchase_invoice_options(source_doctype: str, source: str) -> dict:
	"""What raising an invoice from this order or receipt would need, or why it can't be done."""
	_assert_can_read()
	reason = _source_problem(source_doctype, source)
	company = frappe.db.get_value(source_doctype, source, "company") if source_doctype in _SOURCES else None
	suggested = None
	if company and not reason:
		item = frappe.db.get_value(f"{source_doctype} Item", {"parent": source}, "item_code")
		suggested = _last_account(company, item) or frappe.get_cached_value("Company", company, "default_expense_account") or _last_account(company)
	return {
		"allowed": bool(set(frappe.get_roles(frappe.session.user)) & PURCHASE_INVOICE_WRITE_ROLES),
		"reason": reason,
		"accounts": _purchase_accounts(company) if company else [],
		"suggestedAccount": suggested,
	}


def _apply_lines(doc, lines: list[dict] | None):
	"""`lines` is [{rowId, qty, rate}]; a line left out is removed from the bill. New lines aren't
	added here, since every line has to come from the order or receipt. None keeps every line."""
	from dms_erp.document_api import _set_rate

	if lines is None:
		return
	existing = {_row_key(row): row for row in doc.items}
	if not lines:
		frappe.throw(_("At least one line is required."), frappe.ValidationError)
	rows = []
	for line in lines:
		row = existing.get(line.get("rowId"))
		if not row:
			frappe.throw(_("That line isn't on this invoice. Reload and try again."), frappe.ValidationError)
		qty, rate = flt(line.get("qty")), flt(line.get("rate"))
		if qty <= 0:
			frappe.throw(_("Enter a quantity greater than zero for {0}.").format(row.item_code), frappe.ValidationError)
		if rate < 0:
			frappe.throw(_("Rate can't be negative."), frappe.ValidationError)
		row.qty = qty
		if flt(row.rate) != rate:
			_set_rate(row, rate)
		rows.append(row)
	doc.set("items", rows)
	for index, row in enumerate(doc.items, start=1):
		row.idx = index


def _apply_posting_date(doc, posting_date):
	if not posting_date:
		return
	if getdate(posting_date) > getdate(today()):
		frappe.throw(_("The invoice can't be dated in the future."), frappe.ValidationError)
	doc.set_posting_time = 1
	doc.posting_date = getdate(posting_date)


def _new_from(source_doctype: str, source: str):
	problem = _source_problem(source_doctype, source)
	if problem:
		frappe.throw(problem, frappe.ValidationError)
	doc = _map_from(source_doctype, source)
	if not doc.items:
		frappe.throw(_("Nothing on {0} is left to bill.").format(source), frappe.ValidationError)
	return doc


@frappe.whitelist(methods=["GET", "POST"])
def preview_purchase_invoice(
	source_doctype: str | None = None,
	source: str | None = None,
	purchase_invoice: str | None = None,
	lines: list[dict] | None = None,
	expense_account: str | None = None,
):
	"""The invoice as it would be saved, with ERPNext's own taxes and totals, without saving it.
	The form is filled from this and re-reads it as quantities or rates change, so the screen never
	works out a tax of its own. Give a source for a new invoice, or a draft's number."""
	_assert_can_read()
	if purchase_invoice:
		doc = frappe.get_doc("Purchase Invoice", purchase_invoice)
		if doc.docstatus != 0 or not _is_app_draft(doc):
			frappe.throw(_("{0} is not a draft that can be changed here.").format(purchase_invoice), frappe.ValidationError)
	else:
		doc = _new_from(source_doctype, source)
	_apply_lines(doc, lines)
	_fill_accounts(doc, expense_account, required=False)
	doc.run_method("calculate_taxes_and_totals")
	_apply_advances(doc)
	return _detail(doc)


def _apply_header(doc, bill_no, bill_date, due_date):
	doc.bill_no = (bill_no or "").strip() or None
	doc.bill_date = getdate(bill_date) if bill_date else None
	if due_date and str(doc.due_date or "") != str(getdate(due_date)):
		# A typed date replaces the terms' own schedule.
		doc.payment_terms_template = None
		doc.set("payment_schedule", [])
		doc.due_date = getdate(due_date)


@frappe.whitelist(methods=["POST"])
def create_purchase_invoice(
	source_doctype: str,
	source: str,
	bill_no: str | None = None,
	bill_date: str | None = None,
	due_date: str | None = None,
	expense_account: str | None = None,
	lines: list[dict] | None = None,
	posting_date: str | None = None,
):
	"""A draft invoice for what on the order or receipt isn't billed yet: all of it, or the `lines`
	given (see _apply_lines; their rowId is the one preview_purchase_invoice returned)."""
	_assert_can_write()
	doc = _new_from(source_doctype, source)
	_apply_lines(doc, lines)
	_fill_accounts(doc, expense_account)
	_apply_posting_date(doc, posting_date)
	_apply_header(doc, bill_no, bill_date, due_date)
	if lines is not None:
		if doc.payment_terms_template:
			doc.set("payment_schedule", [])
		doc.run_method("calculate_taxes_and_totals")
	_apply_advances(doc)
	save_as_system(doc, "insert")
	return _detail(doc)


def _apply_advances(doc):
	from dms_erp.document_api import _as_system

	with _as_system():
		apply_order_advances(doc)


def _load_draft(purchase_invoice: str):
	_assert_can_write()
	return load_app_draft("Purchase Invoice", purchase_invoice, _is_app_draft)


@frappe.whitelist(methods=["POST", "PUT"])
def update_draft_purchase_invoice(
	purchase_invoice: str,
	lines: list[dict],
	bill_no: str | None = None,
	bill_date: str | None = None,
	due_date: str | None = None,
	expense_account: str | None = None,
	posting_date: str | None = None,
):
	"""`lines` is as in _apply_lines."""
	doc = _load_draft(purchase_invoice)
	assert_not_amendment(doc)
	_apply_lines(doc, lines or [])
	_fill_accounts(doc, expense_account)
	_apply_posting_date(doc, posting_date)
	_apply_header(doc, bill_no, bill_date, due_date)
	if doc.payment_terms_template:
		doc.set("payment_schedule", [])
	doc.run_method("calculate_taxes_and_totals")
	_apply_advances(doc)
	save_as_system(doc)
	return _detail(doc)


@frappe.whitelist(methods=["POST"])
def submit_purchase_invoice(purchase_invoice: str):
	"""Books the supplier's bill."""
	doc = _load_draft(purchase_invoice)
	if doc.amended_from:
		from dms_erp.document_api import submit_amendment

		return submit_amendment("Purchase Invoice", purchase_invoice)
	if not (doc.bill_no or "").strip():
		frappe.throw(_("Enter the supplier's invoice number before submitting."), frappe.ValidationError)
	_apply_advances(doc)
	save_as_system(doc, "submit")
	return _detail(doc)


@frappe.whitelist(methods=["POST"])
def delete_draft_purchase_invoice(purchase_invoice: str):
	doc = _load_draft(purchase_invoice)
	assert_not_amendment(doc)
	frappe.delete_doc("Purchase Invoice", purchase_invoice, ignore_permissions=True)
	return {"id": purchase_invoice, "deleted": True}
