"""Cancel and amend for the staff app's sales and purchase documents (BRD C.11 trigger #5:
"amend or cancel a submitted document" is audit-locked and routes for approval with a version
diff).

One service rather than a pair of endpoints per module, because the rule is the same for all of them:
cancel needs nothing submitted hanging off the document; amend makes a draft copy of the cancelled
one, as ERPNext's own Amend does; and both cancelling and submitting the amendment run at once for
Management and queue an Approval Request for everyone else.

Linked documents are refused and named, never cancelled along with this one (ERPNext's "Cancel
All"): each of them moves stock or money and gets its own decision.

Sales Order's older "Cancelled" fulfilment stage (order_api._cancel_order_action, still what the
dealer portal raises) only marks the stage and leaves the order submitted. Cancelling here is the
real ERPNext cancel, which is what makes an order amendable.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime

from dms_erp.approvals.api import gate_authorized_action

TRIGGER = "Amend Or Cancel Submitted Document"
_MANAGERS = {"DMS Management", "System Manager"}

# roles: who may ask. date: the one header date the amendment form edits.
DOCUMENTS = {
	"Quotation": {"roles": {"DMS Sales"}, "date": "valid_till", "date_label": "Valid till"},
	"Sales Order": {"roles": {"DMS Sales"}, "date": "delivery_date", "date_label": "Expected dispatch"},
	"Delivery Note": {"roles": {"DMS Sales", "DMS Warehouse"}, "date": "posting_date", "date_label": "Posting date"},
	"Sales Invoice": {"roles": {"DMS Sales", "DMS Finance"}, "date": "due_date", "date_label": "Due date"},
	"Purchase Order": {"roles": {"DMS Purchase"}, "date": "schedule_date", "date_label": "Required by"},
	# A purchase requirement (purchase.requirement_api); it carries quantities, not money.
	"Material Request": {"roles": {"DMS Purchase"}, "date": "schedule_date", "date_label": "Required by"},
	"Purchase Invoice": {"roles": {"DMS Purchase", "DMS Finance"}, "date": "due_date", "date_label": "Due date"},
	"Purchase Receipt": {"roles": {"DMS Purchase", "DMS Warehouse"}, "date": "posting_date", "date_label": "Received on"},
	# No item lines: its draft is edited by finance.payment_entry_api, not save_amendment.
	"Payment Entry": {"roles": {"DMS Finance"}, "date": "posting_date", "date_label": "Payment date"},
}

# Submitted documents that must be cancelled first: (child table, link field, parent doctype).
_LINKED_ROWS = {
	"Quotation": [],
	"Sales Order": [
		("Delivery Note Item", "against_sales_order", "Delivery Note"),
		("Sales Invoice Item", "sales_order", "Sales Invoice"),
		("Purchase Order Item", "sales_order", "Purchase Order"),
	],
	"Delivery Note": [("Sales Invoice Item", "delivery_note", "Sales Invoice")],
	"Sales Invoice": [("Delivery Note Item", "against_sales_invoice", "Delivery Note")],
	"Material Request": [],
	"Purchase Order": [
		("Purchase Receipt Item", "purchase_order", "Purchase Receipt"),
		("Purchase Invoice Item", "purchase_order", "Purchase Invoice"),
	],
	"Purchase Invoice": [("Purchase Receipt Item", "purchase_invoice", "Purchase Receipt")],
	"Purchase Receipt": [("Purchase Invoice Item", "purchase_receipt", "Purchase Invoice")],
	"Payment Entry": [],
}
_PAYABLE = ("Sales Order", "Sales Invoice", "Purchase Order", "Purchase Invoice")
_RETURNABLE = ("Delivery Note", "Sales Invoice", "Purchase Invoice", "Purchase Receipt")


@contextmanager
def _as_system():
	"""Runs ERPNext's own document handling as Administrator, as dealer_portal_api._run_as_system
	does: copying, saving and submitting an invoice or order checks the session user's permission on
	accounts and other masters that Sales and Purchase staff deliberately don't have. Only ever used
	after this module's own role check (or Management's approval). The session is put back exactly:
	set_user alone would leave the request's session id replaced by the user name."""
	user, sid, data = frappe.session.user, frappe.session.sid, frappe.session.data
	frappe.set_user("Administrator")
	try:
		yield
	finally:
		frappe.set_user(user)
		frappe.session.sid, frappe.session.data = sid, data


