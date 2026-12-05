"""Payment Entries raised from a sales or purchase document: draft, submit, and (through
document_api) cancel and amend. The same thing as ERPNext's Create > Payment on a Sales Order, Sales
Invoice, Purchase Order or Purchase Invoice, and built on its own mapper, so party accounts and the
reference against the document are ERPNext's, never re-derived here.

Money against a Sales Order is an advance: submitting it raises the order's advance_paid, which is
what the dispatch gate reads (sales.advance), so no separate confirmation is needed.

Limited to Finance and Management, like the payments list: these move bank and cash balances. A
payment keyed in Tally as well as here would be booked twice."""

import frappe
from frappe import _
from frappe.utils import flt, getdate, today

from dms_erp.document_drafts import STATES, assert_not_amendment, assert_roles, from_tally, load_app_draft, save_as_system

PAYMENT_ROLES = {"DMS Finance", "DMS Management", "System Manager"}
SOURCES = ("Sales Order", "Sales Invoice", "Purchase Order", "Purchase Invoice")
_INVOICES = ("Sales Invoice", "Purchase Invoice")
_RECEIVING = ("Sales Order", "Sales Invoice")


def _allowed() -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & PAYMENT_ROLES)


def _assert_may_pay():
	assert_roles(PAYMENT_ROLES, _("Only Finance or Management can record payments."))


def _is_app_draft(doc) -> bool:
	return not from_tally(doc) and doc.payment_type in ("Receive", "Pay") and bool(doc.party)


def _load_draft(payment: str):
	_assert_may_pay()
	return load_app_draft("Payment Entry", payment, _is_app_draft)


def _source(doctype: str, name: str):
	if doctype not in SOURCES:
		frappe.throw(_("A payment can't be raised from a {0}.").format(doctype), frappe.ValidationError)
	return frappe.get_doc(doctype, name)


def _outstanding(doc) -> float:
	if doc.doctype in _INVOICES:
		return flt(doc.outstanding_amount, 2)
	total = flt(doc.get("rounded_total")) or flt(doc.grand_total)
	return flt(total - flt(doc.get("advance_paid")), 2)


def _drafted(doctype: str, name: str, excluding: str | None = None) -> float:
	"""Already sitting in other drafts, which ERPNext's outstanding doesn't count yet."""
	rows = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": doctype, "reference_name": name, "docstatus": 0},
		fields=["parent", "allocated_amount"],
		order_by=None,
	)
	return flt(sum(flt(r.allocated_amount) for r in rows if r.parent != excluding), 2)


def _problem(doc) -> str | None:
	if doc.docstatus != 1:
		return _("Submit {0} first.").format(doc.name)
	if doc.get("is_return"):
		return _("Refunds against a return are recorded in ERP Desk.")
	if doc.doctype in ("Sales Order", "Purchase Order") and flt(doc.get("per_billed")) >= 99.999:
		return _("{0} is billed in full. Record the payment on its invoice.").format(doc.name)
	if doc.doctype in ("Sales Order", "Purchase Order") and doc.status == "Closed":
		return _("{0} is closed.").format(doc.name)
	if _outstanding(doc) <= 0.005:
		return _("Nothing is outstanding on {0}.").format(doc.name)
	if _outstanding(doc) - _drafted(doc.doctype, doc.name) <= 0.005:
		return _("Draft payments already cover what is outstanding. Submit or delete them first.")
	return None


def _bank_accounts(company: str) -> list[dict]:
	rows = frappe.get_all(
		"Account",
		filters={"company": company, "account_type": ["in", ["Bank", "Cash"]], "is_group": 0, "disabled": 0},
		fields=["name", "account_name", "account_type"],
		order_by="account_type asc, name asc",
	)
	return [{"id": r.name, "name": r.account_name or r.name, "type": r.account_type} for r in rows]


def _modes(company: str) -> list[dict]:
	defaults = dict(
		frappe.get_all("Mode of Payment Account", filters={"company": company}, fields=["parent", "default_account"], as_list=True)
	)
	return [
		{"name": m.name, "type": m.type, "account": defaults.get(m.name)}
		for m in frappe.get_all("Mode of Payment", filters={"enabled": 1}, fields=["name", "type"], order_by="name asc")
	]


