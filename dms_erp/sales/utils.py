"""Shared helpers used across the sales module: the duplicate-inquiry predicate
(create_inquiry's same-moment check and reports.duplicate_inquiry_report's
after-the-fact list agree on what "still open" and "the same dealer+item" mean,
and on the default window, instead of drifting apart as two copies of the same
logic), and GST/tax template application shared by order_api.create_order and
quotation_api.create_quotation.

Tax handling here deliberately does nothing ERPNext doesn't already do:
`apply_tax_template` only points a document at an existing Sales Taxes and
Charges Template and copies its rows across; it never computes a rate itself.
Standard ERPNext math (calculate_taxes_and_totals, run automatically as part
of doc.insert()/doc.save()) does the actual qty*rate*tax_rate work — this app
never re-derives a GST amount by hand. If a site hasn't configured a template,
`taxes_and_charges` stays unset and the document is simply untaxed, same as
any other ERPNext site with no GST setup; nothing here assumes one exists.
"""

import re

from decimal import ROUND_HALF_UP, Decimal

import frappe
from frappe import _
from frappe.utils import add_days, getdate

from dms_erp.sales import freight
from dms_erp.warehouse.utils import default_company

DUPLICATE_INQUIRY_WINDOW_DAYS = 7

# Same "not yet resolved" set duplicate_inquiry_report already used before this
# existed — a Converted/Rejected/Mapped/Closed inquiry is history, not a live
# duplicate risk.
CLOSED_INQUIRY_STATUSES = {"Converted to Order", "Rejected", "Mapped to PO", "Closed"}


def find_open_duplicate_inquiries(
	dealer: str, item: str, window_days: int = DUPLICATE_INQUIRY_WINDOW_DAYS, as_of=None
) -> list[dict]:
	"""BRD C.2.4 — still-open inquiries for the same dealer+item, logged within
	`window_days` before `as_of` (today by default). Newest first. Used by
	create_inquiry (checked against the moment of creation, before the new
	inquiry itself exists to match against) as a same-moment prompt, not a hard
	block — the caller decides whether to warn or let it through.

	12 Nov 2026 rebuild (BRD D.3) -- item/qty moved to the Inquiry Item child
	table, so this joins against it instead of filtering the Inquiry directly;
	`id` in the returned dicts is the parent Inquiry's own name (what a human
	reads as "the inquiry"), not the child row's."""
	as_of = getdate(as_of) if as_of else getdate()
	since = add_days(as_of, -window_days)
	rows = frappe.db.sql(
		"""
		select i.name as id, i.date as date, ii.qty as qty
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where i.dealer = %(dealer)s and ii.item = %(item)s and i.status not in %(closed)s
			and i.date >= %(since)s and i.date <= %(as_of)s
		order by i.date desc, i.creation desc
		""",
		{"dealer": dealer, "item": item, "closed": tuple(CLOSED_INQUIRY_STATUSES), "since": since, "as_of": as_of},
		as_dict=True,
	)
	return rows


RECENT_INQUIRY_WINDOW_HOURS = 24


def recent_inquiry_for(dealer: str, item: str, damaged_stock: bool = False, hours: int = RECENT_INQUIRY_WINDOW_HOURS) -> dict | None:
	"""Client request, 12 Nov 2026 -- a genuine rolling N-hour check, separate from
	find_open_duplicate_inquiries above (that one is BRD C.2.4's own 7-day window,
	compared on calendar date only, not exact time). Used where "within the last
	24 hours" has to mean exactly that -- the WhatsApp item-availability reply, and
	the dealer portal's "Add to enquiry list" check -- not "today or the last 7
	days". Keyed on (dealer, item, damaged_stock) the same way raise_inquiries'
	own same-submission duplicate check is, so a damaged-stock line and a regular
	line for the same item are never treated as the same recent inquiry.

	12 Nov 2026 rebuild (BRD D.3) -- joins the Inquiry Item child table; `name`
	in the result is the parent Inquiry's own name (a child row's own creation
	timestamp matches its parent's -- rows are only ever added at Inquiry
	create time, never appended later -- so filtering on the child row's
	creation is equivalent to the parent's, just lets the query stay joined
	rather than needing two passes). Returns the most recent still-open
	matching row (name, creation, qty), or None."""
	cutoff = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-hours)
	rows = frappe.db.sql(
		"""
		select i.name as name, ii.creation as creation, ii.qty as qty
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where i.dealer = %(dealer)s and ii.item = %(item)s and ii.damaged_stock = %(damaged_stock)s
			and i.status not in %(closed)s and ii.creation >= %(cutoff)s
		order by ii.creation desc
		limit 1
		""",
		{
			"dealer": dealer,
			"item": item,
			"damaged_stock": 1 if damaged_stock else 0,
			"closed": tuple(CLOSED_INQUIRY_STATUSES),
			"cutoff": cutoff,
		},
		as_dict=True,
	)
	return rows[0] if rows else None


