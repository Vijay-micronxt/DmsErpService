"""ERP -> Tally: what the agent fetches, for every document type that can be sent.

The agent makes one call, `get_pending_documents`, and gets back whatever is queued -- already turned into
Tally XML here, because everything that needs ERP knowledge (ledger names, godowns, batches, "N Box M peices")
is decided in the ERP where it is covered by tests, and the agent stays a courier. Delivery Notes come first:
an invoice built from one names it, so the note must be in Tally before the invoice goes. It reports each
outcome with `report_result`.

Sales Invoice keeps its own queueing in sales/tally_sync.py (written and tested before this module); this module
adds the Delivery Note and the generic calls. Each further document type is one adapter here.

Delivery Note, as Pacific's Tally holds it: the same item-invoice voucher as a Sale (items with godown and batch, the
sales ledger, tax and party lines) but not marked an invoice, and each batch carries a tracking number. Tally
numbers the voucher itself, so the tracking number sent is the ERP note's name, and a Sales voucher built from the
note names that same text (see tally_sync.dn_tracking). A note is sent once it is submitted, never when it is a
return, never when it came from Tally.
"""

import frappe
from frappe import _
from frappe.utils import cint, getdate, now_datetime

from dms_erp.sales import tally_sync
from dms_erp.sales.tally_sync import TallyMappingError
from dms_erp.warehouse import tally_push_docs
from dms_erp.warehouse import tally_settings as ts

SYNC_ROLES = ts.SYNC_ROLES
DN = "Delivery Note"

STATUS_PENDING, STATUS_SYNCED, STATUS_FAILED, STATUS_SKIPPED = "Pending", "Synced", "Failed", "Skipped"
SYNC_FIELDS = ("tally_sync_status", "tally_synced_voucher_no", "tally_synced_on", "tally_sync_error")


def delivery_voucher_type() -> str:
	return frappe.conf.get("dms_erp_tally_delivery_voucher_type") or "Delivery Note"


# ---------------------------------------------------------------- the Delivery Note voucher


def default_income_account(item_code: str, company: str) -> str | None:
	"""The ledger a delivery note's line is booked to in Tally. A Delivery Note line carries no income account
	(only an invoice line does), so it is the item's default for the company, then its group's, then the company's."""
	for doctype, parent_field, parent in (
		("Item Default", "parent", item_code),
		("Item Group Default", "parent", frappe.get_cached_value("Item", item_code, "item_group")),
	):
		account = frappe.db.get_value(doctype, {parent_field: parent, "company": company}, "income_account")
		if account:
			return account
	return frappe.get_cached_value("Company", company, "default_income_account")


def build_delivery_note_xml(doc) -> str:
	def account(row):
		found = default_income_account(row.item_code, doc.company)
		if not found:
			raise TallyMappingError(_("Row {0} ({1}): no sales (income) account to book the line to; set one on the item or the company.").format(row.idx, row.item_code))
		return found

	return tally_sync.build_stock_voucher_xml(
		doc,
		voucher_type=delivery_voucher_type(),
		invoice=False,
		account_for_row=account,
		tracking_for_row=lambda _row: doc.name,
		narration=_("ERP Delivery Note {0}").format(doc.name),
	)


# ---------------------------------------------------------------- queueing a delivery note


def _never_block(fn):
	"""A problem with the Tally housekeeping is logged and the save goes on: a delivery note must never fail to
	submit, update or cancel because of the sync."""

	def run(doc, method=None):
		try:
			fn(doc)
		except Exception:  # noqa: BLE001 -- by design, see the docstring
			frappe.log_error(title=f"Tally sync hook failed ({doc.doctype} {doc.name})")

	return run


def _state(doc) -> dict:
	"""The sync fields as they really stand (see sales.tally_sync._sync_state for why the copy Frappe loaded before
	saving is the true one)."""
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	if not before:
		return {f: doc.get(f) for f in SYNC_FIELDS}
	state = {f: before.get(f) for f in SYNC_FIELDS}
	if any(doc.get(f) != state[f] for f in SYNC_FIELDS):
		_set(doc.doctype, doc.name, **state)
		for f, v in state.items():
			doc.set(f, v)
	return state


def _set(doctype, name, **values):
	frappe.db.set_value(doctype, name, values, update_modified=False)


def _queue(doc, state):
	if doc.docstatus != 1:
		return
	if not (cint(doc.get("sync_to_tally")) or ts.auto_push_applies(DN, doc.posting_date)):
		return
	if state.get("tally_sync_status") in (STATUS_PENDING, STATUS_SYNCED):
		return
	if doc.get("tally_voucher_no") or doc.get("tally_guid"):
		return _skip(doc, _("This delivery note came from Tally, so it is not sent back."))
	if cint(doc.get("is_return")):
		return _skip(doc, _("Returned goods are not sent to Tally yet."))
	_set(doc.doctype, doc.name, sync_to_tally=1, tally_sync_status=STATUS_PENDING, tally_sync_error=None)


def _skip(doc, why):
	_set(doc.doctype, doc.name, tally_sync_status=STATUS_SKIPPED, tally_sync_error=why)
	ts.write_log(ts.PUSH, "Skipped", doc.doctype, doc.name, message=why)


