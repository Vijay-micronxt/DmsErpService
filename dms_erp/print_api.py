"""Printing for the staff app: every document prints with the Print Format ERP Desk has for its doctype.

The staff app's Print buttons used to open a layout hard-coded in this file, so editing a Print Format in
Desk (Print Format Builder, Customize Form > default print format) changed nothing in the app, and the two
drifted apart. Now each endpoint renders the saved document through Frappe's own print engine, with the
doctype's default Print Format -- whatever Desk says it is, including Frappe's Standard one when none is
set -- so what staff print in the app is what Desk prints, and a change made in Desk shows up on the next
Print click with no deploy. The endpoint names and the plain-HTML-in-the-JSON-envelope shape are unchanged,
so the staff app only opens the returned page in a new window for the browser's own Print / Save as PDF.

Two deliberate details:
  * The staff role check below is the gate; the render itself skips Frappe's per-user print permission.
    The print engine otherwise insists on the calling user's own read/print permission on the document,
    which the DMS staff roles are not all granted on every doctype -- they never used Desk, so nobody set
    that up -- and the old hard-coded renderers read the document without that check too.
  * The dealer price list is not a document (it is a per-dealer view of the catalog), so it has no Desk
    Print Format and is still built here.
"""

import base64
from html import escape

import frappe
from frappe import _
from frappe.utils import flt, formatdate

from dms_erp.warehouse.utils import default_company

PRINT_READ_ROLES = {"DMS Sales", "DMS Purchase", "DMS Warehouse", "DMS Management", "DMS Finance", "System Manager"}

_CSS = """
	* { box-sizing: border-box; }
	body { margin: 0; padding: 28px; font-family: -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; color: #1b2024; font-size: 12px; }
	.head { display: flex; justify-content: space-between; gap: 24px; border-bottom: 2px solid #1b2024; padding-bottom: 12px; }
	.co h1 { font-size: 18px; margin: 0 0 4px; }
	.co p, .doc p { margin: 1px 0; color: #444b50; }
	.doc { text-align: right; }
	.doc h2 { font-size: 16px; margin: 0 0 6px; letter-spacing: .04em; text-transform: uppercase; }
	.parties { display: flex; gap: 24px; margin: 16px 0; }
	.parties div { flex: 1; }
	.label { font-size: 10px; text-transform: uppercase; letter-spacing: .06em; color: #6b7378; margin-bottom: 3px; }
	table { width: 100%; border-collapse: collapse; }
	th, td { border-bottom: 1px solid #dce0df; padding: 6px 8px; text-align: left; vertical-align: top; }
	th { font-size: 10px; text-transform: uppercase; letter-spacing: .05em; color: #545c61; border-bottom: 1px solid #1b2024; }
	td.n, th.n { text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
	.totals { margin-left: auto; width: 320px; margin-top: 12px; }
	.totals td { border: 0; padding: 3px 8px; }
	.totals tr.grand td { border-top: 2px solid #1b2024; font-weight: 700; font-size: 13px; padding-top: 6px; }
	.words { margin-top: 8px; color: #444b50; }
	.notes { margin-top: 16px; color: #444b50; }
	.sign { margin-top: 48px; display: flex; justify-content: space-between; gap: 24px; }
	.sign > div:only-child { margin-left: auto; }
	.sign div { border-top: 1px solid #1b2024; padding-top: 4px; width: 220px; text-align: center; color: #444b50; }
	@media print { body { padding: 0; } }
"""


def _assert_can_print():
	if not set(frappe.get_roles(frappe.session.user)) & PRINT_READ_ROLES:
		frappe.throw(_("Not permitted to print this document."), frappe.PermissionError)


def _e(value) -> str:
	return escape(str(value)) if value not in (None, "") else ""


def _money(value, currency: str = "INR") -> str:
	return frappe.utils.fmt_money(flt(value), currency=currency)


