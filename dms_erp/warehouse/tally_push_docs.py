"""ERP -> Tally for the document types beyond Sales Invoice and Delivery Note: Credit Note (a Sales Invoice return),
Payment Entry, Purchase Invoice (and its return, a Debit Note), Purchase Receipt, Journal Entry and Stock Entry
(a transfer between godowns).

Same arrangement as the Delivery Note and Sales Invoice (see tally_push): every document is turned into Tally XML
here, where it is covered by tests, and the agent only carries it. Each type is queued when it is submitted,
the type is ticked in Tally Sync Settings and the document is dated on or after the "only documents dated from" day;
a document that came from Tally is never sent back.

Decisions worth knowing:

- Directions follow Tally's import sign convention (debit negative and ISDEEMEDPOSITIVE Yes, credit positive):
  a purchase or a credit note brings stock in (stock, ledger and tax lines are debits, the party is the credit);
  a sale or a debit note takes stock out (the reverse).
- An invoice is an open BILL on the party in Tally, and a receipt, payment, credit or debit note settles it
  "Agst Ref". The bill is named as Tally knows it: the bill name a Tally-made invoice already has, the supplier's
  invoice number for a purchase this ERP sent, the ERP name for a sale this ERP sent. A payment against an
  ERP invoice that has not reached Tally yet waits for it (it stays Pending); against one that never will, the
  amount goes on account as an advance.
- REFERENCE on every voucher is the ERP document name, which is how the agent finds the voucher again and never
  sends one twice. A purchase's supplier invoice number therefore travels as its bill name and in the narration,
  not in Tally's Reference field.
- What cannot be mapped honestly is not guessed: a payment with deductions, a stock entry that is not a transfer,
  an item with no batch, a ledger with no account are marked Failed with the reason, never sent half-right.
"""

from xml.sax.saxutils import escape

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime

from dms_erp.sales import tally_sync as TS
from dms_erp.sales.tally_sync import TallyMappingError, TallyWaiting
from dms_erp.warehouse import tally_settings as ts

STATUS_PENDING, STATUS_SYNCED, STATUS_FAILED, STATUS_SKIPPED = "Pending", "Synced", "Failed", "Skipped"
SYNC_FIELDS = ("tally_sync_status", "tally_synced_voucher_no", "tally_synced_on", "tally_sync_error")
x = escape


def _conf(key: str, default: str) -> str:
	return frappe.conf.get(key) or default


def purchase_voucher_type() -> str:
	return _conf("dms_erp_tally_purchase_voucher_type", "Purchase (New)")


def credit_note_voucher_type() -> str:
	return _conf("dms_erp_tally_credit_note_voucher_type", "Credit Note")


def debit_note_voucher_type() -> str:
	return _conf("dms_erp_tally_debit_note_voucher_type", "Debit Note")


def receipt_note_voucher_type() -> str:
	return _conf("dms_erp_tally_receipt_note_voucher_type", "Receipt Note")


def journal_voucher_type() -> str:
	return _conf("dms_erp_tally_journal_voucher_type", "Journal")


def stock_journal_voucher_type() -> str:
	return _conf("dms_erp_tally_stock_journal_voucher_type", "Stock Journal")


# ---------------------------------------------------------------- shared pieces


def _date(value) -> str:
	return getdate(value).strftime("%Y%m%d")


def _ledger(account: str, company: str) -> str:
	return TS.tally_ledger_name(account, company)


def bill_name(doctype: str, name: str) -> str | None:
	"""What Tally calls the open bill of an ERP invoice, or None when the invoice is not in Tally and never will be.
	Raises TallyWaiting when the invoice is on its way (queued or failed), so the document that settles it waits."""
	meta = frappe.get_meta(doctype)
	fields = [f for f in ("tally_bill_no", "tally_voucher_no", "tally_sync_status", "bill_no") if meta.has_field(f)]
	d = frappe.db.get_value(doctype, name, fields, as_dict=True) or frappe._dict()
	if d.get("tally_bill_no"):
		return d.tally_bill_no
	if d.get("tally_voucher_no"):  # came from Tally: its bill is named after its voucher
		return d.tally_voucher_no
	status = d.get("tally_sync_status")
	if status == STATUS_SYNCED:
		return (d.get("bill_no") or name) if doctype == "Purchase Invoice" else name
	if status in (STATUS_PENDING, STATUS_FAILED):
		raise TallyWaiting(_("Waiting for {0} {1} to reach Tally first.").format(doctype, name))
	return None


def _party_ledger_name(party_type: str, party: str) -> str:
	field = "customer_name" if party_type == "Customer" else "supplier_name"
	return frappe.get_cached_value(party_type, party, field) or party


def _bill_xml(name: str, kind: str, amount: float) -> str:
	return f"<BILLALLOCATIONS.LIST><NAME>{x(name)}</NAME><BILLTYPE>{kind}</BILLTYPE><AMOUNT>{amount:.2f}</AMOUNT></BILLALLOCATIONS.LIST>"