def _config(doctype: str) -> dict:
	if doctype not in DOCUMENTS:
		frappe.throw(_("{0} can't be cancelled or amended from here.").format(doctype), frappe.ValidationError)
	return DOCUMENTS[doctype]


def _may_act(doctype: str) -> bool:
	return bool(set(frappe.get_roles(frappe.session.user)) & (_config(doctype)["roles"] | _MANAGERS))


def _assert_may_act(doctype: str):
	if not _may_act(doctype):
		frappe.throw(_("You don't have permission to cancel or amend a {0}.").format(doctype), frappe.PermissionError)


def _blockers(doctype: str, name: str) -> list[dict]:
	"""What has to be cancelled before this can be. Named queries rather than Frappe's own
	linked-document walk, which scans every dynamic link on the site and is the slow part of
	Desk's Cancel button. ERPNext still refuses any link missed here."""
	found: set[tuple[str, str]] = set()

	for child, field, parent in _LINKED_ROWS[doctype]:
		for row in frappe.get_all(child, filters={field: name, "docstatus": 1}, fields=["parent"], order_by=None):
			found.add((parent, row.parent))

	if doctype == "Quotation":
		# A draft order counts too: it carries this quotation's prices and could never be submitted
		# once the quotation is cancelled.
		for row in frappe.get_all(
			"Sales Order Item", filters={"prevdoc_docname": name, "docstatus": ["!=", 2]}, fields=["parent"], order_by=None
		):
			found.add(("Sales Order", row.parent))

	if doctype in _PAYABLE:
		for row in frappe.get_all(
			"Payment Entry Reference",
			filters={"reference_doctype": doctype, "reference_name": name, "docstatus": 1},
			fields=["parent"],
			order_by=None,
		):
			found.add(("Payment Entry", row.parent))

	if doctype in ("Sales Invoice", "Purchase Invoice"):
		for row in frappe.get_all(
			"Journal Entry Account",
			filters={"reference_type": doctype, "reference_name": name, "docstatus": 1},
			fields=["parent"],
			order_by=None,
		):
			found.add(("Journal Entry", row.parent))

	if doctype in _RETURNABLE:
		for other in frappe.get_all(doctype, filters={"return_against": name, "docstatus": 1}, pluck="name"):
			found.add((doctype, other))

	if doctype == "Sales Order":
		# A draft invoice too: once the order is cancelled it could never be submitted.
		for row in frappe.get_all("Sales Invoice Item", filters={"sales_order": name, "docstatus": 0}, fields=["parent"], order_by=None):
			found.add(("Sales Invoice", row.parent))
		for other in frappe.get_all("Purchase Order", filters={"custom_drop_ship_sales_order": name, "docstatus": ["!=", 2]}, pluck="name"):
			found.add(("Purchase Order", other))

	if doctype == "Material Request":
		# A draft order too: it could never be submitted once its requirement is cancelled.
		for row in frappe.get_all(
			"Purchase Order Item", filters={"material_request": name, "docstatus": ["!=", 2]}, fields=["parent"], order_by=None
		):
			found.add(("Purchase Order", row.parent))

	if doctype == "Purchase Order":
		# Not submittable, so ERPNext wouldn't stop this, but putting that truck away would then try
		# to receive against a cancelled order.
		for truck in frappe.get_all("Inward Truck", filters={"purchase_order": name, "status": ["!=", "Put-away"]}, pluck="name"):
			found.add(("Inward Truck", truck))

	return [{"doctype": dt, "name": n} for dt, n in sorted(found)]


def _assert_unblocked(doctype: str, name: str):
	blockers = _blockers(doctype, name)
	if not blockers:
		return
	listed = ", ".join(f"{b['doctype']} {b['name']}" for b in blockers[:10])
	if len(blockers) > 10:
		listed += _(" and {0} more").format(len(blockers) - 10)
	frappe.throw(_("Cancel these first: {0}.").format(listed), frappe.ValidationError)


def _tally_note(doc) -> str | None:
	"""Cancelling here never reaches Tally, so say so while there is still time to decide."""
	if doc.get("tally_sync_status") == "Synced":
		return _("This is already in Tally. Cancelling here does not cancel it there: cancel the Tally voucher by hand.")
	if doc.get("tally_voucher_no") or doc.get("tally_guid"):
		return _("This came from Tally. Cancelling here does not change Tally.")
	return None