def _serialize(doc) -> dict:
	receiving = doc.payment_type == "Receive"
	account = doc.paid_to if receiving else doc.paid_from
	return {
		"id": doc.name,
		"state": STATES[doc.docstatus or 0],
		"editable": doc.docstatus == 0 and _is_app_draft(doc),
		"amendedFrom": doc.amended_from,
		"company": doc.company,
		"direction": doc.payment_type,
		"party": doc.party,
		"partyName": doc.party_name or doc.party,
		"date": doc.posting_date,
		"amount": doc.paid_amount,
		"mode": doc.mode_of_payment,
		"account": account,
		"referenceNo": doc.reference_no,
		"referenceDate": doc.reference_date,
		"remarks": doc.remarks if doc.get("custom_remarks") else None,
		"allocations": [
			{"doctype": r.reference_doctype, "name": r.reference_name, "amount": r.allocated_amount} for r in doc.references
		],
	}


@frappe.whitelist(methods=["GET"])
def get_payment_options(doctype: str, name: str) -> dict:
	"""What the payment panel on one document needs. Someone without the role gets {allowed: false}
	and nothing else, so the panel can simply not appear."""
	if not _allowed():
		return {"allowed": False}
	doc = _source(doctype, name)
	names = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": doctype, "reference_name": name},
		pluck="parent",
		order_by=None,
	)
	payments = []
	for payment in sorted(set(names), reverse=True):
		entry = frappe.get_doc("Payment Entry", payment)
		allocated = sum(
			flt(r.allocated_amount) for r in entry.references if r.reference_doctype == doctype and r.reference_name == name
		)
		payments.append({**_serialize(entry), "allocated": allocated})
	reason = _problem(doc)
	# A fully billed order's own total says nothing about what is still owed: that is on the invoice.
	billed = doctype in ("Sales Order", "Purchase Order") and flt(doc.get("per_billed")) >= 99.999
	return {
		"allowed": True,
		"reason": reason,
		"direction": "Receive" if doctype in _RECEIVING else "Pay",
		"outstanding": None if billed else (max(_outstanding(doc), 0) if doc.docstatus == 1 else 0),
		"suggested": max(flt(_outstanding(doc) - _drafted(doctype, name), 2), 0) if not reason else 0,
		"modes": _modes(doc.company),
		"accounts": _bank_accounts(doc.company),
		"payments": payments,
	}


@frappe.whitelist(methods=["GET"])
def get_payment_choices(payment: str) -> dict:
	"""A payment with the modes and accounts its editor offers."""
	_assert_may_pay()
	doc = frappe.get_doc("Payment Entry", payment)
	return {"payment": _serialize(doc), "modes": _modes(doc.company), "accounts": _bank_accounts(doc.company)}


@frappe.whitelist(methods=["GET"])
def list_draft_payments() -> list[dict]:
	"""Payments prepared here and not yet posted. Drafts from the Tally import aren't included:
	those are checked in Desk."""
	_assert_may_pay()
	docs = [frappe.get_doc("Payment Entry", n) for n in frappe.get_all("Payment Entry", filters={"docstatus": 0}, pluck="name", order_by="creation desc", limit=200)]
	return [_serialize(d) for d in docs if _is_app_draft(d)]


def _check_instrument(account: str, reference_no: str | None):
	if frappe.db.get_value("Account", account, "account_type") == "Bank" and not (reference_no or "").strip():
		frappe.throw(_("Enter the cheque or transaction number for a bank payment."), frappe.ValidationError)


def _check_account(company: str, account: str | None) -> str:
	if account not in {a["id"] for a in _bank_accounts(company)}:
		frappe.throw(_("Choose the bank or cash account."), frappe.ValidationError)
	return account


def _allocate(doc, amount: float):
	"""Spreads the amount over the entry's references in order (an order with payment terms has one
	per term). Anything a reference can't take stays unallocated on the party."""
	remaining: dict[tuple, float] = {}
	left = amount
	for row in doc.references:
		key = (row.reference_doctype, row.reference_name)
		if key not in remaining:
			if row.reference_doctype in SOURCES:
				source = frappe.get_doc(row.reference_doctype, row.reference_name)
				remaining[key] = max(_outstanding(source) - _drafted(*key, excluding=doc.name), 0)
			else:
				remaining[key] = flt(row.allocated_amount)
		cap = remaining[key]
		if row.get("payment_term") and flt(row.get("payment_term_outstanding")):
			cap = min(cap, flt(row.payment_term_outstanding))
		take = flt(min(left, cap), 2)
		row.allocated_amount = take
		remaining[key] -= take
		left = flt(left - take, 2)
	doc.set("references", [row for row in doc.references if flt(row.allocated_amount)])