def _wrap(vtype: str, view: str, doc, body: str, narration: str) -> str:
	return (
		f'<VOUCHER VCHTYPE="{x(vtype)}" ACTION="Create" OBJVIEW="{view}">'
		f"<DATE>{_date(doc.posting_date)}</DATE><EFFECTIVEDATE>{_date(doc.posting_date)}</EFFECTIVEDATE>"
		f"<VOUCHERTYPENAME>{x(vtype)}</VOUCHERTYPENAME><VOUCHERNUMBER>{x(doc.name)}</VOUCHERNUMBER>"
		f"<REFERENCE>{x(doc.name)}</REFERENCE>"
		f"{body}"
		f"<NARRATION>{x(narration)}</NARRATION></VOUCHER>"
	)


# ---------------------------------------------------------------- stock vouchers with a party (purchase, notes)


def _allocations(row):
	"""[(warehouse, batch, qty)] of a stock line. A purchase invoice line billed from a Purchase Receipt has no batch of its
	own: the receipt line it came from does."""
	found = TS._row_allocations(row)
	if found or not row.get("pr_detail"):
		return found
	pr = frappe.db.get_value("Purchase Receipt Item", row.pr_detail, ["warehouse", "batch_no", "serial_and_batch_bundle", "stock_qty"], as_dict=True)
	if pr and pr.serial_and_batch_bundle:
		return TS._bundle_entries(pr.serial_and_batch_bundle, pr.warehouse or row.get("warehouse"))
	if pr and pr.batch_no:
		return [(pr.warehouse or row.get("warehouse"), pr.batch_no, flt(row.get("stock_qty") or row.qty))]
	return []


def pr_tracking(row):
	"""The tracking number Tally knows a purchase line's Receipt Note by, or None when the purchase moves the stock itself
	(as dn_tracking does for sales): a receipt this ERP sent has its ERP name, one from Tally its own voucher number, one
	still on its way makes the invoice wait."""
	if not row.get("pr_detail"):
		return None
	pr = frappe.db.get_value("Purchase Receipt Item", row.pr_detail, "parent")
	if not pr:
		return None
	meta = frappe.get_meta("Purchase Receipt")
	fields = [f for f in ("tally_voucher_no", "tally_sync_status") if meta.has_field(f)]
	note = frappe.db.get_value("Purchase Receipt", pr, fields, as_dict=True) if fields else frappe._dict()
	if note.get("tally_voucher_no"):
		return note.tally_voucher_no
	status = note.get("tally_sync_status")
	if status == STATUS_SYNCED:
		return pr
	if status in (STATUS_PENDING, STATUS_FAILED):
		raise TallyWaiting(_("Waiting for Purchase Receipt {0} to reach Tally first.").format(pr))
	return None