def _amendment_of(doctype: str, name: str) -> dict | None:
	row = frappe.db.get_value(doctype, {"amended_from": name, "docstatus": ["!=", 2]}, ["name", "docstatus"], as_dict=True)
	return {"name": row.name, "draft": row.docstatus == 0} if row else None


def _pending(doctype: str, name: str) -> dict | None:
	for row in frappe.get_all(
		"Approval Request",
		filters={"status": "Pending", "trigger_type": TRIGGER, "reference_doctype": doctype, "reference_name": name},
		fields=["name", "payload"],
	):
		action = frappe.parse_json(row.payload or "{}").get("action")
		if action in ("cancel", "cancel_document"):
			return {"id": row.name, "action": "cancel"}
		if action == "submit_amendment":
			return {"id": row.name, "action": "submit"}
	return None


@frappe.whitelist(methods=["GET"])
def get_document_actions(doctype: str, name: str) -> dict:
	"""What the Cancel / Amend panel should offer for one document."""
	_config(doctype)
	doc = frappe.get_doc(doctype, name)
	allowed = _may_act(doctype)
	return {
		"doctype": doctype,
		"name": name,
		"state": ("draft", "submitted", "cancelled")[doc.docstatus],
		"allowed": allowed,
		"amendedFrom": doc.get("amended_from"),
		"amendment": _amendment_of(doctype, name) if doc.docstatus == 2 else None,
		"blockers": _blockers(doctype, name) if allowed and doc.docstatus == 1 else [],
		"pending": _pending(doctype, name),
		"tallyNote": _tally_note(doc),
	}


# ---------------- cancel ----------------


@frappe.whitelist(methods=["POST"])
def cancel_document(doctype: str, name: str, reason: str):
	_assert_may_act(doctype)
	if not (reason or "").strip():
		frappe.throw(_("Say why this is being cancelled."), frappe.ValidationError)
	if frappe.db.get_value(doctype, name, "docstatus") != 1:
		frappe.throw(_("Only a submitted document can be cancelled."), frappe.ValidationError)
	# Checked before queueing as well as on replay: Management shouldn't be asked to approve
	# something that can't happen.
	_assert_unblocked(doctype, name)

	return gate_authorized_action(
		trigger_type=TRIGGER,
		reference_doctype=doctype,
		reference_name=name,
		reason=f"{frappe.session.user} is cancelling {doctype} {name}: {reason.strip()}.",
		action_fn=_cancel_document,
		action_kwargs={"doctype": doctype, "name": name, "reason": reason.strip()},
		applier_action="cancel_document",
	)


def _cancel_document(doctype: str, name: str, reason: str | None = None) -> dict:
	"""Unguarded core of cancel_document -- see gate_authorized_action. Re-checks state and links,
	since both can change while a request waits."""
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus != 1:
		frappe.throw(_("{0} is no longer a submitted document.").format(name), frappe.ValidationError)
	_assert_unblocked(doctype, name)

	if doctype == "Sales Order":
		doc.custom_fulfillment_stage = "Cancelled"
		doc.append("custom_stage_history", {"stage": "Cancelled", "at": now_datetime(), "by": frappe.session.user, "note": reason})
	with _as_system():
		doc.flags.ignore_permissions = True
		doc.cancel()

	if doctype == "Purchase Receipt":
		from dms_erp.purchase.receipt_api import release_allocations

		release_allocations(name)

	if doctype == "Sales Order":
		# Nothing left to pick. Picked ones stay as the record of stock someone has already moved.
		for task in frappe.get_all("Pick Task", filters={"sales_order": name, "status": ["!=", "Picked"]}, pluck="name"):
			frappe.delete_doc("Pick Task", task, ignore_permissions=True, force=True)

	return {"id": name, "cancelled": True}


# ---------------- amend ----------------


def _clear_tally_fields(doc):
	"""The amendment is a new voucher: carrying the old one's Tally number or Synced mark across
	would show it as already in Tally and stop it ever being sent."""
	for df in doc.meta.fields:
		if df.fieldname.startswith(("tally_", "custom_tally_")) and df.fieldtype not in ("Section Break", "Column Break"):
			doc.set(df.fieldname, 0 if df.fieldtype == "Check" else None)


