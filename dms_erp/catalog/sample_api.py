"""Sample & Display Management (BRD C.10) — the module withdrawal_api.py's own
docstring already flagged as "still unbuilt" and stood in proxies for.

Lifecycle: Sales/Management raise a Sample Request for a dealer -> Warehouse/
Management approve it -> issue_sample actually moves a sample out (a real Material
Issue Stock Entry, not the bay-to-bay Material Transfer transfer_api.py uses --
deliberately sidesteps that module's known list_stock_lots bug (0-boxes-found on
genuinely stocked bays) by relying on ERPNext's own native stock validation on
submit instead of re-deriving available qty ourselves) and auto-creates a Display
Placement Slip, which starts the monitoring clock.

issue_sample is also the BRD C.1.5 fix: it calls dealer_catalog_api's unguarded
_set_product_visibility directly, so a dealer's catalog now actually follows their
issued-sample list day to day, per BRD C.1.5, rather than only a separate manual
Purchase/Management toggle.

A daily job (send_display_monitoring_reminders) nudges dealers at 3/6/12 months
(BRD C.10.2) via WhatsApp; real interactive buttons need Meta template approval
this build doesn't have yet (comms/utils.py's verify_webhook_secret covers the same
gap), so the reminder spells out the three reply words in plain text and staff (or
whatever WhatsApp flow-engine middleware eventually exists) log the outcome via
record_reconciliation, which maps the dealer's response to a follow-up action
(Keep / Put-up Replacement / Pullback) per BRD Figure 12.

A Material Issue Stock Entry (unlike Material Transfer) affects the books -- it
debits a stock-adjustment/expense account, which ERPNext resolves from the Company
or Item Group defaults rather than anything this module sets explicitly. If that
account isn't configured on a site yet, issue_sample's submit() will surface
ERPNext's own "missing account" error; this is a standard ERPNext setup
prerequisite, the same as any other Material Issue on that site, not something
dms_erp computes or overrides.

Physical pullback (bringing stock physically back into a bay) is deliberately not
auto-generated here as a Stock Entry — it would need the same batch/lot machinery
transfer_api.py's own bug lives in, and inventing a second, parallel path around
that bug is worse than just leaving the physical re-entry to the existing inward/
allocation flow once a warehouse team member actually has the boxes in hand.
pullback_display only records the condition and resell/write-off/clearance
decision (BRD C.10.4); it does not move stock.
"""

from html import escape as _esc

import frappe
from frappe import _
from frappe.utils import add_months, flt, today

from dms_erp.catalog import dealer_codes
from dms_erp.catalog.dealer_catalog_api import _set_product_visibility
from dms_erp.pagination import clamp
from dms_erp.qr_utils import qr_data_uri
from dms_erp.sales.order_channel import (
	default_channel,
	non_retail_dealer_types,
	retail_demand_channels,
)
from dms_erp.warehouse.utils import default_company, get_bay, list_stock_lots

SAMPLE_REQUEST_ROLES = {"DMS Sales", "DMS Management", "System Manager"}
SAMPLE_APPROVE_ROLES = {"DMS Warehouse", "DMS Management", "System Manager"}
SAMPLE_DISPLAY_ROLES = {"DMS Sales", "DMS Warehouse", "DMS Management", "System Manager"}

# The 3/6/12 month cadence is the default only: DMS Catalog Settings > Display reminders holds the
# live list (catalog.display_monitoring.reminder_months).
REMINDER_INTERVALS_MONTHS = (3, 6, 12)

RECONCILIATION_ACTIONS = ("Keep", "Put-up Replacement", "Pullback")
# BRD Figure 12: a dealer's reconciliation reply drives the follow-up action.
# "Still Displayed" alone doesn't distinguish "selling well" from "slow-moving" --
# staff can override `action` explicitly on record_reconciliation when they know
# which one it is; absent that, Still Displayed defaults to the optimistic case.
RESPONSE_DEFAULT_ACTION = {
	"Still Displayed": "Keep",
	"Removed": "Pullback",
	"Loose Not Shown": "Pullback",
}


def _assert_can_request_samples():
	if not set(frappe.get_roles(frappe.session.user)) & SAMPLE_REQUEST_ROLES:
		frappe.throw(_("Only Sales or Management can request samples."), frappe.PermissionError)


def _assert_can_approve_samples():
	if not set(frappe.get_roles(frappe.session.user)) & SAMPLE_APPROVE_ROLES:
		frappe.throw(_("Only Warehouse or Management can approve or issue samples."), frappe.PermissionError)