def recent_converted_inquiry_for(dealer: str, item: str, hours: int = RECENT_INQUIRY_WINDOW_HOURS) -> dict | None:
	"""Client request, 12 Nov 2026 -- the other half of the 24-hour duplicate rule:
	recent_inquiry_for above answers "did they already ask about this?" (a warning,
	never a block); this answers "did that earlier ask already become a real
	order?" -- the signal sales.duplicate_order.gate_duplicate_order holds a NEW
	order on. Filtered on linked_sales_order being set, not the Inquiry's own
	status string -- set once, at the same moment status moves to "Converted to
	Order" (see Inquiry.linked_sales_order's own field description), so this
	still finds it even if something later changed the status text (unlikely, but
	the field is the authoritative "this really became an order" signal, not the
	label). Returns the most recent such Inquiry (name, linked_sales_order), or
	None -- deliberately not keyed on damaged_stock the way recent_inquiry_for is,
	since a second order for the same item is the risk regardless of which bay
	the first one drew from.

	12 Nov 2026 rebuild (BRD D.3) -- joins the Inquiry Item child table for
	`item`; `linked_sales_order` stays a parent-level field (one combined order
	per Inquiry now, not one per item -- see sales.quotation_api/order_api's
	own rebuild notes), unchanged by the rebuild."""
	cutoff = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-hours)
	rows = frappe.db.sql(
		"""
		select i.name as name, i.linked_sales_order as linked_sales_order, i.creation as creation
		from `tabInquiry Item` ii
		join `tabInquiry` i on i.name = ii.parent
		where i.dealer = %(dealer)s and ii.item = %(item)s and i.linked_sales_order is not null
			and i.creation >= %(cutoff)s
		order by i.creation desc
		limit 1
		""",
		{"dealer": dealer, "item": item, "cutoff": cutoff},
		as_dict=True,
	)
	return rows[0] if rows else None


@frappe.whitelist(methods=["GET"])
def list_tax_templates() -> list[dict]:
	"""Whatever Sales Taxes and Charges Templates the site's own GST/Chart of
	Accounts setup already has configured -- a thin passthrough, not a list this
	app curates. Empty when the site has none configured; that's a valid state,
	not an error, since GST setup is the site admin's responsibility, not this
	app's."""
	rows = frappe.get_all(
		"Sales Taxes and Charges Template",
		filters={"company": default_company(), "disabled": 0},
		fields=["name", "title", "is_default"],
		order_by="is_default desc, title asc",
	)
	# The rows let the builders show the GST while a document is still being typed; the saved
	# document's figures remain ERPNext's own.
	taxes = {}
	for row in frappe.get_all(
		"Sales Taxes and Charges",
		filters={"parenttype": "Sales Taxes and Charges Template", "parent": ["in", [r.name for r in rows]]},
		fields=["parent", "description", "rate", "charge_type", "included_in_print_rate"],
		order_by="idx asc",
		ignore_permissions=True,
	):
		taxes.setdefault(row.parent, []).append(
			{
				"description": row.description,
				"rate": row.rate,
				# Anything but a plain percentage added on top cannot be worked out from a subtotal.
				"simple": row.charge_type == "On Net Total" and not row.included_in_print_rate,
			}
		)
	return [
		{"id": r.name, "label": r.title or r.name, "isDefault": bool(r.is_default), "rows": taxes.get(r.name, [])}
		for r in rows
	]