def _carry_batches(source, draft):
	"""ERPNext's cancel blanks the batch on each stock line and leaves it only in that line's
	Serial and Batch Bundle, which belongs to the cancelled voucher. Without reading it back the
	copy lost the batch and ERPNext refused to submit it. A line split over several batches
	becomes one line per batch."""
	rows = []
	for original, row in zip(source.items, draft.items, strict=True):
		if not row.meta.has_field("serial_and_batch_bundle"):
			rows.append(row)
			continue
		row.serial_and_batch_bundle = None
		if row.get("batch_no") or row.get("serial_no"):
			row.use_serial_batch_fields = 1
			rows.append(row)
			continue
		by_batch = _bundle_batches(source.name, original.name, row.get("warehouse"))
		if not by_batch:
			rows.append(row)
			continue
		factor = flt(row.get("conversion_factor")) or 1
		sign = -1 if flt(row.qty) < 0 else 1
		for batch_no, found in by_batch.items():
			line = row if len(by_batch) == 1 else frappe.copy_doc(row)
			if len(by_batch) > 1:
				line.qty = sign * found["qty"] / factor
			line.use_serial_batch_fields = 1
			line.batch_no = batch_no or None
			line.serial_no = chr(10).join(found["serials"]) or None
			rows.append(line)
	draft.set("items", rows)
	for index, row in enumerate(draft.items, start=1):
		row.idx = index


def _bundle_batches(voucher: str, row_name: str, warehouse: str | None) -> dict[str, dict]:
	"""batch ("" for serials without one) -> quantity and serial numbers, from the line's bundle."""
	filters = {"voucher_no": voucher, "voucher_detail_no": row_name}
	if warehouse:
		filters["warehouse"] = warehouse
	bundles = frappe.get_all("Serial and Batch Bundle", filters=filters, pluck="name", order_by="creation desc", limit=1)
	by_batch: dict[str, dict] = {}
	if not bundles:
		return by_batch
	for entry in frappe.get_all(
		"Serial and Batch Entry", filters={"parent": bundles[0]}, fields=["batch_no", "serial_no", "qty"], order_by="idx asc"
	):
		batch = by_batch.setdefault(entry.batch_no or "", {"qty": 0, "serials": []})
		batch["qty"] += abs(flt(entry.qty))
		if entry.serial_no:
			batch["serials"].append(entry.serial_no)
	return by_batch


@frappe.whitelist(methods=["POST"])
def amend_document(doctype: str, name: str) -> dict:
	"""A draft copy of a cancelled document, linked back through amended_from. Asking again returns
	the draft already made."""
	_assert_may_act(doctype)
	# Locked so two presses of Amend can't make two drafts.
	if frappe.db.get_value(doctype, name, "docstatus", for_update=True) != 2:
		frappe.throw(_("Only a cancelled document can be amended."), frappe.ValidationError)

	existing = _amendment_of(doctype, name)
	if existing:
		if not existing["draft"]:
			frappe.throw(_("{0} has already been amended as {1}.").format(name, existing["name"]), frappe.ValidationError)
		return _amendment(frappe.get_doc(doctype, existing["name"]))

	source = frappe.get_doc(doctype, name)
	draft = frappe.copy_doc(source)
	draft.docstatus = 0
	draft.amended_from = name
	_clear_tally_fields(draft)
	if draft.meta.has_field("items"):
		_carry_batches(source, draft)
		for row in draft.items:
			row.docstatus = 0
	else:
		for row in draft.references:
			row.docstatus = 0
	if draft.meta.has_field("status"):
		draft.status = "Draft"
	if doctype == "Sales Order":
		draft.custom_fulfillment_stage = "Confirmed"
		draft.set("custom_stage_history", [])
	author = frappe.session.user
	with _as_system():
		draft.flags.ignore_permissions = True
		draft.insert(ignore_permissions=True)
	draft.db_set("owner", author, update_modified=False)
	return _amendment(draft)


def _load_amendment(doctype: str, name: str):
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus != 0 or not doc.get("amended_from"):
		frappe.throw(_("{0} is not an amendment waiting to be submitted.").format(name), frappe.ValidationError)
	return doc


def _assert_not_waiting(doctype: str, name: str):
	if _pending(doctype, name):
		frappe.throw(
			_("{0} is waiting for approval, so it can't be changed until Management decides.").format(name),
			frappe.ValidationError,
		)