def _assert_can_manage_display():
	if not set(frappe.get_roles(frappe.session.user)) & SAMPLE_DISPLAY_ROLES:
		frappe.throw(_("Only Sales, Warehouse or Management can manage sample displays."), frappe.PermissionError)


TOP_DEALER_WINDOW_MONTHS = 6


def retail_invoice_filter() -> tuple[list[str], dict]:
	"""What counts as a retail sale, as SQL conditions on `si` (Sales Invoice) joined to `c` (its
	Customer), with their parameters. One definition for the top-dealer ranking (BRD C.10.4) and the
	annual retail sales that product withdrawal reads (BRD C.10.5), so the two cannot disagree."""
	from dms_erp.sales.invoice_api import _has, _type_condition

	conditions = [
		"si.docstatus = 1",
		_type_condition("Sales"),
		# Dealer types pinned to a channel that isn't retail demand (Bulk, Project today) -- read
		# from the Dealer Type / Order Channel masters, not written out here.
		"ifnull(c.custom_dealer_type, '') not in %(non_retail_types)s",
	]
	if _has("custom_order_channel"):
		# A missing channel (Tally-migrated invoices) counts as the default channel, as before.
		conditions.append("ifnull(si.custom_order_channel, %(default_channel)s) in %(retail_channels)s")
	return conditions, {
		"non_retail_types": non_retail_dealer_types(),
		"retail_channels": retail_demand_channels(),
		"default_channel": default_channel(),
	}


@frappe.whitelist(methods=["GET"])
def top_dealers(item: str | None = None, months: int = TOP_DEALER_WINDOW_MONTHS, limit: int = 20) -> list[dict]:
	"""BRD C.10.4 -- "top dealers for sample/display planning are identified from retail
	sales over the last six months, excluding bulk/project sales". Ranked by the invoices
	actually in the system (Pacific, 26 Oct 2026: the migrated Tally invoices), net of tax.
	Those carry no retail/bulk tag, so bulk/project is excluded by dealer type (BRD C.1.4's
	Retail / Bulk / Project / Distributor), plus the invoice's own channel once invoices
	made here carry one. Credit notes, opening entries and proformas don't count. `item`
	narrows it to dealers who bought that item -- who to give its display to."""
	_assert_can_manage_display()

	conditions, params = retail_invoice_filter()
	conditions.append("si.posting_date >= %(since)s")
	params.update({"since": add_months(today(), -int(months)), "limit": int(limit), "item": item})
	if item:
		value_sql, item_join = "sum(sii.net_amount)", "inner join `tabSales Invoice Item` sii on sii.parent = si.name"
		conditions.append("sii.item_code = %(item)s")
	else:
		value_sql, item_join = "sum(si.net_total)", ""
	rows = frappe.db.sql(
		f"""
		select si.customer as dealer, max(si.customer_name) as dealer_name,
			{value_sql} as value, count(distinct si.name) as invoices, max(si.posting_date) as last_invoice
		from `tabSales Invoice` si
		{item_join}
		inner join `tabCustomer` c on c.name = si.customer
		where {" and ".join(conditions)}
		group by si.customer
		order by value desc
		limit %(limit)s
		""",
		params,
		as_dict=True,
	)
	return [
		{
			"dealer": r.dealer,
			"dealerName": r.dealer_name,
			"retailValue": round(float(r.value or 0), 2),
			"invoices": r.invoices,
			"lastInvoice": r.last_invoice,
		}
		for r in rows
	]


def _serialize_request(doc) -> dict:
	return {
		"id": doc.name,
		"item": doc.item,
		"dealer": doc.dealer,
		"qty": doc.qty,
		"requestedBy": doc.requested_by,
		"requestDate": doc.request_date,
		"approvalStatus": doc.approval_status,
		"approver": doc.approver,
		"batch": doc.batch,
		"sampleQrCode": doc.sample_qr_code,
	}


def _serialize_placement(doc) -> dict:
	return {
		"id": doc.name,
		"sampleRequest": doc.sample_request,
		"item": doc.item,
		"dealer": doc.dealer,
		"displayQty": doc.display_qty,
		"placementDate": doc.placement_date,
		"status": doc.status,
		"condition": doc.condition,
		"photo": doc.photo,
		"pullbackDecision": doc.pullback_decision,
		"lastReminderSent": doc.last_reminder_sent,
		"lastReminderIntervalMonths": doc.last_reminder_interval_months,
	}