def apply_tax_template(doc, taxes_and_charges: str | None) -> None:
	"""Points `doc` (an unsaved Sales Order or Quotation) at an existing Sales
	Taxes and Charges Template and copies its rows across. Copies explicitly so
	the tax rows are visible immediately on the object this function returns,
	not only after a fresh reload. Never computes a rate itself -- every number
	is exactly what the site's own template says; calculate_taxes_and_totals
	(run automatically as part of doc.insert()) does the actual qty*rate*tax_rate
	math, same as it would for any Sales Order/Quotation on the site.

	When `taxes_and_charges` is left unset, the caller wants this document
	untaxed -- but some sites have Accounts Settings > "Add taxes from Taxes
	and Charges/Item Tax Template" enabled, which makes ERPNext's own
	validate()-time logic silently apply the company's *default* Sales Taxes
	and Charges Template to any new document whose taxes table is still empty.
	That previously meant every untaxed order/quotation on such a site got
	quietly taxed at whatever rate the site's default template happened to be
	(reported by QA as "hardcoded 18% for all customers" -- it wasn't hardcoded
	here, ERPNext's own default was winning by default). Setting
	dont_auto_add_taxes blocks that; clear_unrequested_default_tax (called
	after insert, still pre-submit -- see finalize_new_order/create_quotation)
	is the belt-and-suspenders check that catches it even if some other
	mechanism adds a default anyway."""
	if not taxes_and_charges:
		doc.flags.dont_auto_add_taxes = True
		return
	doc.taxes_and_charges = taxes_and_charges
	if doc.taxes:
		return
	template = frappe.get_doc("Sales Taxes and Charges Template", taxes_and_charges)
	for row in template.taxes:
		doc.append(
			"taxes",
			{
				"charge_type": row.charge_type,
				"account_head": row.account_head,
				"description": row.description,
				"rate": row.rate,
				"included_in_print_rate": row.included_in_print_rate,
				"cost_center": row.cost_center,
			},
		)


