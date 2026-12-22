"""Reminding a dealer about a sample on display, and taking their answer (BRD C.10.2 / C.10.3).

A Display Placement Slip starts a clock when the sample is issued. At each interval in DMS Catalog Settings
(3, 6 and 12 months until changed) the dealer is asked one question: is it still displayed, removed, or loose /
not shown? The answer becomes a Sample Display Reconciliation, which is what drives the pull-back and put-up work
in sample_api / withdrawal_api.

Three ways to answer, all ending in sample_api._record_reconciliation:

- an e-mail with a link to a page of three buttons. The link opens a page, and the answer is a POST from that page
  rather than the link itself: mail scanners and link previews open every link in a message, and an answer
  recorded by a GET would be recorded by the scanner. The link carries a signature over the slip and the interval,
  so it cannot be guessed or reused for another slip, and it stops working once the next reminder is sent;
- a WhatsApp reply of the words themselves (what the reminder text asks for, and also what a button's title arrives
  as), picked up by comms.api before anything else tries to make sense of the message;
- staff, by hand, in the staff app (as before).

WhatsApp delivery of the reminder itself is not done here: the reminder is written to the WhatsApp Message log as it
always was, and whats91's free-form send only works inside 24 hours of the dealer's own message, so a reminder months
later needs an approved template first.
"""

import hashlib
import hmac
import re
from html import escape

import frappe
from frappe import _
from frappe.utils import add_days, add_months, cint, getdate, now_datetime, today
from frappe.utils.password import get_encryption_key

from dms_erp.catalog.box_qty import qty_text

DEFAULT_REMINDER_MONTHS = (3, 6, 12)
MAX_REMINDER_STEPS = 6
MAX_REMINDER_MONTHS = 60
# How long after a reminder a bare "REMOVED" on WhatsApp still counts as the answer to it.
WHATSAPP_ANSWER_WINDOW_DAYS = 30

RESPONSES = {"still_displayed": "Still Displayed", "removed": "Removed", "loose": "Loose Not Shown"}
RESPONSE_PHRASES = {
	"Still Displayed": {"still displayed", "still on display", "still displaying", "displayed"},
	"Removed": {"removed", "remove", "taken out", "taken down"},
	"Loose Not Shown": {"loose", "loose not shown", "not shown", "loose not displayed"},
}
RESPONSE_WORDS = {"Still Displayed": "still on display", "Removed": "removed", "Loose Not Shown": "loose / not shown"}


def parse_months(text: str | None) -> tuple[int, ...]:
	""""3, 6, 12" -> (3, 6, 12). Raises ValueError with a sentence a person can act on."""
	parts = [p for p in re.split(r"[,\s]+", (text or "").strip()) if p]
	if not parts:
		raise ValueError(_("Enter at least one number of months, for example 3, 6, 12."))
	if len(parts) > MAX_REMINDER_STEPS:
		raise ValueError(_("Use at most {0} reminders.").format(MAX_REMINDER_STEPS))
	try:
		months = [int(p) for p in parts]
	except ValueError:
		raise ValueError(_("Months must be whole numbers separated by commas, for example 3, 6, 12.")) from None
	if any(m < 1 or m > MAX_REMINDER_MONTHS for m in months):
		raise ValueError(_("Each number of months must be between 1 and {0}.").format(MAX_REMINDER_MONTHS))
	if len(set(months)) != len(months):
		raise ValueError(_("A number of months appears twice."))
	return tuple(sorted(months))


def reminder_months() -> tuple[int, ...]:
	"""The saved list, or 3/6/12 when it was never saved or no longer makes sense: a typo in Desk must not stop
	the daily job."""
	try:
		return parse_months(frappe.db.get_single_value("DMS Catalog Settings", "display_reminder_months"))
	except ValueError:
		return DEFAULT_REMINDER_MONTHS


def _switch(field: str) -> bool:
	"""Read from tabSingles itself: get_single_value answers 0 for a box on a form that was never saved, which cannot
	be told from "unticked", and both channels are meant to be on until someone unticks one."""
	rows = frappe.db.sql("select value from tabSingles where doctype = 'DMS Catalog Settings' and field = %s", field)
	return True if not rows or rows[0][0] in (None, "") else bool(cint(rows[0][0]))


def reminder_channels() -> tuple[bool, bool]:
	"""(by_email, by_whatsapp)"""
	return _switch("display_reminder_by_email"), _switch("display_reminder_by_whatsapp")


# --- links ---------------------------------------------------------------------------------------


def _sign(slip: str, interval: int) -> str:
	key = get_encryption_key().encode()
	return hmac.new(key, f"display:{slip}:{interval}".encode(), hashlib.sha256).hexdigest()[:40]