def _serialize_reconciliation(doc) -> dict:
	return {
		"id": doc.name,
		"placementSlip": doc.placement_slip,
		"dealer": doc.dealer,
		"item": doc.item,
		"reconDate": doc.recon_date,
		"response": doc.response,
		"respondedVia": doc.responded_via,
		"respondedBy": doc.responded_by,
		"action": doc.action,
		"remarks": doc.remarks,
	}


@frappe.whitelist(methods=["POST"])
def create_sample_request(item: str, dealer: str, qty: float = 1):
	_assert_can_request_samples()

	if float(qty) <= 0:
		frappe.throw(_("Enter a quantity greater than zero."), frappe.ValidationError)

	doc = frappe.get_doc(
		{
			"doctype": "Sample Request",
			"item": item,
			"dealer": dealer,
			"qty": qty,
			"requested_by": frappe.session.user,
			"request_date": today(),
			"approval_status": "Pending",
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize_request(doc)


@frappe.whitelist(methods=["GET"])
def list_sample_requests(
	status: str | None = None,
	dealer: str | None = None,
	item: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int = 20,
	offset: int = 0,
):
	"""`from_date`/`to_date` bound the request date, inclusive. They are applied here, not on the page already
	loaded, because the list is paged and a filter over one page would miss requests on the next."""
	limit, offset = clamp(limit, offset)
	filters = {}
	if status:
		filters["approval_status"] = status
	if dealer:
		filters["dealer"] = dealer
	if item:
		filters["item"] = item
	if from_date and to_date:
		filters["request_date"] = ["between", [from_date, to_date]]
	elif from_date:
		filters["request_date"] = [">=", from_date]
	elif to_date:
		filters["request_date"] = ["<=", to_date]

	total = frappe.db.count("Sample Request", filters=filters)
	names = frappe.get_all(
		"Sample Request",
		filters=filters,
		pluck="name",
		# creation breaks the tie within a day, so the items of one visit stay next to each other across pages
		order_by="request_date desc, creation desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return {
		"items": [_serialize_request(frappe.get_doc("Sample Request", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_sample_request(request: str):
	return _serialize_request(frappe.get_doc("Sample Request", request))


@frappe.whitelist(methods=["POST"])
def approve_sample_request(request: str, approve: bool, batch: str | None = None):
	_assert_can_approve_samples()

	doc = frappe.get_doc("Sample Request", request)
	if doc.approval_status != "Pending":
		frappe.throw(_("Only a Pending request can be approved or rejected."), frappe.ValidationError)

	doc.approval_status = "Approved" if approve else "Rejected"
	doc.approver = frappe.session.user
	if batch:
		doc.batch = batch
	doc.flags.dms_action = True
	doc.save(ignore_permissions=True)
	return _serialize_request(doc)


@frappe.whitelist(methods=["POST"])
def cancel_sample_request(request: str):
	"""Withdraws an Approved request that was never issued. Only Approved: a Pending one is Rejected
	instead, and an Issued one has a stock entry, a QR, a placement slip and a catalog entry behind
	it that a status flip would leave dangling, so it goes through pull-back, not here."""
	_assert_can_approve_samples()

	doc = frappe.get_doc("Sample Request", request)
	if doc.approval_status != "Approved":
		frappe.throw(_("Only an Approved request that has not been issued can be cancelled."), frappe.ValidationError)

	doc.approval_status = "Cancelled"
	doc.flags.dms_action = True
	doc.save(ignore_permissions=True)
	return _serialize_request(doc)


@frappe.whitelist(methods=["POST"])
def delete_sample_request(request: str):
	"""Deletes a Cancelled request. Cancel comes first on purpose, so an approved request is never
	removed in one click; the document's own on_trash enforces the same rule for Desk deletes."""
	_assert_can_approve_samples()

	status = frappe.db.get_value("Sample Request", request, "approval_status")
	if status is None:
		frappe.throw(_("No sample request {0}.").format(request), frappe.DoesNotExistError)
	if status != "Cancelled":
		frappe.throw(_("Cancel the request before deleting it."), frappe.ValidationError)

	frappe.delete_doc("Sample Request", request, ignore_permissions=True)
	return {"success": True}


@frappe.whitelist(methods=["GET"])
def list_issue_sources(requests: str | list) -> dict:
	"""What an Issue dialog may offer for these requests: only the bays physically holding every
	item being issued, and, when it is all one item, the batches in each. Listing every bay beside
	a free-text batch let staff submit a pair ERPNext then refused (reported: a batch belonging to
	a different item).

	`enough` marks a bay that covers the whole quantity by itself; a short bay is still returned so
	staff can see the stock is there but needs moving first. Reads the ledger directly, not the
	cached lots, because it precedes a stock write. A batch-tracked item's stock is read per batch;
	any other item has no batch rows in the ledger query, so it comes from Bin."""
	_assert_can_approve_samples()

	names = frappe.parse_json(requests) if isinstance(requests, str) else requests
	if not names:
		frappe.throw(_("Select at least one request."), frappe.ValidationError)

	needed: dict[str, float] = {}
	for name in names:
		row = frappe.db.get_value("Sample Request", name, ["item", "qty"], as_dict=True)
		if not row:
			frappe.throw(_("No sample request {0}.").format(name), frappe.DoesNotExistError)
		needed[row.item] = needed.get(row.item, 0) + flt(row.qty)

	# item -> warehouse -> batch ("" for an item without batches) -> boxes
	stock: dict[str, dict[str, dict[str, float]]] = {}
	for item in needed:
		by_warehouse = stock[item] = {}
		if frappe.get_cached_value("Item", item, "has_batch_no"):
			for lot in list_stock_lots(item=item):
				by_warehouse.setdefault(lot["bayId"], {})[lot["batchNumber"]] = flt(lot["boxes"])
		else:
			for row in frappe.get_all("Bin", filters={"item_code": item, "actual_qty": [">", 0]}, fields=["warehouse", "actual_qty"]):
				by_warehouse[row.warehouse] = {"": flt(row.actual_qty)}

	holding_all = set.intersection(*(set(by_warehouse) for by_warehouse in stock.values()))
	bays = (
		frappe.get_all(
			"Warehouse",
			filters={"name": ["in", list(holding_all)], "custom_bay_code": ["!=", ""]},
			fields=["name", "custom_bay_code", "warehouse_name"],
		)
		if holding_all
		else []
	)

	single_item = next(iter(needed)) if len(needed) == 1 else None
	out = []
	for bay in bays:
		batches = stock[single_item][bay.name] if single_item else {}
		out.append(
			{
				"code": bay.custom_bay_code,
				"name": bay.warehouse_name,
				# Boxes of the item in this bay; None for a mix of items, where one total would mislead.
				"available": sum(batches.values()) if single_item else None,
				"enough": all(sum(stock[item][bay.name].values()) >= qty for item, qty in needed.items()),
				"batches": sorted(
					({"batchNumber": batch, "boxes": boxes} for batch, boxes in batches.items() if batch),
					key=lambda b: (-b["boxes"], b["batchNumber"]),
				),
			}
		)
	out.sort(key=lambda b: (not b["enough"], b["code"]))
	return {"item": single_item, "requiredQty": needed[single_item] if single_item else None, "bays": out}


@frappe.whitelist(methods=["POST"])
def issue_sample(request: str, bay: str, batch_no: str | None = None, photo: str | None = None):
	"""Moves the sample out (BRD C.10.1: "only then moved out, through a proper stock
	movement"), generates its dealer-specific QR, auto-creates the Display Placement
	Slip that starts the monitoring clock, and grants this dealer catalog visibility
	for the item (BRD C.1.5) -- see this module's and dealer_catalog_api's docstrings."""
	_assert_can_approve_samples()

	doc = frappe.get_doc("Sample Request", request)
	if doc.approval_status != "Approved":
		frappe.throw(_("Only an Approved request can be issued."), frappe.ValidationError)

	bay_doc = get_bay(bay)
	entry = frappe.get_doc(
		{
			"doctype": "Stock Entry",
			"purpose": "Material Issue",
			"stock_entry_type": "Material Issue",
			"company": default_company(),
			"custom_remarks": f"Sample issued to {doc.dealer} ({doc.name})",
			"items": [
				{
					"item_code": doc.item,
					"qty": doc.qty,
					"batch_no": batch_no or doc.batch,
					"s_warehouse": bay_doc.name,
					# A sample is a goodwill/marketing cost, not a costed sale -- an item with
					# no resolvable valuation rate (never went through a costed Purchase
					# Receipt) would otherwise hard-block ERPNext's own accounting-entry check
					# on submit. This only tolerates a *missing* rate; it doesn't override a
					# real one FIFO/moving-average can already resolve.
					"allow_zero_valuation_rate": 1,
				}
			],
		}
	)
	entry.insert(ignore_permissions=True)
	entry.submit()

	# BRD C.10.1: "a per-dealer prefix/suffix over the item code". The dealer prefix makes the code
	# readable on its own; the random tail stays because two dealers can share a three-letter prefix.
	qr_code = f"{doc.item}-{dealer_codes.dealer_prefix(doc.dealer)}-{frappe.generate_hash(length=6).upper()}"
	doc.sample_qr_code = qr_code
	doc.approval_status = "Issued"
	doc.flags.dms_action = True
	doc.save(ignore_permissions=True)

	_grant_dealer_item_sample(doc.dealer, doc.item)

	placement = frappe.get_doc(
		{
			"doctype": "Display Placement Slip",
			"sample_request": doc.name,
			"item": doc.item,
			"dealer": doc.dealer,
			"display_qty": doc.qty,
			"placement_date": today(),
			"status": "Active",
			"photo": photo,
		}
	)
	placement.insert(ignore_permissions=True)

	_set_product_visibility(doc.dealer, doc.item, True)

	return {"sampleRequest": _serialize_request(doc), "placement": _serialize_placement(placement)}


@frappe.whitelist(methods=["POST"])
def create_sample_requests_bulk(dealer: str, items: list[dict]):
	"""Client requirement 8.7 -- "sample to be issued for multiple items at the same
	time": lets one dialog raise several items' Sample Requests for the same dealer
	in one call. Each item still becomes its own Sample Request with its own
	approve/issue lifecycle, same as create_sample_request -- this only avoids
	repeating the create step once per item. `items` is `[{"item": ..., "qty": ...}]`.
	Stops at the first failure (e.g. a bad item code) rather than silently skipping it,
	same fail-fast behaviour as any other create endpoint; whatever already inserted
	before the failure stays, same as a partially-failed loop would anywhere else."""
	if not items:
		frappe.throw(_("Add at least one item."), frappe.ValidationError)
	return {"items": [create_sample_request(row["item"], dealer, row.get("qty", 1)) for row in items]}


@frappe.whitelist(methods=["POST"])
def issue_samples_bulk(requests: list[str], bay: str, batch_no: str | None = None):
	"""The issuing half of 8.7 -- several already-Approved Sample Requests issued
	together to the same bay/batch in one action. Each still gets its own Stock
	Entry/QR/Display Placement Slip via issue_sample."""
	if not requests:
		frappe.throw(_("Select at least one request."), frappe.ValidationError)
	return {"items": [issue_sample(name, bay, batch_no) for name in requests]}


# The page is the label and has no margin of its own: a page margin inside a 2x1in page left the 2x1in
# sticker taller than the printable area, so the browser spilled it onto a second sheet (reported).
# A name is clamped to a few lines because tile names run to 80 characters and must not push the label over.
_SAMPLE_STICKER_CSS = """
	@page { size: 2in 1in; margin: 0; }
	* { box-sizing: border-box; }
	html, body { margin: 0; width: 2in; height: 1in; overflow: hidden; font-family: -apple-system, Helvetica, Arial, sans-serif; }
	.sticker { width: 2in; height: 1in; padding: 0.06in; display: flex; gap: 0.06in; align-items: center; break-inside: avoid; page-break-inside: avoid; }
	.sticker .qr { width: 0.8in; height: 0.8in; flex-shrink: 0; image-rendering: pixelated; }
	.sticker .info { min-width: 0; flex: 1; font-size: 6.5pt; line-height: 1.2; overflow: hidden; }
	.sticker .info .code { font-size: 7pt; font-weight: 700; word-break: break-word; }
	.sticker .info .name, .sticker .info .row { overflow: hidden; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; word-break: break-word; }
	.sticker .info .name { font-weight: 600; }
	.sticker .info .row { -webkit-line-clamp: 2; margin-top: 0.03in; }
"""


@frappe.whitelist(methods=["GET"])
def get_sample_sticker_data(request: str) -> dict:
	"""BRD C.10/D.3 dealer sample sticker — dealer-specific QR + product name, no
	batch/bay/PR fields (unlike warehouse.allocation_api's box stickers): a sample
	sticker travels with the dealer, not the warehouse's own inward flow. Built on
	sample_qr_code, the same "each dealer gets a unique QR for the same item"
	identity issue_sample already generates, so the sticker payload is exactly
	what a dealer's own copy uniquely resolves to. Only meaningful once a sample
	has actually been issued (sample_qr_code is empty before that)."""
	doc = frappe.get_doc("Sample Request", request)
	if not doc.sample_qr_code:
		frappe.throw(_("{0} has not been issued yet — no sticker to print.").format(request), frappe.ValidationError)

	item_doc = frappe.get_cached_doc("Item", doc.item)
	dealer_name = frappe.get_cached_value("Customer", doc.dealer, "customer_name") or doc.dealer
	return {
		"itemCode": doc.item,
		"itemName": item_doc.item_name,
		"dealer": doc.dealer,
		"dealerName": dealer_name,
		"qrPayload": doc.sample_qr_code,
		"qrCode": qr_data_uri(doc.sample_qr_code),
	}


@frappe.whitelist(methods=["GET", "POST"])
def render_sample_sticker_html(request: str) -> str:
	"""Renders get_sample_sticker_data as a small printable HTML sheet sized to a
	2x1in label via @page CSS -- same plain-HTML-in-the-ordinary-JSON-envelope
	approach as warehouse.allocation_api.render_box_stickers_html (not a Desk
	Print Format; this API-only app never redirects into /app), opened in a new
	tab and handed to the browser's own Print / Save-as-PDF."""
	data = get_sample_sticker_data(request)
	# Most items are named the same as their code; printing both just doubled the text on a 2in label.
	name = data.get("itemName") or ""
	name_line = f"""<div class="name">{_esc(name)}</div>""" if name and name != data["itemCode"] else ""
	card = f"""<div class="sticker">
	<img class="qr" src="{data['qrCode']}" alt="QR">
	<div class="info">
		<div class="code">{_esc(data['itemCode'])}</div>
		{name_line}
		<div class="row">{_esc(data.get('dealerName') or '')}</div>
	</div>
</div>"""
	return (
		f"<!doctype html><html><head><meta charset='utf-8'><title>Sample Sticker</title>"
		f"<style>{_SAMPLE_STICKER_CSS}</style></head><body>{card}</body></html>"
	)


def _grant_dealer_item_sample(dealer: str, item: str):
	"""Marks the sample issued on this dealer's Customer Items row, creating one if this
	dealer has never had a row for this item. A new row gets a generated dealer code
	(dealer_codes.new_codes); update_product's dealerCodes patch is where the dealer's
	own code replaces it."""
	item_doc = frappe.get_doc("Item", item)
	row = dealer_codes.row_for(item_doc, dealer)
	if row:
		row.custom_sample_issued = 1
		row.custom_sample_issued_date = today()
	else:
		item_doc.append(
			"customer_items",
			{
				"customer_name": dealer,
				"ref_code": dealer_codes.new_codes(dealer, 1)[0],
				"custom_sample_issued": 1,
				"custom_sample_issued_date": today(),
			},
		)
	item_doc.save(ignore_permissions=True)


def _revoke_dealer_item_sample_if_no_active_placement(dealer: str, item: str):
	"""BRD C.1.5's flip side, task 2.3 -- a dealer's catalog is driven by their
	issued-sample list day to day, so pulling the last active Display Placement Slip
	for a dealer+item back out of the field should revoke that visibility the same
	way issuing one grants it. Guarded on "no active placement left" rather than
	unconditional, since a dealer can have more than one Sample Request -> Display
	Placement Slip for the same item over time (a second location, a replacement) --
	pulling back one shouldn't hide the item while another is still genuinely out
	there."""
	still_active = frappe.db.exists(
		"Display Placement Slip", {"dealer": dealer, "item": item, "status": "Active"}
	)
	if still_active:
		return

	item_doc = frappe.get_doc("Item", item)
	row = dealer_codes.row_for(item_doc, dealer)
	if row and row.custom_sample_issued:
		row.custom_sample_issued = 0
		item_doc.save(ignore_permissions=True)

	_set_product_visibility(dealer, item, False)


@frappe.whitelist(methods=["GET"])
def list_display_placements(dealer: str | None = None, item: str | None = None, status: str | None = None, limit: int = 20, offset: int = 0):
	limit, offset = clamp(limit, offset)
	filters = {}
	if dealer:
		filters["dealer"] = dealer
	if item:
		filters["item"] = item
	if status:
		filters["status"] = status

	total = frappe.db.count("Display Placement Slip", filters=filters)
	names = frappe.get_all(
		"Display Placement Slip",
		filters=filters,
		pluck="name",
		order_by="placement_date desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return {
		"items": [_serialize_placement(frappe.get_doc("Display Placement Slip", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_display_placement(slip: str):
	return _serialize_placement(frappe.get_doc("Display Placement Slip", slip))


@frappe.whitelist(methods=["POST"])
def record_reconciliation(
	placement_slip: str,
	response: str,
	responded_via: str = "Staff",
	responded_by: str | None = None,
	action: str | None = None,
	remarks: str | None = None,
):
	_assert_can_manage_display()
	return _record_reconciliation(placement_slip, response, responded_via, responded_by, action, remarks)


@frappe.whitelist(methods=["GET"])
def list_dealer_displays(dealer: str):
	"""Every sample this dealer has on display now, with the latest answer on record for each: what the
	"reconcile this dealer" screen shows, so a visit or a call is one pass over the dealer rather than
	one slip at a time."""
	_assert_can_manage_display()
	slips = frappe.get_all(
		"Display Placement Slip",
		filters={"dealer": dealer, "status": "Active"},
		fields=["name", "item", "display_qty", "placement_date"],
		order_by="placement_date asc, name asc",
	)
	if not slips:
		return []
	names = {r.name: r.item_name for r in frappe.get_all("Item", filters={"name": ["in", [s.item for s in slips]]}, fields=["name", "item_name"])}
	latest: dict[str, dict] = {}
	for row in frappe.get_all(
		"Sample Display Reconciliation",
		filters={"placement_slip": ["in", [s.name for s in slips]]},
		fields=["placement_slip", "response", "recon_date"],
		order_by="recon_date desc, creation desc",
	):
		latest.setdefault(row.placement_slip, row)
	return [
		{
			"placement": s.name,
			"item": s.item,
			"itemName": names.get(s.item) or s.item,
			"displayQty": s.display_qty,
			"placementDate": s.placement_date,
			"lastResponse": latest[s.name].response if s.name in latest else None,
			"lastResponseDate": latest[s.name].recon_date if s.name in latest else None,
		}
		for s in slips
	]


@frappe.whitelist(methods=["POST"])
def record_reconciliations_bulk(dealer: str, entries: list | str):
	"""One dealer's displays answered in a single save. `entries` is `[{placementSlip, response, action?, remarks?}]`.
	Each entry still becomes its own Sample Display Reconciliation, so every sample keeps its own history.

	All entries are checked before any is written, so one mistaken row (a slip of another dealer, one
	already pulled back, a repeated slip) leaves the whole batch unsaved rather than half recorded."""
	_assert_can_manage_display()

	entries = frappe.parse_json(entries) if isinstance(entries, str) else entries
	if not entries:
		frappe.throw(_("Choose at least one display to record."), frappe.ValidationError)

	seen = set()
	for entry in entries:
		slip = entry.get("placementSlip")
		if slip in seen:
			frappe.throw(_("{0} appears twice.").format(slip), frappe.ValidationError)
		seen.add(slip)
		if entry.get("response") not in RESPONSE_DEFAULT_ACTION:
			frappe.throw(_("Invalid response: {0}").format(entry.get("response")), frappe.ValidationError)
		if entry.get("action") and entry["action"] not in RECONCILIATION_ACTIONS:
			frappe.throw(_("Invalid action: {0}").format(entry["action"]), frappe.ValidationError)
		row = frappe.db.get_value("Display Placement Slip", slip, ["dealer", "status"], as_dict=True)
		if not row or row.dealer != dealer:
			frappe.throw(_("{0} is not one of this dealer's displays.").format(slip), frappe.ValidationError)
		if row.status != "Active":
			frappe.throw(_("{0} is no longer on display.").format(slip), frappe.ValidationError)

	return {
		"items": [
			_record_reconciliation(
				entry["placementSlip"], entry["response"], "Staff", None, entry.get("action") or None, entry.get("remarks")
			)
			for entry in entries
		]
	}


def _record_reconciliation(
	placement_slip: str,
	response: str,
	responded_via: str = "Staff",
	responded_by: str | None = None,
	action: str | None = None,
	remarks: str | None = None,
):
	"""Unguarded core: also called with no staff session at all, when a dealer answers by e-mail or WhatsApp
	(catalog.display_monitoring), where the link's signature or the dealer's own number is the authority."""
	if response not in RESPONSE_DEFAULT_ACTION:
		frappe.throw(_("Invalid response: {0}").format(response), frappe.ValidationError)

	placement = frappe.get_doc("Display Placement Slip", placement_slip)
	resolved_action = action or RESPONSE_DEFAULT_ACTION[response]

	recon = frappe.get_doc(
		{
			"doctype": "Sample Display Reconciliation",
			"placement_slip": placement.name,
			"dealer": placement.dealer,
			"item": placement.item,
			"recon_date": today(),
			"response": response,
			"responded_via": responded_via,
			"responded_by": responded_by or (frappe.session.user if responded_via == "Staff" else None),
			"action": resolved_action,
			"remarks": remarks,
		}
	)
	recon.insert(ignore_permissions=True)

	if resolved_action == "Pullback":
		placement.status = "Removed"
	placement.save(ignore_permissions=True)
	_tell_staff_of_answer(placement, response, resolved_action, responded_via)

	return _serialize_reconciliation(recon)


def _tell_staff_of_answer(placement, response: str, action: str, responded_via: str):
	"""A dealer's own answer that means work for staff (anything but "still displayed") reaches them as a notification.
	Staff's own entries are not announced to themselves, and neither are the answers that need nothing done."""
	if responded_via == "Staff" or action == "Keep":
		return
	from dms_erp.catalog.withdrawal_api import NOTIFY_DISPLAY_ROLES, _notify

	dealer = frappe.db.get_value("Customer", placement.dealer, "customer_name") or placement.dealer
	item = frappe.db.get_value("Item", placement.item, "item_name") or placement.item
	_notify(NOTIFY_DISPLAY_ROLES, _("{0} says the {1} display is: {2} ({3}). See Reconciliation.").format(dealer, item, response, action))


MAX_PHOTO_BYTES = 10 * 1024 * 1024


@frappe.whitelist(methods=["POST"])
def attach_placement_photo(slip: str):
	"""Multipart upload (field `file`) of a photo of the display, kept on the slip (BRD C.10.2). A separate call
	from issue_sample, not a parameter of it, because the staff app sends a picture as a file and not as text,
	and because a photo is often taken later, at the dealer's, and is then added here. Replaces any earlier one."""
	_assert_can_manage_display()
	if "file" not in frappe.request.files:
		frappe.throw(_("Choose a photo to upload."), frappe.ValidationError)
	uploaded = frappe.request.files["file"]
	content = uploaded.stream.read()
	if not content or len(content) > MAX_PHOTO_BYTES:
		frappe.throw(_("The picture must be under 10 MB."), frappe.ValidationError)
	# The browser's word for the file type is not evidence; whether it opens as a picture is.
	try:
		from io import BytesIO

		from PIL import Image

		Image.open(BytesIO(content)).verify()
	except Exception:  # noqa: BLE001 -- any file that does not open as a picture
		frappe.throw(_("The file must be a picture."), frappe.ValidationError)

	from frappe.utils.file_manager import save_file

	placement = frappe.get_doc("Display Placement Slip", slip)
	file_doc = save_file(uploaded.filename or f"{placement.name}.jpg", content, "Display Placement Slip", placement.name, is_private=0)
	placement.photo = file_doc.file_url
	placement.flags.dms_action = True
	placement.save(ignore_permissions=True)
	return _serialize_placement(placement)


@frappe.whitelist(methods=["POST"])
def pullback_display(placement_slip: str, condition: str, decision: str):
	"""Records that a display was physically pulled back to the warehouse, its
	condition, and the resell/write-off/clearance decision (BRD C.10.4). Does not
	move stock -- see this module's docstring.

	BRD task 2.3 -- a Pulled Back placement is the definitive "no longer in the
	field" signal, so it's also where catalog visibility (BRD C.1.5) gets revoked,
	mirroring how issue_sample grants it. Guarded on no other active placement for
	this dealer+item -- see _revoke_dealer_item_sample_if_no_active_placement."""
	_assert_can_manage_display()

	placement = frappe.get_doc("Display Placement Slip", placement_slip)
	placement.status = "Pulled Back"
	placement.condition = condition
	placement.pullback_decision = decision
	placement.flags.dms_action = True
	placement.save(ignore_permissions=True)

	_revoke_dealer_item_sample_if_no_active_placement(placement.dealer, placement.item)

	return _serialize_placement(placement)


def send_display_monitoring_reminders() -> int:
	"""Daily scheduled job (BRD C.10.2). The work lives in catalog.display_monitoring (intervals and channels come
	from DMS Catalog Settings); this name stays because the scheduler and its tests call it. Returns the number of
	displays reminded."""
	from dms_erp.catalog.display_monitoring import send_reminders

	return send_reminders()