# Anchors ERPNext's own native Sales Order credit-limit message specifically --
# everything from here on is an internal Credit Controller contact list (names
# and email addresses), never meant for a dealer to see. Everything *before*
# this marker ("Credit limit has been crossed for customer X (a/b)") is the
# useful, dealer-safe part and is kept.
_INTERNAL_CONTACT_LIST_MARKER_RE = re.compile(r"please contact any of the following users.*", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_EMAIL_RE = re.compile(r"\S+@\S+\.\S+")


_GENERIC_CONTACT_LINE = "Please contact your Pacific representative."


def dealer_contact_line(dealer: str | None) -> str:
	"""WhatsApp Inquiry gap #5: "when any error is faced while creating quotation or
	orders, the point of contact email and person details should be in list form...
	mostly it will be the sales person assigned to that particular dealer."

	safe_customer_message deliberately strips every name/email out of ERPNext's own
	error text, because that text named *internal* Credit Controller users -- the
	wrong people, leaked by accident. This is the opposite: the dealer's *own*
	assigned salesperson (Customer.custom_salesperson, BRD C.12.3), whose contact
	details the dealer is meant to have. Appended after any stripping, never fed
	through it. Falls back to the generic line when no salesperson is assigned, or
	the linked User has no contact details worth listing."""
	salesperson = frappe.db.get_value("Customer", dealer, "custom_salesperson") if dealer else None
	if not salesperson:
		return _GENERIC_CONTACT_LINE
	user = frappe.db.get_value("User", salesperson, ["full_name", "mobile_no", "phone", "email"], as_dict=True)
	if not user:
		return _GENERIC_CONTACT_LINE
	lines = [f"• Name: {user.full_name or salesperson}"]
	phone = user.mobile_no or user.phone
	if phone:
		lines.append(f"• Phone: {phone}")
	if user.email:
		lines.append(f"• Email: {user.email}")
	return "Please contact your sales representative:\n" + "\n".join(lines)


def safe_customer_message(error: Exception, dealer: str | None = None) -> str:
	"""Some exceptions this app's own code raises when an order can't be placed are
	already plain, dealer-safe text (e.g. "{item} has no approved dealer price
	yet."). ERPNext's own native validation -- most notably its built-in Sales
	Order credit-limit check -- is not: it's an HTML-formatted internal-admin
	message that names the site's Credit Controller users and their email
	addresses, meant for a Desk user to read, never a dealer. A real report:
	a WhatsApp dealer whose order exceeded their credit limit got that exact
	message, HTML tags and all, forwarded verbatim as their order-rejection
	reply -- Flow/dealer-portal call sites that pass raw exception text through
	to a dealer must run it through this first.

	Rather than discard the whole message on sight of a tag, this strips the
	unsafe part and keeps the useful part: the credit-limit message itself
	("Credit limit has been crossed for customer Medha - 1 (37290/1000)") is
	informative and fine for a dealer to read -- it's the internal contact
	list appended after it (names + emails of Credit Controller users) that
	must never reach a dealer. So: cut everything from that contact-list
	marker onward, strip any remaining HTML tags and stray email addresses
	(belt-and-suspenders, in case some other ERPNext message includes emails
	without this exact marker), and collapse whitespace. Only fall back to a
	fully generic message if nothing useful survives that cleanup.

	`dealer`, when given, swaps the closing "contact your Pacific representative"
	for that dealer's own assigned salesperson's details (dealer_contact_line) --
	added *after* the email-stripping above, so it's never itself stripped."""
	text = str(error)
	text = _INTERNAL_CONTACT_LIST_MARKER_RE.sub("", text)
	text = _HTML_TAG_RE.sub(" ", text)
	text = _EMAIL_RE.sub("", text)
	text = re.sub(r"\s+", " ", text).strip().strip(".,:;- ").strip()
	contact = dealer_contact_line(dealer)
	if not text:
		return f"We couldn't place this order right now. {contact}"
	return f"We couldn't place this order: {text}. {contact}"


def dealer_gstin(customer: str | None, document_gstin: str | None = None) -> str | None:
	"""The GSTIN to show for a dealer on a document: the one the document took from the billing Address, else
	the Customer's own. This app keeps the GSTIN typed on the dealer form in `custom_gstin` (free text, see
	dealer_api -- an Address-level GSTIN would run the GST checksum validation the form isn't the place to
	resolve), so an Address with no GSTIN was read as "no GSTIN" and the delivery note and invoice printed
	"—" for a dealer who has one on file."""
	if document_gstin:
		return document_gstin
	if not customer:
		return None
	meta = frappe.get_meta("Customer")
	for field in ("gstin", "custom_gstin"):  # `gstin` only exists where India Compliance adds it
		if meta.has_field(field):
			value = frappe.db.get_value("Customer", customer, field)
			if value:
				return value
	return None


def dealer_place_of_supply(doc) -> str | None:
	"""A document's Place of Supply, or the state of its billing address when the document has none yet
	("29-Karnataka", the way India Compliance writes it). An unsaved preview has no Place of Supply until
	ERPNext sets it on save, so the form showed "—" even though the dealer's address names the state."""
	if doc.get("place_of_supply"):
		return doc.get("place_of_supply")
	address = doc.get("customer_address")
	if not address:
		return None
	state_number, state = frappe.db.get_value("Address", address, ["gst_state_number", "gst_state"]) or (None, None)
	return f"{state_number}-{state}" if state_number and state else None


def clear_unrequested_default_tax(doc) -> None:
	"""Belt-and-suspenders companion to apply_tax_template's dont_auto_add_taxes
	flag. Call after doc.insert() (while still a draft, before submit): if the
	caller explicitly wanted no tax but ERPNext's own validate()-time logic
	applied a default template anyway, strip it and recompute -- this must
	never silently charge a customer GST they weren't quoted. A no-op in the
	expected case (no tax rows appeared, or the caller did want a template)."""
	if not doc.flags.dont_auto_add_taxes:
		return
	# A freight charge is not a tax the caller turned down; saving puts it back if it was cleared with one.
	if not freight.tax_rows(doc) and not doc.get("taxes_and_charges"):
		return
	doc.set("taxes", [])
	doc.taxes_and_charges = None
	doc.save(ignore_permissions=True)


def assert_address_belongs_to(address: str, party_doctype: str, party_name: str) -> None:
	"""BRD C.3.3 -- order_api/quotation_api's mandatory customer_address/
	shipping_address_name must actually belong to the dealer the order is for,
	not just be any Address that happens to exist (a copy-pasted id from a
	different dealer's record would otherwise silently attach the wrong GST
	state to this order)."""
	if not frappe.db.exists(
		"Dynamic Link", {"parent": address, "parenttype": "Address", "link_doctype": party_doctype, "link_name": party_name}
	):
		frappe.throw(_("{0} is not an address on file for {1}.").format(address, party_name), frappe.ValidationError)


def default_billing_shipping_for(customer: str) -> tuple[str | None, str | None]:
	"""BRD C.3.3's mandatory customer_address/shipping_address_name has no
	address-picker UI yet on the self-service channels (dealer portal, WhatsApp)
	-- this resolves a sane default so those flows keep working rather than
	hard-failing the moment every dealer needs a real Address on file. Prefers
	the dealer's own primary Billing/primary Shipping Address; falls back to
	their only Billing/Shipping Address if exactly one exists; (None, None) if
	neither can be resolved -- the caller still gets the same mandatory-field
	throw a staff caller would, this just narrows how often that happens.

	Ship-to falls back to bill-to when no Address is explicitly typed Shipping
	-- the ordinary case (most dealers have a single Address on file, never
	tagged Shipping specifically, and receive goods at the same place they're
	billed). Only BRD C.3.3's drop-ship flow genuinely needs a distinct ship-to,
	and that path carries its own customer_address/shipping_address_name from
	the drop-ship Sales Order, never through this resolver."""

	def _pick(address_type: str, primary_field: str) -> str | None:
		names = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": "Customer", "link_name": customer, "parenttype": "Address"},
			pluck="parent",
		)
		if not names:
			return None
		rows = frappe.get_all(
			"Address", filters={"name": ["in", names], "address_type": address_type}, fields=["name", primary_field]
		)
		if not rows:
			return None
		primary = next((r.name for r in rows if r.get(primary_field)), None)
		if primary:
			return primary
		return rows[0].name if len(rows) == 1 else None

	billing = _pick("Billing", "is_primary_address")
	shipping = _pick("Shipping", "is_shipping_address") or billing
	return billing, shipping