def _stock_voucher(doc, *, vtype, inward, invoice, party_type, party, bill, account_for_row, tracking, narration, view="Invoice Voucher View"):
	"""A Tally item voucher for a submitted ERP document with stock lines, a party and tax lines.

	`inward`: stock comes in (purchase, receipt note, credit note), so lines and charges are debits and the party is
	the credit; otherwise stock goes out (sale, debit note) and it is the reverse. Everything is read as a magnitude, a
	return's negative quantities and amounts included, and given its sign here."""
	line_amounts = [abs(flt(r.get("base_net_amount") if r.get("base_net_amount") is not None else r.amount, 2)) for r in doc.items]
	net_total = abs(flt(doc.get("base_net_total"), 2))
	drift = flt(net_total - sum(line_amounts), 2) if net_total else 0
	if line_amounts and drift and abs(drift) <= 0.05 * len(line_amounts):
		line_amounts[-1] = flt(line_amounts[-1] + drift, 2)

	def side(amount: float, debit: bool):
		"""(ISDEEMEDPOSITIVE, signed AMOUNT) for a magnitude on the debit or the credit side."""
		return ("Yes", -abs(amount)) if debit else ("No", abs(amount))

	entries, items_total = [], 0.0
	for row, amount in zip(doc.items, line_amounts, strict=True):
		item = row.item_code
		stock_uom = row.get("stock_uom") or frappe.get_cached_value("Item", item, "stock_uom")
		qty = abs(flt(row.get("stock_qty") or row.qty))
		if not qty:
			raise TallyMappingError(_("Row {0} ({1}) has no quantity.").format(row.idx, item))
		pieces = TS.piece_unit(item, stock_uom)
		rate = amount / qty
		items_total += amount
		has_batch = cint(frappe.get_cached_value("Item", item, "has_batch_no"))
		allocs = [(w, b, abs(q)) for w, b, q in _allocations(row)] if has_batch else [(row.warehouse, None, qty)]
		if has_batch and not allocs:
			raise TallyMappingError(_("Row {0} ({1}): no batch found on the document, and Tally needs one.").format(row.idx, item))
		if abs(sum(q for _w, _b, q in allocs) - qty) > 0.0001:
			raise TallyMappingError(_("Row {0} ({1}): batches add up to {2} but the document has {3}.").format(row.idx, item, flt(sum(q for _w, _b, q in allocs), 6), qty))
		flag, signed = side(amount, inward)
		track = tracking(row) if callable(tracking) else tracking
		batches, remaining = [], amount
		for i, (warehouse, batch, bqty) in enumerate(allocs):
			if not warehouse:
				raise TallyMappingError(_("Row {0} ({1}) has no warehouse.").format(row.idx, item))
			bamount = remaining if i == len(allocs) - 1 else flt(rate * bqty, 2)
			remaining = flt(remaining - bamount, 2)
			batches.append(
				"<BATCHALLOCATIONS.LIST>"
				f"<GODOWNNAME>{x(TS.tally_godown_name(warehouse))}</GODOWNNAME>"
				+ (f"<BATCHNAME>{x(TS.tally_batch_name(batch, item))}</BATCHNAME>" if batch else "")
				+ (f"<TRACKINGNUMBER>{x(track)}</TRACKINGNUMBER>" if track else "")
				+ f"<AMOUNT>{side(bamount, inward)[1]:.2f}</AMOUNT>"
				f"<ACTUALQTY>{x(TS.tally_qty(bqty, stock_uom, pieces))}</ACTUALQTY><BILLEDQTY>{x(TS.tally_qty(bqty, stock_uom, pieces))}</BILLEDQTY>"
				"</BATCHALLOCATIONS.LIST>"
			)
		account = account_for_row(row)
		if not account:
			raise TallyMappingError(_("Row {0} ({1}): no ledger to book the line to.").format(row.idx, item))
		entries.append(
			"<ALLINVENTORYENTRIES.LIST>"
			f"<STOCKITEMNAME>{x(item)}</STOCKITEMNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE>"
			f"<RATE>{rate:.4f}/{x(stock_uom)}</RATE><AMOUNT>{signed:.2f}</AMOUNT>"
			f"<ACTUALQTY>{x(TS.tally_qty(qty, stock_uom, pieces))}</ACTUALQTY><BILLEDQTY>{x(TS.tally_qty(qty, stock_uom, pieces))}</BILLEDQTY>"
			+ "".join(batches)
			+ f"<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>{x(_ledger(account, doc.company))}</LEDGERNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE><AMOUNT>{signed:.2f}</AMOUNT></ACCOUNTINGALLOCATIONS.LIST>"
			"</ALLINVENTORYENTRIES.LIST>"
		)

	charges = []  # (ledger, signed magnitude): taxes and round off, + adds to the total
	for tax in doc.get("taxes") or []:
		amt = abs(flt(tax.get("base_tax_amount_after_discount_amount"), 2)) * (-1 if tax.get("add_deduct_tax") == "Deduct" else 1)
		if amt:
			charges.append((_ledger(tax.account_head, doc.company), amt))
	total = abs(flt(doc.get("base_rounded_total") or doc.get("base_grand_total"), 2))
	round_off = abs(flt(doc.get("base_rounding_adjustment"), 2)) * (1 if flt(doc.get("base_rounding_adjustment")) >= 0 else -1)
	gap = flt(total - items_total - sum(a for _l, a in charges) - round_off, 2)
	if gap and abs(gap) <= 0.05:
		round_off = flt(round_off + gap, 2)
	if round_off:
		account = frappe.get_cached_value("Company", doc.company, "round_off_account")
		if not account:
			raise TallyMappingError(_("Company {0} has no Round Off account.").format(doc.company))
		charges.append((_ledger(account, doc.company), round_off))
	if abs(flt(items_total + sum(a for _l, a in charges), 2) - total) >= 0.005:
		raise TallyMappingError(_("Items + taxes + round off ({0}) don't add up to the document total ({1}).").format(flt(items_total + sum(a for _l, a in charges), 2), total))

	flag, signed = side(total, not inward)
	ledgers = [
		"<LEDGERENTRIES.LIST>"
		f"<LEDGERNAME>{x(_party_ledger_name(party_type, party))}</LEDGERNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
		f"<AMOUNT>{signed:.2f}</AMOUNT>" + (bill(signed) if bill else "") + "</LEDGERENTRIES.LIST>"
	]
	for ledger, amt in charges:
		cflag, csigned = side(amt, inward == (amt > 0))
		ledgers.append(f"<LEDGERENTRIES.LIST><LEDGERNAME>{x(ledger)}</LEDGERNAME><ISDEEMEDPOSITIVE>{cflag}</ISDEEMEDPOSITIVE><AMOUNT>{csigned:.2f}</AMOUNT></LEDGERENTRIES.LIST>")

	party_name = _party_ledger_name(party_type, party)
	head = (
		f'<VOUCHER VCHTYPE="{x(vtype)}" ACTION="Create" OBJVIEW="{view}">'
		f"<DATE>{_date(doc.posting_date)}</DATE><EFFECTIVEDATE>{_date(doc.posting_date)}</EFFECTIVEDATE>"
		f"<VOUCHERTYPENAME>{x(vtype)}</VOUCHERTYPENAME><VOUCHERNUMBER>{x(doc.name)}</VOUCHERNUMBER><REFERENCE>{x(doc.name)}</REFERENCE>"
		f"<PARTYLEDGERNAME>{x(party_name)}</PARTYLEDGERNAME>"
		+ (f"<BASICBUYERNAME>{x(party_name)}</BASICBUYERNAME>" if party_type == "Customer" else "")
		+ f"<PERSISTEDVIEW>{view}</PERSISTEDVIEW>"
		+ ("<ISINVOICE>Yes</ISINVOICE>" if invoice else "")
		+ f"<NARRATION>{x(narration)}</NARRATION>"
	)
	return head + "".join(entries) + "".join(ledgers) + "</VOUCHER>"


