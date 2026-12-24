"""ISS-2026-00711 -- client's final decision, 5 Nov 2026: an open Sales Order
that isn't dispatched within the reservation window is now auto-cancelled, not
just flagged. This supersedes ISS-2026-00635's original "flag for review, never
auto-cancel" rule outright -- the client explicitly reversed that call, so this
module no longer has a review-only terminal state at all. (BRD C.3.1 itself
never settled this either way: "Stock reservation review/release -- automatic vs
approval-based release" is listed as an open point, not a confirmed rule.)

BRD C.3.1 is the why stock is reserved at all: reserved on confirmation, "but
long-duration commitments are reviewed and can be released so material is not
blocked idle". Releasing now happens automatically once the window runs out,
instead of waiting on a person to act on a flag.

Day counting starts at the Sales Order's transaction_date. The reminder goes out
once the order is `reminder_day` days old; the order is auto-cancelled once it is
older than `max_days`, i.e. the full window has run out. Both numbers are DMS
Sales Settings, not constants -- this app is white-labeled, and the exact window
is Pacific's own call, not a universal one.

"Fulfilled" means the order has left the warehouse: Dispatched or Delivered.
Cancelled orders (including ones this job already auto-cancelled) are closed
too. Anything else (Confirmed, Picking, Ready to Dispatch) is still holding
stock and counts -- and by construction never has a Delivery Note yet (only
_create_delivery_note, on the Dispatched transition, ever creates one), so
there's no fulfillment progress an auto-cancel at this point could clobber.

custom_reservation_reminder_sent_on is written once and never cleared, so an
order is reminded at most once. custom_reservation_flagged_on now records when
the order was auto-cancelled (kept under its original fieldname -- renaming a
live custom field needs a data-migration patch for no behavioural gain; see
sales/setup.py's label for the field's current, accurate meaning). Who hears
about it: the dealer's own salesperson (Customer.custom_salesperson) for the
reminder, since they're the one who can chase it; Management as well for the
auto-cancel notice, since that's a real outcome on the order, not just a nudge.
A dealer with no salesperson falls back to Management for both. Same in-app
Notification Log the other daily jobs here use -- this app has no outbound staff
email/WhatsApp to send through.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, getdate, today

from dms_erp.sales.drop_ship import orders_with_supplier_delivery

DEFAULT_MAX_DAYS = 14
DEFAULT_REMINDER_DAY = 7
DEFAULT_DEALER_HOLD_DAYS = 3
DEFAULT_DEALER_REMINDER_DAYS = 1
AUTO_CANCEL = "Auto-cancel"
FLAG_FOR_REVIEW = "Flag for Review"
CLOSED_STAGES = {"Dispatched", "Delivered", "Cancelled"}
REVIEW_ROLES = ["DMS Management"]


def reservation_days() -> tuple[int, int]:
	max_days = frappe.db.get_single_value("DMS Sales Settings", "reservation_max_days") or DEFAULT_MAX_DAYS
	reminder_day = frappe.db.get_single_value("DMS Sales Settings", "reservation_reminder_day") or DEFAULT_REMINDER_DAY
	# A reminder on or after the deadline would never be seen before the flag.
	if reminder_day >= max_days:
		reminder_day = max_days - 1
	return max_days, reminder_day


def expiry_action() -> str:
	"""What the daily job does once an order runs past the window. A setting because the client has
	gone both ways (ISS-2026-00635 flag only, then ISS-2026-00711 auto-cancel) and this app is
	white-labeled: whichever the business wants today must not need a code change."""
	action = frappe.db.get_single_value("DMS Sales Settings", "reservation_expiry_action")
	return FLAG_FOR_REVIEW if action == FLAG_FOR_REVIEW else AUTO_CANCEL


def reservation_summary(doc, as_of=None) -> dict:
	"""The timeline as the staff app shows it on an order. `state` is one of
	Active / Reminder Sent / Flagged for Review / Closed.

	flaggedOn is when the order ran past the window. Under "Auto-cancel" the order's own
	custom_fulfillment_stage flips to Cancelled in the same job run, so the Closed check
	catches it first; under "Flag for Review" it stays open and reads Flagged for Review
	until someone dispatches or cancels it."""
	as_of = getdate(as_of) if as_of else getdate(today())
	max_days, _reminder_day = reservation_days()
	reserved_until = add_days(getdate(doc.transaction_date), max_days)
	flagged_on = doc.get("custom_reservation_flagged_on")
	reminder_sent_on = doc.get("custom_reservation_reminder_sent_on")
	# An order the supplier delivers entirely holds none of our stock.
	holds_nothing = bool(doc.get("items")) and all(row.delivered_by_supplier for row in doc.items)
	if doc.get("custom_fulfillment_stage") in CLOSED_STAGES or doc.get("docstatus") == 2 or holds_nothing:
		state = "Closed"
	elif flagged_on:
		state = "Flagged for Review"
	elif reminder_sent_on:
		state = "Reminder Sent"
	else:
		state = "Active"
	return {
		"reservedUntil": reserved_until,
		"daysLeft": date_diff(reserved_until, as_of),
		"reminderSentOn": reminder_sent_on,
		"flaggedOn": flagged_on,
		"state": state,
	}


def dealer_hold(doc, as_of=None) -> dict | None:
	"""The hold a DEALER is shown on their order (ISS-2026-00711: "Dealer View: shows a 3-day hold to
	encourage immediate action") -- None when there is nothing to nudge about.

	This is display only, on purpose: stock really stays held for the full Reservation Window and the
	daily job above cancels on that clock. Making the dealer's number the real one would cancel orders
	after 3 days, which the client did not ask for. The shorter number is a setting
	(dealer_hold_days, 0 = show the dealer the real window) because this app is white-labeled and the
	nudge is Pacific's own sales tactic. `reminder` flips on once `dealer_hold_reminder_days` or fewer
	are left, so the portal can raise a banner without any job having to run (a dealer has no
	notification inbox here to push one into).

	Nothing at all for a draft (not confirmed yet), a closed order, or one the supplier delivers
	entirely -- the same "holds no stock" tests reservation_summary uses."""
	summary = reservation_summary(doc, as_of)
	if doc.get("docstatus") != 1 or summary["state"] == "Closed":
		return None
	as_of = getdate(as_of) if as_of else getdate(today())
	max_days, _reminder_day = reservation_days()
	days = frappe.db.get_single_value("DMS Sales Settings", "dealer_hold_days")
	days = DEFAULT_DEALER_HOLD_DAYS if days is None else days
	# Never promise the dealer longer than the stock is really held.
	days = max_days if days <= 0 else min(days, max_days)
	before = frappe.db.get_single_value("DMS Sales Settings", "dealer_hold_reminder_days")
	before = DEFAULT_DEALER_REMINDER_DAYS if before is None else before
	hold_until = add_days(getdate(doc.transaction_date), days)
	days_left = date_diff(hold_until, as_of)
	return {
		"holdUntil": hold_until,
		"daysLeft": days_left,
		"reminder": days_left <= before,
	}


@frappe.whitelist(methods=["GET"])
def get_reservation_banner(order: str) -> dict | None:
	"""What Desk's Sales Order form shows as its banner: the staff timeline (the same numbers the staff
	app shows), or None when the order holds nothing any more. Read-only, and only for a user who may
	read the order."""
	doc = frappe.get_doc("Sales Order", order)
	doc.check_permission("read")
	if doc.docstatus != 1:
		return None
	summary = reservation_summary(doc)
	if summary["state"] == "Closed":
		return None
	max_days, reminder_day = reservation_days()
	return {**summary, "maxDays": max_days, "reminderDay": reminder_day, "expiryAction": expiry_action()}


def _review_users() -> list[str]:
	from dms_erp.purchase.reorder_api import _users_with_any_role

	return _users_with_any_role(REVIEW_ROLES)


def _salesperson(dealer: str) -> str | None:
	user = frappe.db.get_value("Customer", dealer, "custom_salesperson")
	if user and frappe.db.get_value("User", user, "enabled"):
		return user
	return None


def _notify(users, order: str, subject: str) -> int:
	for user in users:
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": "Sales Order",
				"document_name": order,
				"subject": subject,
			}
		).insert(ignore_permissions=True)
	return len(users)


def review_reservations(as_of=None) -> dict:
	"""Daily. Reminds on orders that reached the reminder day, and past the window either
	auto-cancels them (ISS-2026-00711) or flags them for review (ISS-2026-00635), per the
	"Action When the Window Runs Out" setting. An order already past the window on
	its first run (e.g. the day this ships) is cancelled straight away with no
	separate reminder -- a reminder about a deadline that has already passed
	isn't one.

	The `custom_fulfillment_stage not in CLOSED_STAGES` filter already excludes
	anything this job cancelled on an earlier run (Cancelled is a CLOSED_STAGES
	member). The flagged-on date is what stops a flagged order being flagged again."""
	as_of = getdate(as_of) if as_of else getdate(today())
	max_days, reminder_day = reservation_days()
	action = expiry_action()
	reminded, cancelled, flagged, notified = [], [], [], 0
	review_users = None
	# Never auto-cancelled from under a supplier who has been asked to deliver.
	with_supplier = orders_with_supplier_delivery()

	for row in frappe.get_all(
		"Sales Order",
		filters={
			"docstatus": 1,
			"custom_fulfillment_stage": ["not in", list(CLOSED_STAGES)],
		},
		fields=[
			"name",
			"customer",
			"transaction_date",
			"custom_reservation_reminder_sent_on",
			"custom_reservation_flagged_on",
		],
	):
		if row.name in with_supplier:
			continue
		# Flagged once already: under Flag for Review it waits for a person and is not nagged again.
		# If the setting was switched to Auto-cancel since, it falls through and is cancelled now.
		if row.custom_reservation_flagged_on and action == FLAG_FOR_REVIEW:
			continue
		age = date_diff(as_of, row.transaction_date)
		salesperson = _salesperson(row.customer)
		if review_users is None:
			review_users = _review_users()

		if age > max_days and action == FLAG_FOR_REVIEW:
			frappe.db.set_value("Sales Order", row.name, "custom_reservation_flagged_on", as_of, update_modified=False)
			flagged.append(row.name)
			notified += _notify(
				set(review_users) | ({salesperson} if salesperson else set()),
				row.name,
				_("{0} for {1} is past its {2}-day reservation window -- dispatch it or cancel it to release the stock.").format(
					row.name, row.customer, max_days
				),
			)
		elif age > max_days:
			from dms_erp.sales.order_api import _cancel_order_action

			_cancel_order_action(
				row.name,
				note=f"Auto-cancelled -- not dispatched within the {max_days}-day reservation window.",
			)
			frappe.db.set_value("Sales Order", row.name, "custom_reservation_flagged_on", as_of, update_modified=False)
			cancelled.append(row.name)
			recipients = set(review_users) | ({salesperson} if salesperson else set())
			notified += _notify(
				recipients,
				row.name,
				_("{0} for {1} was auto-cancelled -- not dispatched within its {2}-day reservation window.").format(
					row.name, row.customer, max_days
				),
			)
		elif age >= reminder_day and not row.custom_reservation_reminder_sent_on:
			frappe.db.set_value(
				"Sales Order", row.name, "custom_reservation_reminder_sent_on", as_of, update_modified=False
			)
			reminded.append(row.name)
			notified += _notify(
				[salesperson] if salesperson else review_users,
				row.name,
				(
					_("{0} for {1}: will be flagged for review on {2} ({3} day(s) left) if not dispatched.")
					if action == FLAG_FOR_REVIEW
					else _("{0} for {1}: will be auto-cancelled on {2} ({3} day(s) left) if not dispatched.")
				).format(
					row.name,
					row.customer,
					frappe.format(add_days(row.transaction_date, max_days), {"fieldtype": "Date"}),
					max_days - age,
				),
			)

	return {"reminded": reminded, "cancelled": cancelled, "flagged": flagged, "notified": notified}