def status_link(slip: str, interval: int) -> str:
	return frappe.utils.get_url(
		f"/api/method/dms_erp.catalog.display_monitoring.display_status_page"
		f"?slip={slip}&interval={interval}&sig={_sign(slip, interval)}"
	)


def _check_link(slip: str, interval: int, sig: str):
	"""The slip, when this link is genuine and still the current one; otherwise a page that says so."""
	if not slip or not sig or not hmac.compare_digest(_sign(slip, cint(interval)), sig):
		frappe.respond_as_web_page(_("Link not valid"), _("This link is not valid."), indicator_color="red", http_status_code=403)
		return None
	doc = frappe.db.get_value(
		"Display Placement Slip",
		slip,
		["name", "item", "dealer", "display_qty", "status", "last_reminder_sent", "last_reminder_interval_months"],
		as_dict=True,
	)
	if not doc:
		frappe.respond_as_web_page(_("Link not valid"), _("This link is not valid."), indicator_color="red", http_status_code=404)
		return None
	if cint(doc.last_reminder_interval_months) != cint(interval):
		frappe.respond_as_web_page(
			_("Link out of date"),
			_("A newer reminder has been sent for this display. Please use the link in that one."),
			indicator_color="orange",
			http_status_code=200,
		)
		return None
	return doc


def _answered(slip: str, since) -> bool:
	if not since:
		return False
	return bool(
		frappe.db.exists("Sample Display Reconciliation", {"placement_slip": slip, "recon_date": [">=", since]})
	)


@frappe.whitelist(allow_guest=True, methods=["GET"])
def display_status_page(slip: str, interval: int, sig: str):
	doc = _check_link(slip, interval, sig)
	if not doc:
		return
	item_name = frappe.db.get_value("Item", doc.item, "item_name") or doc.item
	if doc.status != "Active" or _answered(doc.name, doc.last_reminder_sent):
		frappe.respond_as_web_page(
			_("Thank you"), _("We already have your answer for {0}.").format(escape(item_name)), indicator_color="green",
			http_status_code=200,
		)
		return

	def button(value: str, label: str) -> str:
		return (
			f'<button type="submit" name="response" value="{value}" '
			'style="display:block;width:100%;margin:8px 0;padding:12px;font-size:16px;cursor:pointer">'
			f"{escape(label)}</button>"
		)

	form = (
		'<form method="POST" action="/api/method/dms_erp.catalog.display_monitoring.submit_display_status">'
		f'<input type="hidden" name="slip" value="{escape(doc.name)}">'
		f'<input type="hidden" name="interval" value="{cint(interval)}">'
		f'<input type="hidden" name="sig" value="{escape(sig)}">'
		+ button("still_displayed", _("Still displayed"))
		+ button("removed", _("Removed"))
		+ button("loose", _("Loose / not shown"))
		+ "</form>"
	)
	frappe.respond_as_web_page(
		_("Is {0} still on display?").format(item_name),
		f"<p>{escape(_('Please tell us what happened to the sample we placed with you.'))}</p>{form}",
		indicator_color="blue",
		http_status_code=200,
	)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def submit_display_status(slip: str, interval: int, sig: str, response: str):
	doc = _check_link(slip, interval, sig)
	if not doc:
		return
	answer = RESPONSES.get(response)
	if not answer:
		frappe.respond_as_web_page(_("Link not valid"), _("This answer is not valid."), indicator_color="red", http_status_code=417)
		return
	if doc.status == "Active" and not _answered(doc.name, doc.last_reminder_sent):
		from dms_erp.catalog.sample_api import _record_reconciliation

		_record_reconciliation(doc.name, answer, responded_via="Email")
		frappe.db.commit()
	frappe.respond_as_web_page(_("Thank you"), _("Your answer has been recorded."), indicator_color="green", http_status_code=200)


# --- the daily job ---------------------------------------------------------------------------------


def _due_interval(placement_date, last_interval: int, months: tuple[int, ...]) -> int | None:
	due = None
	for interval in months:
		if getdate(today()) >= getdate(add_months(placement_date, interval)) and interval > (last_interval or 0):
			due = interval
	return due


def _email_body(slip, item_name: str, dealer_name: str, interval: int) -> str:
	link = status_link(slip.name, interval)
	return (
		f"<p>{escape(_('Hello {0},').format(dealer_name))}</p>"
		f"<p>{escape(_('A quick check on the {0} display we placed with you {1} month(s) ago ({2}).').format(item_name, interval, qty_text(slip.item, slip.display_qty)))}</p>"
		f"<p>{escape(_('Is it still on display, was it removed, or is it loose / not shown?'))}</p>"
		f'<p><a href="{escape(link)}" style="display:inline-block;padding:10px 18px;background:#1a56db;color:#fff;'
		f'text-decoration:none;border-radius:4px">{escape(_("Tell us now"))}</a></p>'
		f"<p>{escape(_('Or open this link: {0}').format(link))}</p>"
	)