def _company_block() -> tuple[str, str]:
	"""(company name, the HTML lines under it). Address and GSTIN only when set."""
	company = default_company()
	doc = frappe.get_cached_doc("Company", company)
	lines = []
	address_name = frappe.db.get_value(
		"Dynamic Link", {"link_doctype": "Company", "link_name": company, "parenttype": "Address"}, "parent"
	)
	gstin = doc.get("gstin")
	if address_name:
		a = frappe.get_doc("Address", address_name)
		parts = [a.address_line1, a.address_line2, a.city, a.state, a.pincode]
		lines.append(", ".join(p for p in parts if p))
		gstin = gstin or a.get("gstin")
	if gstin:
		lines.append(f"GSTIN: {gstin}")
	if doc.get("phone_no"):
		lines.append(f"Phone: {doc.phone_no}")
	if doc.get("email"):
		lines.append(doc.email)
	return doc.company_name or company, "".join(f"<p>{_e(line)}</p>" for line in lines)


def _page(title: str, doc_label: str, doc_lines: list[tuple[str, str]], party_label: str, party_lines: list[str],
		  table: str, totals: str, notes: str = "", ship_label: str = "", ship_lines: list[str] | None = None,
		  receiver_sign: str = "") -> str:
	"""`ship_*` adds a second party block beside the first (Bill-to / Ship-to, BRD C.3.3);
	`receiver_sign` adds a "received by" line for documents the other side signs on delivery."""
	company_name, company_lines = _company_block()
	meta = "".join(f"<p>{_e(k)}: <b>{_e(v)}</b></p>" for k, v in doc_lines if v)
	party = "".join(f"<p>{_e(line)}</p>" for line in party_lines if line)
	ship = ""
	if ship_lines:
		ship = (
			f"<div><div class='label'>{_e(ship_label)}</div>"
			+ "".join(f"<p>{_e(line)}</p>" for line in ship_lines if line)
			+ "</div>"
		)
	receiver = f"<div>{_e(receiver_sign)}</div>" if receiver_sign else ""
	return (
		f"<!doctype html><html><head><meta charset='utf-8'><title>{_e(title)}</title><style>{_CSS}</style></head><body>"
		f"<div class='head'><div class='co'><h1>{_e(company_name)}</h1>{company_lines}</div>"
		f"<div class='doc'><h2>{_e(doc_label)}</h2>{meta}</div></div>"
		f"<div class='parties'><div><div class='label'>{_e(party_label)}</div>{party}</div>{ship}</div>"
		f"{table}{totals}{notes}"
		f"<div class='sign'>{receiver}<div>For {_e(company_name)}</div></div>"
		"</body></html>"
	)


def _dealer_lines(customer: str) -> list[str]:
	c = frappe.db.get_value("Customer", customer, ["customer_name", "custom_gstin", "custom_address", "custom_phone"], as_dict=True) or {}
	return [
		c.get("customer_name") or customer,
		c.get("custom_address"),
		f"GSTIN: {c['custom_gstin']}" if c.get("custom_gstin") else "",
		f"Phone: {c['custom_phone']}" if c.get("custom_phone") else "",
	]


# Doctypes the staff app prints, keyed by the endpoint's own argument name. A posted-only rule keeps a draft
# from being handed to a dealer as if it were final (kept from the hard-coded renderers).
POSTED_ONLY = {"Delivery Note", "Sales Invoice", "Purchase Receipt", "Purchase Invoice", "Payment Entry"}


def _print_from_desk(doctype: str, name: str, print_format: str | None = None, as_pdf: bool = False):
	"""The document as the doctype's Print Format in Desk lays it out. `print_format` is an optional Desk
	Print Format name; left out, it is the doctype's default one (Frappe's Standard when none is set)."""
	_assert_can_print()
	doc = frappe.get_doc(doctype, name)
	if doctype in POSTED_ONLY and doc.docstatus == 0:
		frappe.throw(_("{0} is a draft, not a posted {1}.").format(name, doctype), frappe.DoesNotExistError)
	# Frappe's own switch for "the caller was already authorised" (it is what its download-and-attach path sets):
	# without it the print engine demands the logged-in user's own read/print permission on the document.
	frappe.flags.ignore_print_permissions = True
	try:
		return frappe.get_print(doctype, name, print_format=print_format, doc=doc, as_pdf=as_pdf)
	finally:
		frappe.flags.ignore_print_permissions = False


PRINTABLE = {
	"Quotation", "Sales Order", "Purchase Order", "Inquiry", "Delivery Note", "Sales Invoice",
	"Purchase Receipt", "Purchase Invoice", "Payment Entry", "Material Request", "Pickup Run", "Route Plan", "Bay Allocation",
	"Sample Request",
}