# ---------------------------------------------------------------- purchase invoice / debit note, purchase receipt, credit note


def _purchase_expense_account(row, company: str):
	"""The purchase ledger a line is booked to. A line billed from a receipt can carry the "Stock Received But Not Billed"
	account, which is ERPNext's holding account, not a ledger Tally has, so that is refused rather than sent."""
	account = row.get("expense_account")
	if account and account == frappe.get_cached_value("Company", company, "stock_received_but_not_billed"):
		raise TallyMappingError(_("Row {0} ({1}) is booked to the holding account {2}; set its expense account to the purchase ledger.").format(row.idx, row.item_code, account))
	if not account:  # a receipt line carries none: the item's own default, then its group's, then the company's
		for doctype, parent in (("Item Default", row.item_code), ("Item Group Default", frappe.get_cached_value("Item", row.item_code, "item_group"))):
			account = frappe.db.get_value(doctype, {"parent": parent, "company": company}, "expense_account")
			if account:
				break
		account = account or frappe.get_cached_value("Company", company, "default_expense_account") or frappe.conf.get("dms_erp_tally_purchase_account")
	return account


def build_purchase_invoice_xml(doc) -> str:
	"""A Purchase Invoice as a Tally Purchase voucher; its return as a Debit Note. Lines are stock lines (update_stock
	and a stock item) or ledger lines; a ledger-only purchase (a service bill) has no stock and is booked to its
	expense ledgers."""
	returned = cint(doc.get("is_return"))
	stock_rows = [
		r for r in doc.items
		if (cint(doc.get("update_stock")) or r.get("pr_detail")) and cint(frappe.get_cached_value("Item", r.item_code, "is_stock_item"))
	]
	if stock_rows and len(stock_rows) != len(doc.items):
		raise TallyMappingError(_("This invoice mixes stock and non-stock lines; send it from Tally."))
	against = doc.get("return_against") if returned else None
	bill_ref = bill_name("Purchase Invoice", against) if against else None
	supplier_bill = doc.get("bill_no") or doc.name

	def bill(signed):
		if returned:
			return _bill_xml(bill_ref, "Agst Ref", signed) if bill_ref else ""
		return _bill_xml(supplier_bill, "New Ref", signed)

	vtype = debit_note_voucher_type() if returned else purchase_voucher_type()
	narration = _("ERP Purchase Invoice {0}").format(doc.name) + (f" (supplier invoice {doc.bill_no} dated {doc.bill_date})" if doc.get("bill_no") and not returned else "")
	if stock_rows:
		return _stock_voucher(
			doc, vtype=vtype, inward=not returned, invoice=True, party_type="Supplier", party=doc.supplier, bill=bill,
			account_for_row=lambda r: _purchase_expense_account(r, doc.company), tracking=pr_tracking, narration=narration,
		)
	return _ledger_document(doc, vtype=vtype, inward=not returned, party_type="Supplier", party=doc.supplier, bill=bill, narration=narration)