def company_gst_state(company: str | None = None) -> str | None:
	"""Generalizes print_api._company_block's Dynamic-Link-to-Address lookup to
	just the state, for is_interstate_delivery below."""
	company = company or default_company()
	address_name = frappe.db.get_value(
		"Dynamic Link", {"link_doctype": "Company", "link_name": company, "parenttype": "Address"}, "parent"
	)
	return frappe.db.get_value("Address", address_name, "state") if address_name else None


AUTO_TAX = "auto"


def _state_code(state: str | None) -> str | None:
	"""GST state code ("29") for a state name, via india_compliance's own table so this
	app keeps no copy of it. None when india_compliance isn't installed or the name is
	not a state it knows."""
	if not state:
		return None
	try:
		from india_compliance.gst_india.constants import STATE_NUMBERS
	except ImportError:
		return None
	return STATE_NUMBERS.get(state.strip())


def company_gst_identity(company: str | None = None) -> tuple[str | None, str | None]:
	"""(state, GST state code) of the company -- from its Address, since ERPNext keeps
	neither on Company itself. The code prefers that address's own GSTIN (what the
	taxman actually matches on) and otherwise derives it from the state name."""
	company = company or default_company()
	address_name = frappe.db.get_value(
		"Dynamic Link",
		{"link_doctype": "Company", "link_name": company, "parenttype": "Address"},
		"parent",
		order_by="creation asc",
	)
	if not address_name:
		return None, None
	state, gst_state, gstin = frappe.db.get_value("Address", address_name, ["state", "gst_state", "gstin"]) or (None, None, None)
	state = gst_state or state
	return state, (gstin[:2] if gstin and len(gstin) >= 2 else None) or _state_code(state)


def _dealer_address_for_tax(customer: str) -> dict | None:
	"""Which of the dealer's addresses decides the tax -- billing first, shipping only
	when there is no usable billing address (BRD C.3.3 bill-to drives GST).

	`is_primary_address` is the flag ERPNext keeps for a Billing address (there is no
	`is_billing_address` field in Address), `is_shipping_address` its Shipping
	counterpart. Several candidates: the flagged one, else the latest billing / the first
	shipping. Disabled addresses never count."""
	names = frappe.get_all(
		"Dynamic Link", filters={"link_doctype": "Customer", "link_name": customer, "parenttype": "Address"}, pluck="parent"
	)
	if not names:
		return None
	fields = ["name", "address_type", "state", "gst_state", "gstin", "is_primary_address", "is_shipping_address", "creation"]
	for address_type, flag, order in (("Billing", "is_primary_address", "creation desc"), ("Shipping", "is_shipping_address", "creation asc")):
		rows = frappe.get_all(
			"Address", filters={"name": ["in", names], "address_type": address_type, "disabled": 0}, fields=fields, order_by=order
		)
		if rows:
			return next((r for r in rows if r.get(flag)), rows[0])
	return None


def _template_for_scope(scope: str, company: str) -> str | None:
	"""The site's Sales Taxes and Charges Template for "In-State"/"Out-State", found by
	ERPNext's own Tax Category on the template (india_compliance ships them tagged) --
	never by name, which differs per company suffix and per site."""
	rows = frappe.get_all(
		"Sales Taxes and Charges Template",
		filters={"company": company, "disabled": 0, "tax_category": scope},
		fields=["name", "is_default"],
		order_by="is_default desc, name asc",
	)
	return rows[0].name if rows else None