def _amendment(doc) -> dict:
	config = DOCUMENTS[doc.doctype]
	return {
		"doctype": doc.doctype,
		"name": doc.name,
		"amendedFrom": doc.amended_from,
		"dateLabel": config["date_label"],
		"date": str(doc.get(config["date"]) or ""),
		"netTotal": _totals(doc)[0],
		"grandTotal": _totals(doc)[1],
		"pending": _pending(doc.doctype, doc.name),
		"lines": [
			{"rowId": r.name, "item": r.item_code, "itemName": r.item_name, "qty": r.qty, "rate": r.rate, "amount": r.amount}
			for r in doc.get("items") or []
		],
	}


def _totals(doc) -> tuple[float, float]:
	if doc.doctype == "Payment Entry":
		return doc.paid_amount, doc.paid_amount
	if doc.doctype == "Material Request":
		return 0, 0
	return doc.net_total, doc.grand_total


@frappe.whitelist(methods=["GET"])
def get_amendment(doctype: str, name: str) -> dict:
	_assert_may_act(doctype)
	return _amendment(_load_amendment(doctype, name))


@frappe.whitelist(methods=["POST"])
def save_amendment(doctype: str, name: str, lines: list[dict], date: str | None = None) -> dict:
	"""`lines` is the whole item list: a row with `rowId` is that existing line (keeping its links to
	the order or note it came from), one without is new, and a line left out is removed."""
	_assert_may_act(doctype)
	if doctype == "Payment Entry":
		frappe.throw(_("A payment has no item lines."), frappe.ValidationError)
	doc = _load_amendment(doctype, name)
	_assert_not_waiting(doctype, name)
	if not lines:
		frappe.throw(_("At least one line is required."), frappe.ValidationError)

	with _as_system():
		_apply_amendment_edits(doc, lines, date)
	return _amendment(doc)


def _apply_amendment_edits(doc, lines: list[dict], date: str | None):
	config = DOCUMENTS[doc.doctype]
	existing = {r.name: r for r in doc.items}
	template = doc.items[0] if doc.items else None
	rows = []
	for line in lines:
		qty, rate = flt(line.get("qty")), flt(line.get("rate"))
		# A return carries negative quantities.
		if qty == 0 or (qty < 0 and not doc.get("is_return")):
			frappe.throw(_("Enter a quantity greater than zero for {0}.").format(line.get("item")), frappe.ValidationError)
		if rate < 0:
			frappe.throw(_("Rate can't be negative."), frappe.ValidationError)

		row = existing.get(line.get("rowId"))
		if row:
			row.qty = qty
			if flt(row.rate) != rate:
				_set_rate(row, rate)
		else:
			values = {"item_code": line.get("item"), "qty": qty, "rate": rate}
			for field in ("warehouse", "delivery_date", "schedule_date"):
				if template is not None and template.get(field):
					values[field] = template.get(field)
			row = doc.append("items", values)
		rows.append(row)
	doc.set("items", rows)
	for index, row in enumerate(doc.items, start=1):
		row.idx = index

	if date and str(doc.get(config["date"]) or "") != str(getdate(date)):
		doc.set(config["date"], getdate(date))
		if config["date"] == "posting_date":
			doc.set_posting_time = 1
		for row in doc.items:
			if config["date"] in ("delivery_date", "schedule_date"):
				row.set(config["date"], getdate(date))
		if config["date"] == "due_date" and doc.meta.has_field("payment_terms_template"):
			doc.payment_terms_template = None

	# Rebuilt by ERPNext from the new total; the copied one still adds up to the old amount.
	if doc.meta.has_field("payment_schedule"):
		doc.set("payment_schedule", [])
	doc.run_method("set_missing_values")
	# A purchase requirement has no currency, so there are no totals to work out.
	if doc.meta.has_field("currency"):
		doc.run_method("calculate_taxes_and_totals")
	doc.save(ignore_permissions=True)


def _set_rate(row, rate: float):
	"""A typed rate stands on its own: any discount, margin or pricing rule on the copied line
	would otherwise recalculate over it."""
	row.rate = rate
	for field, blank in (("discount_percentage", 0), ("discount_amount", 0), ("margin_rate_or_amount", 0), ("margin_type", ""), ("pricing_rules", "")):
		if row.meta.has_field(field):
			row.set(field, blank)
	# ERPNext reads a zero rate as "not entered" and puts the list rate back.
	if not rate and row.meta.has_field("price_list_rate"):
		row.price_list_rate = 0


