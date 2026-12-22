"""Asking the supplier when a dealer wants something that is out of stock.

An enquiry, never an order: it is a Vendor Enquiry (so the question and the supplier's answer are on
one record) with an email to the item's default supplier. The draft purchase orders of
`reorder_drafts` are separate and unaffected.

- One enquiry per item per 24 hours, however many dealers ask (enforced on Vendor Enquiry itself, so
  one typed by hand counts too).
- With a threshold set in DMS Purchase Settings, a shortage that size or larger is not asked about:
  it is going to be ordered anyway, and the draft purchase order already covers it.
- The email is off until switched on, so nothing reaches a supplier unannounced; the enquiry is
  recorded either way."""

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, format_datetime, now_datetime, today

from dms_erp.catalog.box_qty import qty_text
from dms_erp.catalog.utils import is_reorderable, item_default_supplier
from dms_erp.purchase.reorder_api import MISSED_DEMAND_STATUSES, _grouped_inquiry_qty

REPEAT_AFTER_HOURS = 24


def recent_enquiry(item: str, excluding: str | None = None) -> str | None:
	"""The enquiry already made about this item in the last 24 hours, if any."""
	filters = {"item": item, "creation": [">", add_to_date(now_datetime(), hours=-REPEAT_AFTER_HOURS)]}
	if excluding:
		filters["name"] = ["!=", excluding]
	return frappe.db.get_value("Vendor Enquiry", filters, "name")


def assert_not_repeated(doc):
	found = recent_enquiry(doc.item, excluding=doc.name)
	if found:
		asked = frappe.db.get_value("Vendor Enquiry", found, "creation")
		frappe.throw(
			_("{0} was already asked about on {1} ({2}). Ask again after 24 hours, or record the answer there.").format(
				doc.item, format_datetime(asked), found
			),
			frappe.DuplicateEntryError,
		)


def on_inquiry_update(doc, method=None):
	"""Inquiry `on_update` (so staff app, dealer portal and Desk alike). Only rows that have just
	become out of stock count: saving an old inquiry again must not ask the supplier again. A problem
	here is logged, never raised -- a dealer's inquiry must not fail over our own follow-up."""
	if doc.status != "Open":
		return
	before = doc.get_doc_before_save()
	known = {(row.name, row.item) for row in before.items if row.availability_status in MISSED_DEMAND_STATUSES} if before else set()
	items = {
		row.item
		for row in doc.items
		if row.item and not row.damaged_stock and row.availability_status in MISSED_DEMAND_STATUSES and (row.name, row.item) not in known
	}
	for item in sorted(items):
		try:
			enquire(item)
		except Exception:  # noqa: BLE001 -- see the docstring
			frappe.log_error(title=f"Supplier enquiry failed ({item}, {doc.name})")


def enquire(item: str) -> str | None:
	"""Raises (and, when switched on, emails) an enquiry for everything dealers are waiting for.
	Returns its name, or None when none is called for."""
	status, disabled = frappe.db.get_value("Item", item, ["custom_discontinuation_status", "disabled"])
	if disabled or not is_reorderable(status or "Active") or recent_enquiry(item):
		return None
	qty = flt(_grouped_inquiry_qty(MISSED_DEMAND_STATUSES).get(item))
	if qty <= 0:
		return None
	threshold = flt(frappe.db.get_single_value("DMS Purchase Settings", "supplier_enquiry_threshold_qty"))
	if threshold > 0 and qty >= threshold:
		return None
	supplier = item_default_supplier(item)
	if not supplier:
		return None

	doc = frappe.get_doc(
		{
			"doctype": "Vendor Enquiry",
			"item": item,
			"supplier": supplier,
			"qty_required": qty,
			"asked_on": today(),
			"status": "Open",
			"remarks": _("Raised automatically: out of stock and wanted by dealers."),
		}
	)
	doc.insert(ignore_permissions=True)
	if frappe.db.get_single_value("DMS Purchase Settings", "send_supplier_enquiry_email"):
		_email(doc)
	return doc.name


def _email(doc):
	"""Queued, not sent inside the dealer's request. The dealer is never named to the supplier."""
	# The staff app's "Email" is custom_email. ERPNext's email_id is filled only from a primary Contact,
	# which the staff app never manages, so it is the fallback (live report, 21 Dec 2026: no mail went).
	own, contact = frappe.db.get_value("Supplier", doc.supplier, ["custom_email", "email_id"]) or (None, None)
	address = (own or "").strip() or contact
	if not address:
		return
	item_name = frappe.db.get_value("Item", doc.item, "item_name") or doc.item
	company = frappe.defaults.get_global_default("company") or ""
	frappe.sendmail(
		recipients=[address],
		subject=_("Availability enquiry {0}: {1}").format(doc.name, item_name),
		message=_(
			"<p>Please let us know the availability of this item:</p><p><b>{0}</b><br>Quantity: {1}</p>"
			"<p>Is it ready stock, and if not, by when can it be ready?</p><p>Reference: {2}<br>{3}</p>"
		).format(frappe.utils.escape_html(item_name), qty_text(doc.item, doc.qty_required), doc.name, frappe.utils.escape_html(company)),
		reference_doctype="Vendor Enquiry",
		reference_name=doc.name,
	)
	doc.db_set("emailed_on", now_datetime())