def send_reminders() -> int:
	"""The daily job. Returns how many displays were reminded, so callers and tests need not re-query."""
	by_email, by_whatsapp = reminder_channels()
	if not (by_email or by_whatsapp):
		return 0
	months = reminder_months()
	sent = 0
	for slip in frappe.get_all(
		"Display Placement Slip",
		filters={"status": "Active"},
		fields=["name", "dealer", "item", "display_qty", "placement_date", "last_reminder_interval_months"],
	):
		interval = _due_interval(slip.placement_date, slip.last_reminder_interval_months, months)
		if interval is None:
			continue
		item_name = frappe.db.get_value("Item", slip.item, "item_name") or slip.item
		dealer_name, address = frappe.db.get_value("Customer", slip.dealer, ["customer_name", "custom_email"]) or (slip.dealer, None)

		# Marked before sending: a failure below must not make the same dealer be asked again tomorrow.
		frappe.db.set_value(
			"Display Placement Slip",
			slip.name,
			{"last_reminder_sent": today(), "last_reminder_interval_months": interval},
		)
		if by_whatsapp:
			frappe.get_doc(
				{
					"doctype": "WhatsApp Message",
					"dealer": slip.dealer,
					"direction": "Outbound",
					"text": (
						f"Quick check on your {item_name} display (placed {interval} month(s) ago) -- "
						"reply STILL DISPLAYED, REMOVED, or LOOSE/NOT SHOWN so we can keep it current."
					),
					"status": "Sent",
					"related_type": "Display Placement Slip",
					"related_reference": slip.name,
					"sent_at": now_datetime(),
				}
			).insert(ignore_permissions=True)
		if by_email and address:
			try:
				frappe.sendmail(
					recipients=[address],
					subject=_("Is your {0} display still in place?").format(item_name),
					message=_email_body(slip, item_name, dealer_name, interval),
					reference_doctype="Display Placement Slip",
					reference_name=slip.name,
				)
			except Exception:  # noqa: BLE001 -- one dealer's bad address must not stop the others' reminders
				frappe.log_error(title=f"Display reminder e-mail failed ({slip.name})")
		sent += 1
	return sent


# --- WhatsApp reply --------------------------------------------------------------------------------


def _answer_from(text: str) -> str | None:
	"""The three words only, and only when that is the whole message: a longer message that happens to contain
	"removed" is a different conversation and must reach the normal handling."""
	said = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", (text or "").lower())).strip()
	for answer, phrases in RESPONSE_PHRASES.items():
		if said in phrases:
			return answer
	return None


def _awaiting_answer(dealer: str) -> list[dict]:
	"""This dealer's displays that were asked about recently and not yet answered, latest reminder first."""
	since = add_days(today(), -WHATSAPP_ANSWER_WINDOW_DAYS)
	slips = frappe.get_all(
		"Display Placement Slip",
		filters={"dealer": dealer, "status": "Active", "last_reminder_sent": [">=", since]},
		fields=["name", "item", "last_reminder_sent"],
		order_by="last_reminder_sent desc, modified desc",
	)
	return [s for s in slips if not _answered(s.name, s.last_reminder_sent)]


def handle_whatsapp_reply(dealer: str, text: str) -> bool:
	"""True when `text` was the dealer's answer to a display reminder, so the caller does not also treat it as
	something else. With several displays waiting, the latest reminder takes the answer and the confirmation
	names the item, so a wrong guess is visible to the dealer at once."""
	answer = _answer_from(text)
	if not answer:
		return False
	waiting = _awaiting_answer(dealer)
	if not waiting:
		return False

	from dms_erp.catalog.sample_api import _record_reconciliation
	from dms_erp.comms.api import _dispatch_auto_reply

	slip = waiting[0]
	_record_reconciliation(slip.name, answer, responded_via="WhatsApp")
	item_name = frappe.db.get_value("Item", slip.item, "item_name") or slip.item
	reply = _("Thank you. We have noted that your {0} display is {1}.").format(item_name, RESPONSE_WORDS[answer])
	if len(waiting) > 1:
		reply += " " + _("You have {0} more display(s) to confirm; please reply again for each.").format(len(waiting) - 1)
	_dispatch_auto_reply(dealer, reply, related_reference=slip.name, related_type="Display Placement Slip")
	return True