def _ledger_document(doc, *, vtype, inward, party_type, party, bill, narration):
	"""A purchase with no stock: the expense ledgers, taxes and the party, in an accounting voucher."""
	debit_side = inward  # a purchase debits its expense and tax ledgers; a debit note credits them
	lines, items_total = [], 0.0
	for row in doc.items:
		amount = abs(flt(row.get("base_net_amount"), 2))
		account = row.get("expense_account")
		if not account:
			raise TallyMappingError(_("Row {0} ({1}): no expense ledger to book the line to.").format(row.idx, row.item_code))
		items_total += amount
		lines.append((_ledger(account, doc.company), amount))
	for tax in doc.get("taxes") or []:
		amt = abs(flt(tax.get("base_tax_amount_after_discount_amount"), 2)) * (-1 if tax.get("add_deduct_tax") == "Deduct" else 1)
		if amt:
			lines.append((_ledger(tax.account_head, doc.company), amt))
	total = abs(flt(doc.get("base_rounded_total") or doc.get("base_grand_total"), 2))
	round_off = flt(doc.get("base_rounding_adjustment"), 2)
	if round_off:
		account = frappe.get_cached_value("Company", doc.company, "round_off_account")
		if not account:
			raise TallyMappingError(_("Company {0} has no Round Off account.").format(doc.company))
		lines.append((_ledger(account, doc.company), abs(round_off) * (1 if round_off > 0 else -1)))
	if abs(flt(sum(a for _l, a in lines), 2) - total) >= 0.005:
		raise TallyMappingError(_("Lines + taxes + round off ({0}) don't add up to the document total ({1}).").format(flt(sum(a for _l, a in lines), 2), total))
	body = []
	party_flag, party_amount = ("No", total) if debit_side else ("Yes", -total)
	body.append(
		f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(_party_ledger_name(party_type, party))}</LEDGERNAME><ISDEEMEDPOSITIVE>{party_flag}</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
		f"<AMOUNT>{party_amount:.2f}</AMOUNT>{bill(party_amount)}</ALLLEDGERENTRIES.LIST>"
	)
	for ledger, amt in lines:
		flag = "Yes" if (amt > 0) == debit_side else "No"
		signed = -abs(amt) if flag == "Yes" else abs(amt)
		body.append(f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(ledger)}</LEDGERNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE><AMOUNT>{signed:.2f}</AMOUNT></ALLLEDGERENTRIES.LIST>")
	return _wrap(vtype, "Accounting Voucher View", doc, f"<PARTYLEDGERNAME>{x(_party_ledger_name(party_type, party))}</PARTYLEDGERNAME>" + "".join(body), narration)


def build_purchase_receipt_xml(doc) -> str:
	"""A Purchase Receipt as a Tally Receipt Note: the goods in, not billed. Each batch carries the receipt's name as its
	tracking number so a Purchase voucher raised against it can name it, as Delivery Notes do for sales."""
	return _stock_voucher(
		doc, vtype=receipt_note_voucher_type(), inward=True, invoice=False, party_type="Supplier", party=doc.supplier, bill=None,
		account_for_row=lambda r: _purchase_expense_account(r, doc.company), tracking=doc.name,
		narration=_("ERP Purchase Receipt {0}").format(doc.name),
	)


def build_credit_note_xml(doc) -> str:
	"""A Sales Invoice return as a Tally Credit Note: the stock comes back, the dealer's bill is settled "Agst Ref"."""
	against = doc.get("return_against")
	bill_ref = bill_name("Sales Invoice", against) if against else None

	def bill(signed):
		return _bill_xml(bill_ref, "Agst Ref", signed) if bill_ref else _bill_xml(doc.name, "New Ref", signed)

	return _stock_voucher(
		doc, vtype=credit_note_voucher_type(), inward=True, invoice=True, party_type="Customer", party=doc.customer, bill=bill,
		account_for_row=lambda r: r.get("income_account"), tracking=None, narration=_("ERP Credit Note {0}").format(doc.name),
	)


# ---------------------------------------------------------------- payment entry


def _account_kind(account: str) -> str:
	return frappe.get_cached_value("Account", account, "account_type") or ""


def payment_voucher_type(doc) -> str:
	if doc.payment_type == "Internal Transfer":
		return "Contra"
	cash = _account_kind(doc.paid_to if doc.payment_type == "Receive" else doc.paid_from) == "Cash"
	if doc.payment_type == "Receive":
		return "Cash Receipt" if cash else "Bank Receipt"
	return "Cash Payment" if cash else "Bank Payment"