@frappe.whitelist(methods=["GET"])
def download_pdf(doctype: str, name: str, print_format: str | None = None) -> dict:
	"""The same printout as a PDF. The "Get PDF" link inside Frappe's print page cannot work for the
	staff app: the page is shown in the app's own window, so the link asked the app's server for it
	(404), and Frappe's download endpoint wants a Desk session the app does not have. Returned as
	base64 inside the JSON envelope so the app fetches it with its own token. `doctype` is limited to
	the documents the app prints, because the render below skips Frappe's per-user permission."""
	if doctype not in PRINTABLE:
		frappe.throw(_("{0} cannot be printed from here.").format(doctype), frappe.PermissionError)
	content = _print_from_desk(doctype, name, print_format, as_pdf=True)
	return {"filename": f"{name.replace('/', '-')}.pdf", "content": base64.b64encode(content).decode()}


@frappe.whitelist(methods=["GET"])
def render_quotation_html(quotation: str, print_format: str | None = None) -> str:
	return _print_from_desk("Quotation", quotation, print_format)


@frappe.whitelist(methods=["GET"])
def render_sales_order_html(order: str, print_format: str | None = None) -> str:
	return _print_from_desk("Sales Order", order, print_format)


@frappe.whitelist(methods=["GET"])
def render_purchase_order_html(purchase_order: str, print_format: str | None = None) -> str:
	return _print_from_desk("Purchase Order", purchase_order, print_format)


@frappe.whitelist(methods=["GET"])
def render_inquiry_html(inquiry: str, print_format: str | None = None) -> str:
	return _print_from_desk("Inquiry", inquiry, print_format)


@frappe.whitelist(methods=["GET"])
def render_delivery_note_html(delivery_note: str, print_format: str | None = None) -> str:
	return _print_from_desk("Delivery Note", delivery_note, print_format)


@frappe.whitelist(methods=["GET"])
def render_sales_invoice_html(invoice: str, print_format: str | None = None) -> str:
	return _print_from_desk("Sales Invoice", invoice, print_format)


@frappe.whitelist(methods=["GET"])
def render_purchase_receipt_html(purchase_receipt: str, print_format: str | None = None) -> str:
	return _print_from_desk("Purchase Receipt", purchase_receipt, print_format)


@frappe.whitelist(methods=["GET"])
def render_material_request_html(material_request: str, print_format: str | None = None) -> str:
	return _print_from_desk("Material Request", material_request, print_format)


@frappe.whitelist(methods=["GET"])
def render_purchase_invoice_html(purchase_invoice: str, print_format: str | None = None) -> str:
	return _print_from_desk("Purchase Invoice", purchase_invoice, print_format)


@frappe.whitelist(methods=["GET"])
def render_payment_entry_html(payment_entry: str, print_format: str | None = None) -> str:
	return _print_from_desk("Payment Entry", payment_entry, print_format)


@frappe.whitelist(methods=["GET"])
def render_pickup_run_html(pickup_run: str, print_format: str | None = None) -> str:
	return _print_from_desk("Pickup Run", pickup_run, print_format)


@frappe.whitelist(methods=["GET"])
def render_route_plan_html(route_plan: str, print_format: str | None = None) -> str:
	return _print_from_desk("Route Plan", route_plan, print_format)


# The two layouts the warehouse prints from an allocation. They are Print Formats made in Desk, so the
# label size and wording are the client's to change there; naming them here (rather than relying on the
# doctype default) keeps the slip and the 90x45 sticker from being swapped for one another.
BAY_ALLOCATION_SLIP_FORMAT = "Pacific Bay Allocation Slip"
INWARD_BOX_STICKER_FORMAT = "Pacific - Inward Box Stickers 90x45"


def _render_named_format(doctype: str, name: str, print_format: str) -> str:
	if not frappe.db.exists("Print Format", print_format):
		frappe.throw(
			_('The print format "{0}" does not exist in ERP. Create it in Desk (Print Format) and try again.').format(print_format),
			frappe.DoesNotExistError,
		)
	return _print_from_desk(doctype, name, print_format)


def _render_allocation(allocation: str, print_format: str) -> str:
	return _render_named_format("Bay Allocation", allocation, print_format)