def _apply(doc, amount, account, mode, reference_no, reference_date, posting_date, remarks):
	amount = flt(amount, 2)
	if amount <= 0:
		frappe.throw(_("Enter an amount greater than zero."), frappe.ValidationError)
	account = _check_account(doc.company, account)
	_check_instrument(account, reference_no)
	posting = getdate(posting_date or today())
	if posting > getdate(today()):
		frappe.throw(_("A payment can't be dated in the future."), frappe.ValidationError)

	side = "paid_to" if doc.payment_type == "Receive" else "paid_from"
	doc.set(side, account)
	currency = frappe.db.get_value("Account", account, "account_currency")
	doc.set(f"{side}_account_currency", currency)
	doc.paid_amount = doc.received_amount = amount
	doc.posting_date = posting
	doc.mode_of_payment = mode or None
	doc.reference_no = (reference_no or "").strip() or None
	doc.reference_date = getdate(reference_date or posting) if doc.reference_no else None
	if (remarks or "").strip():
		doc.custom_remarks = 1
		doc.remarks = remarks.strip()
	else:
		doc.custom_remarks = 0


@frappe.whitelist(methods=["POST"])
def create_payment(
	doctype: str,
	name: str,
	amount: float,
	account: str,
	mode: str | None = None,
	reference_no: str | None = None,
	reference_date: str | None = None,
	posting_date: str | None = None,
	remarks: str | None = None,
):
	"""A draft payment against one document. `account` is the bank or cash ledger the money goes
	into (a receipt) or comes out of (a payment). Nothing is posted until it is submitted."""
	_assert_may_pay()
	source = _source(doctype, name)
	problem = _problem(source)
	if problem:
		frappe.throw(problem, frappe.ValidationError)
	available = flt(_outstanding(source) - _drafted(doctype, name), 2)
	if flt(amount, 2) > available + 0.005:
		frappe.throw(_("Only {0} is left to pay on {1}.").format(available, name), frappe.ValidationError)
	account = _check_account(source.company, account)

	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	from dms_erp.document_api import _as_system

	with _as_system():
		doc = get_payment_entry(doctype, name, bank_account=account)
	_apply(doc, amount, account, mode, reference_no, reference_date, posting_date, remarks)
	_allocate(doc, flt(amount, 2))
	save_as_system(doc, "insert")
	return _serialize(doc)


@frappe.whitelist(methods=["POST", "PUT"])
def update_draft_payment(
	payment: str,
	amount: float,
	account: str,
	mode: str | None = None,
	reference_no: str | None = None,
	reference_date: str | None = None,
	posting_date: str | None = None,
	remarks: str | None = None,
):
	"""Also how an amendment of a cancelled payment is corrected before it is submitted again."""
	from dms_erp.document_api import _assert_not_waiting

	doc = _load_draft(payment)
	_assert_not_waiting("Payment Entry", payment)
	changed = flt(amount, 2) != flt(doc.paid_amount, 2)
	if changed:
		limit = None
		for row in doc.references:
			if row.reference_doctype in SOURCES:
				source = frappe.get_doc(row.reference_doctype, row.reference_name)
				room = max(_outstanding(source) - _drafted(row.reference_doctype, row.reference_name, excluding=payment), 0)
				limit = {**(limit or {}), (row.reference_doctype, row.reference_name): room}
		if limit and flt(amount, 2) > flt(sum(limit.values()), 2) + 0.005:
			frappe.throw(_("Only {0} is left to pay.").format(flt(sum(limit.values()), 2)), frappe.ValidationError)
	_apply(doc, amount, account, mode, reference_no, reference_date, posting_date, remarks)
	if changed:
		_allocate(doc, flt(amount, 2))
	save_as_system(doc)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def submit_payment(payment: str):
	"""Posts the money."""
	doc = _load_draft(payment)
	if doc.amended_from:
		from dms_erp.document_api import submit_amendment

		return submit_amendment("Payment Entry", payment)
	save_as_system(doc, "submit")
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def delete_draft_payment(payment: str):
	doc = _load_draft(payment)
	assert_not_amendment(doc)
	frappe.delete_doc("Payment Entry", payment, ignore_permissions=True)
	return {"id": payment, "deleted": True}