def build_payment_entry_xml(doc) -> str:
	"""A Payment Entry as a Tally Receipt, Payment or Contra. The party's line carries a bill per invoice paid ("Agst
	Ref"); what is not allocated to an invoice goes on account as an advance (a new bill named after the entry)."""
	if doc.get("deductions") or doc.get("taxes"):
		raise TallyMappingError(_("A payment with deductions or taxes is not sent to Tally yet."))
	if abs(flt(doc.base_paid_amount) - flt(doc.base_received_amount)) > 0.005:
		raise TallyMappingError(_("A payment in two currencies is not sent to Tally yet."))
	amount = abs(flt(doc.base_paid_amount, 2))
	vtype = payment_voucher_type(doc)
	instrument = (doc.get("reference_no") or "").strip()
	ref_date = _date(doc.reference_date) if doc.get("reference_date") else _date(doc.posting_date)
	narration = _("ERP Payment Entry {0}").format(doc.name) + (f" ({doc.remarks})" if doc.get("remarks") else "")

	def bank_allocation(party_name, sign):
		return (
			f"<BANKALLOCATIONS.LIST><DATE>{_date(doc.posting_date)}</DATE><INSTRUMENTDATE>{ref_date}</INSTRUMENTDATE>"
			+ (f"<INSTRUMENTNUMBER>{x(instrument)}</INSTRUMENTNUMBER>" if instrument else "")
			+ f"<TRANSACTIONTYPE>Inter Bank Transfer</TRANSACTIONTYPE><PAYMENTFAVOURING>{x(party_name)}</PAYMENTFAVOURING><AMOUNT>{sign * amount:.2f}</AMOUNT></BANKALLOCATIONS.LIST>"
		)

	if doc.payment_type == "Internal Transfer":
		src, dst = _ledger(doc.paid_from, doc.company), _ledger(doc.paid_to, doc.company)
		body = (
			f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(dst)}</LEDGERNAME><ISDEEMEDPOSITIVE>Yes</ISDEEMEDPOSITIVE><AMOUNT>{-amount:.2f}</AMOUNT></ALLLEDGERENTRIES.LIST>"
			f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(src)}</LEDGERNAME><ISDEEMEDPOSITIVE>No</ISDEEMEDPOSITIVE><AMOUNT>{amount:.2f}</AMOUNT></ALLLEDGERENTRIES.LIST>"
		)
		return _wrap(vtype, "Accounting Voucher View", doc, body, narration)

	if doc.party_type not in ("Customer", "Supplier"):
		raise TallyMappingError(_("A payment to or from a {0} is not sent to Tally yet.").format(doc.party_type or _("blank party")))
	receive = doc.payment_type == "Receive"
	party_name = _party_ledger_name(doc.party_type, doc.party)
	bank = _ledger(doc.paid_to if receive else doc.paid_from, doc.company)
	bank_is_bank = _account_kind(doc.paid_to if receive else doc.paid_from) == "Bank"
	sign = 1 if receive else -1  # the party is the credit on a receipt, the debit on a payment
	bills, allocated = [], 0.0
	for ref in doc.references or []:
		part = abs(flt(ref.allocated_amount, 2))
		if not part:
			continue
		allocated += part
		name = bill_name(ref.reference_doctype, ref.reference_name) if ref.reference_doctype in ("Sales Invoice", "Purchase Invoice") else None
		if name:
			bills.append(_bill_xml(name, "Agst Ref", sign * part))
		else:  # not an invoice Tally has: it is money on account
			bills.append(_bill_xml(doc.name, "New Ref", sign * part))
	loose = flt(amount - allocated, 2)
	if loose > 0.005:
		bills.append(_bill_xml(doc.name, "New Ref", sign * loose))
	party_line = (
		f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(party_name)}</LEDGERNAME><ISDEEMEDPOSITIVE>{'No' if receive else 'Yes'}</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
		f"<AMOUNT>{sign * amount:.2f}</AMOUNT>{''.join(bills)}</ALLLEDGERENTRIES.LIST>"
	)
	bank_line = (
		f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(bank)}</LEDGERNAME><ISDEEMEDPOSITIVE>{'Yes' if receive else 'No'}</ISDEEMEDPOSITIVE><ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
		f"<AMOUNT>{-sign * amount:.2f}</AMOUNT>{bank_allocation(party_name, -sign) if bank_is_bank else ''}</ALLLEDGERENTRIES.LIST>"
	)
	return _wrap(vtype, "Accounting Voucher View", doc, f"<PARTYLEDGERNAME>{x(party_name)}</PARTYLEDGERNAME>" + party_line + bank_line, narration)


# ---------------------------------------------------------------- journal entry


def build_journal_entry_xml(doc) -> str:
	lines = []
	debit = credit = 0.0
	for row in doc.accounts:
		dr, cr = flt(row.debit, 2), flt(row.credit, 2)
		if not (dr or cr):
			continue
		debit, credit = debit + dr, credit + cr
		amount = dr or cr
		flag = "Yes" if dr else "No"
		signed = -amount if dr else amount
		party = ""
		if row.get("party_type") in ("Customer", "Supplier") and row.get("party"):
			bill = None
			if row.get("reference_type") in ("Sales Invoice", "Purchase Invoice") and row.get("reference_name"):
				bill = bill_name(row.reference_type, row.reference_name)
			party = _bill_xml(bill or doc.name, "Agst Ref" if bill else "New Ref", signed)
			ledger = _party_ledger_name(row.party_type, row.party)
			party_flag = "<ISPARTYLEDGER>Yes</ISPARTYLEDGER>"
		else:
			ledger = _ledger(row.account, doc.company)
			party_flag = ""
		lines.append(f"<ALLLEDGERENTRIES.LIST><LEDGERNAME>{x(ledger)}</LEDGERNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE>{party_flag}<AMOUNT>{signed:.2f}</AMOUNT>{party}</ALLLEDGERENTRIES.LIST>")
	if not lines:
		raise TallyMappingError(_("The journal entry has no amounts."))
	if abs(debit - credit) >= 0.005:
		raise TallyMappingError(_("Debits ({0}) and credits ({1}) differ.").format(debit, credit))
	narration = _("ERP Journal Entry {0}").format(doc.name) + (f" ({doc.user_remark})" if doc.get("user_remark") else "")
	return _wrap(journal_voucher_type(), "Accounting Voucher View", doc, "".join(lines), narration)


# ---------------------------------------------------------------- stock entry (transfer)