@frappe.whitelist(methods=["GET"])
def render_allocation_slip_html(allocation: str) -> str:
	return _render_allocation(allocation, BAY_ALLOCATION_SLIP_FORMAT)


@frappe.whitelist(methods=["GET"])
def render_allocation_stickers_html(allocation: str) -> str:
	return _render_allocation(allocation, INWARD_BOX_STICKER_FORMAT)


# The dealer sample sticker (BRD C.10/D.3), pasted on the sample tile. Like the two above it is a Desk
# Print Format, so what it shows (dealer, item, batch, QR) is the client's to change there; the app's
# own HTML sticker was dropped so there is one layout, not two that drift apart.
SAMPLE_STICKER_FORMAT = "Pacific - Dealer Sample Sticker 90x45"


@frappe.whitelist(methods=["GET"])
def render_sample_sticker_html(request: str) -> str:
	doc = frappe.get_doc("Sample Request", request)
	if not doc.sample_qr_code:
		frappe.throw(_("{0} has not been issued yet — no sticker to print.").format(request), frappe.ValidationError)
	return _render_named_format("Sample Request", request, SAMPLE_STICKER_FORMAT)


@frappe.whitelist(methods=["GET"])
def render_dealer_price_list_html(dealer: str) -> str:
	"""BRD C.14.2: the dealer's own list -- only the items their catalog shows, at the rate
	pricing.get_price_for_dealer resolves for them (tagged list, else their tier, else the flat
	Dealer list), so one dealer's printout never carries another tier's number. Staff only, for
	the same reason as dealer_catalog_export. An MRP column appears only when at least one listed
	item has an approved MRP, so a dealer is not handed a column of dashes; nothing is guessed."""
	from dms_erp.auth.api import STAFF_ROLES
	from dms_erp.catalog.dealer_catalog_api import catalog_for
	from dms_erp.pricing.api import get_dealer_price, get_price_for_dealer
	from dms_erp.pricing.setup import MRP_PRICE_LIST

	if not set(frappe.get_roles(frappe.session.user)) & set(STAFF_ROLES):
		frappe.throw(_("Only staff can print a dealer's price list."), frappe.PermissionError)
	codes = catalog_for(dealer)
	items = (
		frappe.get_all(
			"Item",
			filters={"name": ["in", codes]},
			fields=["name", "item_name", "custom_size", "custom_finish", "custom_series", "item_group"],
			order_by="item_group asc, item_name asc",
		)
		if codes
		else []
	)
	tagged = frappe.db.get_value("Customer", dealer, "default_price_list")
	tier = tagged or frappe.db.get_value("Customer", dealer, "custom_dealer_classification") or "Standard Dealer"
	mrps = {it.name: get_dealer_price(it.name, MRP_PRICE_LIST) for it in items}
	with_mrp = any(value is not None for value in mrps.values())
	rows = []
	for it in items:
		rate = get_price_for_dealer(it.name, dealer)
		mrp = mrps[it.name]
		mrp_cell = f"<td class='n'>{_money(mrp) if mrp is not None else '—'}</td>" if with_mrp else ""
		rows.append(
			f"<tr><td><b>{_e(it.name)}</b></td><td>{_e(it.item_name)}</td><td>{_e(it.custom_series or '')}</td>"
			f"<td>{_e(it.custom_size or '')} {_e(it.custom_finish or '')}</td>"
			f"<td class='n'>{_money(rate) if rate is not None else '—'}</td>{mrp_cell}</tr>"
		)
	if not rows:
		rows = [f"<tr><td colspan='{6 if with_mrp else 5}'>No items are visible in this dealer's catalog.</td></tr>"]
	mrp_head = "<th class='n'>MRP / box</th>" if with_mrp else ""
	table = (
		"<table><thead><tr><th>Item code</th><th>Name</th><th>Series</th><th>Size / Finish</th>"
		f"<th class='n'>Price / box</th>{mrp_head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
	)
	return _page(
		f"Price List {dealer}",
		"Price List",
		[("Price list", tier), ("Date", formatdate(frappe.utils.nowdate()))],
		"Prepared for",
		_dealer_lines(dealer),
		table,
		"",
		"<p class='notes'>Prices are per box.</p>",
	)