def resolve_tax_for_dealer(customer: str, company: str | None = None) -> dict:
	"""Which GST template a quotation/order for this dealer should carry: the dealer's
	address state against the company's, else the GSTIN state-code prefix, else
	In-State. `basis` says which rule decided, `assumed` is True only for the last-resort
	default (which can under-charge an out-of-state dealer, so callers surface it rather
	than hide it), and `reason` is a sentence a person can check.

	Suggests, never imposes: staff can still pick any template or none. Rates are not
	computed here -- the template's own rows do that (see apply_tax_template)."""
	company = company or default_company()
	co_state, co_code = company_gst_identity(company)
	address = _dealer_address_for_tax(customer)
	state = ((address.get("gst_state") or address.get("state")) if address else None) or None
	gstin = None
	if frappe.get_meta("Customer").has_field("gstin"):
		gstin = frappe.db.get_value("Customer", customer, "gstin")
	gstin = gstin or frappe.db.get_value("Customer", customer, "custom_gstin") or (address.get("gstin") if address else None)
	gstin = gstin.strip().upper() if gstin else None
	where = f"{address.address_type} address {address.name}" if address else "no address on file"

	scope = basis = reason = warning = None
	assumed = False
	if state and co_state:
		same = state.strip().lower() == co_state.strip().lower()
		scope, basis = ("In-State" if same else "Out-State"), "address-state"
		reason = f"{where} is in {state}; company is in {co_state}."
	elif gstin and len(gstin) >= 2 and co_code:
		same = gstin[:2] == co_code
		scope, basis = ("In-State" if same else "Out-State"), "gstin"
		reason = f"No usable state on {where}; GSTIN {gstin} starts with {gstin[:2]}, company's is {co_code}."
	else:
		scope, basis, assumed = "In-State", "default", True
		missing = []
		if not co_state and not co_code:
			missing.append("the company's own address/state is not set up")
		if not state and not (gstin and len(gstin) >= 2):
			missing.append("the dealer has no address state and no GSTIN")
		reason = "Assumed In-State: " + "; ".join(missing or ["state could not be compared"]) + "."
		warning = reason + " Check before quoting an out-of-state dealer."

	template = _template_for_scope(scope, company)
	if not template:
		warning = (warning + " " if warning else "") + f"No active {scope} Sales Taxes and Charges Template exists for {company}."
	return {
		"scope": scope,
		"template": template,
		"basis": basis,
		"assumed": assumed,
		"address": address.name if address else None,
		"addressType": address.address_type if address else None,
		"state": state,
		"companyState": co_state,
		"reason": reason,
		"warning": warning,
	}


@frappe.whitelist(methods=["GET"])
def suggest_tax_for_dealer(dealer: str) -> dict:
	"""For the Quotation/Order builders: pre-selects the template and shows why."""
	return resolve_tax_for_dealer(dealer)


def resolve_tax_template_arg(customer: str, value: str | None) -> str | None:
	"""`taxes_and_charges` callers pass either a template name, nothing (untaxed -- the
	long-standing meaning, kept so existing callers don't suddenly charge GST), or
	"auto" to ask for the rule above."""
	if value == AUTO_TAX:
		return resolve_tax_for_dealer(customer)["template"]
	return value


def is_interstate_delivery(shipping_address_name: str | None, company: str | None = None) -> bool | None:
	"""BRD C.3.3 -- tri-state on purpose: None (unknown -- no Company Address on
	file, or the chosen Address has no state) must never silently collapse to
	False. Purely informational (order_api._serialize's isInterstate/
	ewayBillLikely) -- never gates whether an address is required; that's
	unconditional regardless of interstate-ness."""
	if not shipping_address_name:
		return None
	ship_state = frappe.db.get_value("Address", shipping_address_name, "state")
	co_state = company_gst_state(company)
	if not ship_state or not co_state:
		return None
	return ship_state.strip().lower() != co_state.strip().lower()


def round_half_up(value: float, places: int = 0) -> float:
	"""A price rounded the way a person counts: 442.5 is 443. flt() and Python's round() follow the site's
	rounding setting (ERPNext's default is banker's, half to the even number), which made 442.5 give 442 but
	443.5 give 444, so the same half-rupee went down on one line and up on the next."""
	return float(Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))