def build_stock_entry_xml(doc) -> str:
	"""A Stock Entry of purpose Material Transfer as a Tally Stock Journal: what leaves the source godown and what
	arrives in the target, batch by batch. Receipts, issues and manufacturing are not Stock Journals in Tally."""
	if doc.purpose != "Material Transfer":
		raise TallyMappingError(_("Only transfers between godowns are sent to Tally ({0} is not one).").format(doc.purpose))
	outs, ins = [], []
	for row in doc.items:
		item = row.item_code
		stock_uom = row.get("stock_uom") or frappe.get_cached_value("Item", item, "stock_uom")
		qty = abs(flt(row.get("transfer_qty") or row.qty))
		pieces = TS.piece_unit(item, stock_uom)
		src, dst = row.get("s_warehouse") or doc.get("from_warehouse"), row.get("t_warehouse") or doc.get("to_warehouse")
		if not (src and dst):
			raise TallyMappingError(_("Row {0} ({1}) needs a source and a target warehouse.").format(row.idx, item))
		has_batch = cint(frappe.get_cached_value("Item", item, "has_batch_no"))
		allocs = TS._bundle_entries(row.serial_and_batch_bundle, src) if row.get("serial_and_batch_bundle") else ([(src, row.batch_no, qty)] if row.get("batch_no") else [])
		if has_batch and not allocs:
			raise TallyMappingError(_("Row {0} ({1}): no batch found, and Tally needs one.").format(row.idx, item))
		allocs = [(src, b, q) for _w, b, q in allocs] or [(src, None, qty)]
		rate = flt(row.get("basic_rate"))
		for tag, flag, sign, godown in (("INVENTORYENTRIESOUT.LIST", "No", 1, src), ("INVENTORYENTRIESIN.LIST", "Yes", -1, dst)):
			batches = "".join(
				"<BATCHALLOCATIONS.LIST>"
				f"<GODOWNNAME>{x(TS.tally_godown_name(godown))}</GODOWNNAME>"
				+ (f"<BATCHNAME>{x(TS.tally_batch_name(b, item))}</BATCHNAME>" if b else "")
				+ f"<AMOUNT>{sign * flt(rate * q, 2):.2f}</AMOUNT><ACTUALQTY>{x(TS.tally_qty(q, stock_uom, pieces))}</ACTUALQTY><BILLEDQTY>{x(TS.tally_qty(q, stock_uom, pieces))}</BILLEDQTY>"
				"</BATCHALLOCATIONS.LIST>"
				for _w, b, q in allocs
			)
			block = (
				f"<{tag}><STOCKITEMNAME>{x(item)}</STOCKITEMNAME><ISDEEMEDPOSITIVE>{flag}</ISDEEMEDPOSITIVE>"
				f"<RATE>{rate:.4f}/{x(stock_uom)}</RATE><AMOUNT>{sign * flt(rate * qty, 2):.2f}</AMOUNT>"
				f"<ACTUALQTY>{x(TS.tally_qty(qty, stock_uom, pieces))}</ACTUALQTY><BILLEDQTY>{x(TS.tally_qty(qty, stock_uom, pieces))}</BILLEDQTY>{batches}</{tag}>"
			)
			(outs if sign == 1 else ins).append(block)
	return _wrap(stock_journal_voucher_type(), "Physical Stock Voucher View", doc, "".join(outs) + "".join(ins), _("ERP Stock Entry {0}").format(doc.name))


# ---------------------------------------------------------------- queueing

ADAPTERS = {
	# doctype: (settings label, builder, voucher type for the log, why-it-is-skipped function or None)
	"Purchase Receipt": ("Purchase Receipt", build_purchase_receipt_xml, lambda d: receipt_note_voucher_type(), lambda d: _("A returned receipt is not sent to Tally yet.") if cint(d.get("is_return")) else None),
	"Purchase Invoice": ("Purchase Invoice", build_purchase_invoice_xml, lambda d: debit_note_voucher_type() if cint(d.get("is_return")) else purchase_voucher_type(), lambda d: None),
	"Stock Entry": ("Stock Entry", build_stock_entry_xml, lambda d: stock_journal_voucher_type(), lambda d: None if d.purpose == "Material Transfer" else _("Only transfers between godowns are sent to Tally ({0} is not one).").format(d.purpose)),
	"Journal Entry": ("Journal Entry", build_journal_entry_xml, lambda d: journal_voucher_type(), lambda d: None),
	"Payment Entry": ("Payment Entry", build_payment_entry_xml, payment_voucher_type, lambda d: None),
}
ORDER = ("Purchase Receipt", "Purchase Invoice", "Stock Entry", "Journal Entry", "Payment Entry")


def _never_block(fn):
	def run(doc, method=None):
		try:
			fn(doc)
		except Exception:  # noqa: BLE001 -- by design: the sync must never be why a document cannot be submitted
			frappe.log_error(title=f"Tally sync hook failed ({doc.doctype} {doc.name})")

	return run


def _set(doctype, name, **values):
	frappe.db.set_value(doctype, name, values, update_modified=False)