@frappe.whitelist(methods=["POST"])
def discard_amendment(doctype: str, name: str) -> dict:
	_assert_may_act(doctype)
	_load_amendment(doctype, name)
	_assert_not_waiting(doctype, name)
	frappe.delete_doc(doctype, name, ignore_permissions=True)
	return {"discarded": True}


@frappe.whitelist(methods=["POST"])
def submit_amendment(doctype: str, name: str):
	"""Management submits it at once; anyone else sends it to Approvals, where the cancelled version
	and this draft are shown side by side (BRD C.11's "version diff")."""
	_assert_may_act(doctype)
	doc = _load_amendment(doctype, name)
	return gate_authorized_action(
		trigger_type=TRIGGER,
		reference_doctype=doctype,
		reference_name=name,
		reason=f"{frappe.session.user} is submitting {name}, an amendment of {doctype} {doc.amended_from}.",
		action_fn=_submit_amendment,
		action_kwargs={"doctype": doctype, "name": name},
		applier_action="submit_amendment",
	)


def _submit_amendment(doctype: str, name: str) -> dict:
	"""Unguarded core of submit_amendment. dms_prevalidated skips the native-submit guard: that
	guard hard-blocks discounts and channel overrides for want of an approval, and here the approval
	is what is happening. ERPNext's own validation (stock, credit limit, dates) still runs."""
	doc = _load_amendment(doctype, name)
	if doctype == "Sales Order":
		doc.append(
			"custom_stage_history",
			{"stage": "Confirmed", "at": now_datetime(), "by": frappe.session.user, "note": f"Amended from {doc.amended_from}"},
		)
	if doctype == "Purchase Receipt":
		from dms_erp.purchase.receipt_api import _assert_bays_fit

		_assert_bays_fit(doc)
	with _as_system():
		doc.flags.dms_prevalidated = True
		doc.flags.ignore_permissions = True
		doc.submit()

	if doctype == "Purchase Receipt":
		from dms_erp.purchase.receipt_api import record_allocations

		record_allocations(doc)

	# The inquiry should lead to the live document, not the cancelled one.
	field = {"Quotation": "linked_quotation", "Sales Order": "linked_sales_order"}.get(doctype)
	if field and frappe.get_meta("Inquiry").has_field(field):
		for inquiry in frappe.get_all("Inquiry", filters={field: doc.amended_from}, pluck="name"):
			frappe.db.set_value("Inquiry", inquiry, field, name)

	return {"id": name}


APPROVAL_ACTIONS = {"cancel_document": _cancel_document, "submit_amendment": _submit_amendment}


def preview(action: str, doctype: str, name: str) -> dict:
	"""Before and after for approvals.api.preview_approval, one row per item."""

	def lines(doc) -> list[dict]:
		if doc.doctype == "Payment Entry":
			# One row standing for the money, so the approver sees the amount before and after.
			label = f"{doc.payment_type}: {doc.party_name or doc.party}"
			return [{"item": label, "itemName": label, "qty": 1, "rate": doc.paid_amount, "amount": doc.paid_amount}]
		by_item: dict[str, dict] = {}
		for r in doc.items:
			row = by_item.setdefault(r.item_code, {"item": r.item_code, "itemName": r.item_name, "qty": 0, "rate": r.rate, "amount": 0})
			row["qty"] += r.qty
			row["amount"] += r.amount
		return list(by_item.values())

	doc = frappe.get_doc(doctype, name)
	if action == "cancel_document":
		return {
			"kind": "cancel",
			"beforeStage": "Submitted",
			"afterStage": "Cancelled",
			"before": lines(doc),
			"after": lines(doc),
			"beforeNetTotal": _totals(doc)[0],
			"afterNetTotal": _totals(doc)[0],
			"error": None,
		}
	original = frappe.get_doc(doctype, doc.amended_from)
	return {
		"kind": "amendment",
		"before": lines(original),
		"after": lines(doc),
		"beforeNetTotal": _totals(original)[0],
		"afterNetTotal": _totals(doc)[0],
		"error": None,
	}