@_never_block
def on_submit(doc):
	if ts.push_enabled(DN):  # off (the default): nothing else is even looked at
		_queue(doc, _state(doc))


@_never_block
def on_update_after_submit(doc):
	"""Ticking Sync to Tally on a submitted note queues it, as does re-ticking a failed one (the retry). The state is
	put back first whatever the switch says, so a stale copy cannot undo a Synced mark."""
	state = _state(doc)
	if ts.push_enabled(DN):
		_queue(doc, state)


@_never_block
def on_cancel(doc):
	state = _state(doc)
	if state.get("tally_sync_status") == STATUS_PENDING:
		_set(doc.doctype, doc.name, tally_sync_status=STATUS_SKIPPED, tally_sync_error=_("Cancelled in the ERP before it reached Tally."))
	elif state.get("tally_sync_status") == STATUS_SYNCED:
		_set(
			doc.doctype,
			doc.name,
			**{**state, "tally_sync_error": _("Cancelled in the ERP after syncing: cancel Tally voucher {0} in Tally by hand.").format(state.get("tally_synced_voucher_no") or doc.name)},
		)


# ---------------------------------------------------------------- the agent's calls


@frappe.whitelist(methods=["POST"])
def get_pending_documents(limit: int = 20):
	"""Everything queued for Tally across the switched-on types, as [{"doctype", "name", "voucher_number",
	"reference", "voucher_type", "date", "voucher_xml"}], Delivery Notes first. A document that cannot be converted
	is marked Failed with the reason, not left to block the rest. A write, hence POST."""
	frappe.only_for(SYNC_ROLES)
	limit = min(cint(limit) or 20, 100)
	out = []
	if ts.push_enabled(DN):
		out += _pending_delivery_notes(limit)
	if tally_sync._on() or tally_sync._credit_on():
		for inv in tally_sync.get_pending_invoices(limit):
			out.append(
				{
					"doctype": "Sales Invoice",
					"name": inv["invoice"],
					"voucher_number": inv["voucher_number"],
					"reference": inv["reference"],
					"voucher_type": inv["voucher_type"],
					"date": inv["date"],
					"voucher_xml": inv["voucher_xml"],
				}
			)
	# Purchases, receipts, payments, journals and stock transfers go after the sales documents (a payment settles
	# an invoice that must already be in Tally).
	out += tally_push_docs.pending_documents(limit)
	return out


def _pending_delivery_notes(limit: int) -> list[dict]:
	names = frappe.get_all(
		DN,
		filters={"docstatus": 1, "sync_to_tally": 1, "tally_sync_status": STATUS_PENDING},
		pluck="name",
		order_by="posting_date asc, creation asc",
		limit=limit,
	)
	out = []
	for name in names:
		doc = frappe.get_doc(DN, name)
		try:
			out.append(
				{
					"doctype": DN,
					"name": name,
					"voucher_number": name,
					"reference": name,
					"voucher_type": delivery_voucher_type(),
					"date": getdate(doc.posting_date).strftime("%Y%m%d"),
					"voucher_xml": build_delivery_note_xml(doc),
				}
			)
		except TallyMappingError as e:
			_set(DN, name, tally_sync_status=STATUS_FAILED, tally_sync_error=str(e))
			ts.write_log(ts.PUSH, "Failed", DN, name, delivery_voucher_type(), message=str(e))
	return out


@frappe.whitelist(methods=["POST"])
def report_result(doctype: str, name: str, ok, tally_voucher_no: str | None = None, error: str | None = None):
	"""The agent's answer for one document. First answer wins (a retry after a network blip changes nothing)."""
	frappe.only_for(SYNC_ROLES)
	if doctype == "Sales Invoice":
		return tally_sync.report_sync_result(name, ok, tally_voucher_no, error)
	if doctype in tally_push_docs.ADAPTERS:
		return tally_push_docs.report(doctype, name, ok, tally_voucher_no, error)
	if doctype != DN:
		frappe.throw(_("{0} is not sent to Tally.").format(doctype), frappe.ValidationError)
	if not ts.push_enabled(DN):
		frappe.throw(_("Sending Delivery Notes to Tally is switched off (Tally Sync Settings)."), frappe.ValidationError)
	if frappe.db.get_value(DN, name, "tally_sync_status") != STATUS_PENDING:
		return {"updated": False}
	if cint(ok):
		_set(DN, name, tally_sync_status=STATUS_SYNCED, tally_sync_error=None, tally_synced_voucher_no=tally_voucher_no or name, tally_synced_on=now_datetime())
		ts.write_log(ts.PUSH, "Success", DN, name, delivery_voucher_type(), tally_voucher_no or name, message="Sent to Tally.")
	else:
		why = (error or _("Tally rejected the voucher."))[:1000]
		_set(DN, name, tally_sync_status=STATUS_FAILED, tally_sync_error=why)
		ts.write_log(ts.PUSH, "Failed", DN, name, delivery_voucher_type(), message=why)
	return {"updated": True}