def _state(doc) -> dict:
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	if not before:
		return {f: doc.get(f) for f in SYNC_FIELDS}
	state = {f: before.get(f) for f in SYNC_FIELDS}
	if any(doc.get(f) != state[f] for f in SYNC_FIELDS):
		_set(doc.doctype, doc.name, **state)
		for f, v in state.items():
			doc.set(f, v)
	return state


def _skip(doc, why):
	_set(doc.doctype, doc.name, tally_sync_status=STATUS_SKIPPED, tally_sync_error=why)
	ts.write_log(ts.PUSH, "Skipped", doc.doctype, doc.name, message=why)


def _queue(doc, state):
	label, _builder, _vtype, skip_why = ADAPTERS[doc.doctype]
	if doc.docstatus != 1:
		return
	if not (cint(doc.get("sync_to_tally")) or ts.auto_push_applies(label, doc.posting_date)):
		return
	if state.get("tally_sync_status") in (STATUS_PENDING, STATUS_SYNCED):
		return
	if doc.get("tally_voucher_no") or doc.get("tally_guid"):
		return _skip(doc, _("This {0} came from Tally, so it is not sent back.").format(doc.doctype))
	why = skip_why(doc)
	if why:
		return _skip(doc, why)
	_set(doc.doctype, doc.name, sync_to_tally=1, tally_sync_status=STATUS_PENDING, tally_sync_error=None)


@_never_block
def on_submit(doc):
	if doc.doctype in ADAPTERS and ts.push_enabled(ADAPTERS[doc.doctype][0]):
		_queue(doc, _state(doc))


@_never_block
def on_update_after_submit(doc):
	if doc.doctype not in ADAPTERS:
		return
	state = _state(doc)
	if ts.push_enabled(ADAPTERS[doc.doctype][0]):
		_queue(doc, state)


@_never_block
def on_cancel(doc):
	if doc.doctype not in ADAPTERS:
		return
	state = _state(doc)
	if state.get("tally_sync_status") == STATUS_PENDING:
		_set(doc.doctype, doc.name, tally_sync_status=STATUS_SKIPPED, tally_sync_error=_("Cancelled in the ERP before it reached Tally."))
	elif state.get("tally_sync_status") == STATUS_SYNCED:
		_set(
			doc.doctype, doc.name,
			**{**state, "tally_sync_error": _("Cancelled in the ERP after syncing: cancel Tally voucher {0} in Tally by hand.").format(state.get("tally_synced_voucher_no") or doc.name)},
		)


# ---------------------------------------------------------------- the agent's calls (through tally_push)


def pending_documents(limit: int) -> list[dict]:
	"""Queued documents of the switched-on types, as tally_push.get_pending_documents returns them."""
	out = []
	for doctype in ORDER:
		label, builder, vtype, _skip_why = ADAPTERS[doctype]
		if not ts.push_enabled(label):
			continue
		for name in frappe.get_all(
			doctype, filters={"docstatus": 1, "sync_to_tally": 1, "tally_sync_status": STATUS_PENDING}, pluck="name", order_by="posting_date asc, creation asc", limit=limit
		):
			doc = frappe.get_doc(doctype, name)
			try:
				out.append(
					{
						"doctype": doctype,
						"name": name,
						"voucher_number": name,
						"reference": name,
						"voucher_type": vtype(doc),
						"date": _date(doc.posting_date),
						"voucher_xml": builder(doc),
					}
				)
			except TallyWaiting as e:
				_set(doctype, name, tally_sync_error=str(e))  # stays Pending: what it settles is not in Tally yet
			except TallyMappingError as e:
				_set(doctype, name, tally_sync_status=STATUS_FAILED, tally_sync_error=str(e))
				ts.write_log(ts.PUSH, "Failed", doctype, name, vtype(doc), message=str(e))
	return out


def report(doctype: str, name: str, ok, tally_voucher_no: str | None = None, error: str | None = None):
	if doctype not in ADAPTERS:
		frappe.throw(_("{0} is not sent to Tally.").format(doctype), frappe.ValidationError)
	label = ADAPTERS[doctype][0]
	if not ts.push_enabled(label):
		frappe.throw(_("Sending {0} to Tally is switched off (Tally Sync Settings).").format(label), frappe.ValidationError)
	if frappe.db.get_value(doctype, name, "tally_sync_status") != STATUS_PENDING:
		return {"updated": False}
	vtype = ADAPTERS[doctype][2](frappe.get_doc(doctype, name))
	if cint(ok):
		_set(doctype, name, tally_sync_status=STATUS_SYNCED, tally_sync_error=None, tally_synced_voucher_no=tally_voucher_no or name, tally_synced_on=now_datetime())
		ts.write_log(ts.PUSH, "Success", doctype, name, vtype, tally_voucher_no or name, message="Sent to Tally.")
	else:
		why = (error or _("Tally rejected the voucher."))[:1000]
		_set(doctype, name, tally_sync_status=STATUS_FAILED, tally_sync_error=why)
		ts.write_log(ts.PUSH, "Failed", doctype, name, vtype, message=why)
	return {"updated": True}
