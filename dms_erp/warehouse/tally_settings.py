"""Tally Sync Settings: one place where staff decide what moves between Tally and the ERP.

    Tally -> ERP   ON by default.  Makes a draft per voucher and submits it for the types ticked "Submit
                   automatically" (all of them by default); a refused one stays a draft.
    ERP -> Tally   OFF by default. When on, every submitted document of the ticked types goes
                   to Tally automatically, dated within the "send documents dated from / up to" range.

Both directions are carried by the agent on the Tally PC, because the cloud ERP cannot reach
Tally and Tally cannot call out. The agent asks `get_agent_settings` (about once a minute, which
also tells staff it is alive), so what is pulled, when, and what is sent are changed here, not in
a file on that PC. The "Run now" buttons cannot call Tally either: they leave a request the
agent finds on its next check.

Two decisions worth knowing:

- A switch that has never been saved reads as its default (Tally -> ERP on, ERP -> Tally off)
  rather than as "unset = off", so a site that was deployed but never configured behaves as
  documented. An explicit `dms_erp_tally_vouchers_enabled = 0` in site_config.json still forces the
  Tally -> ERP side off: it is the operator's kill switch, above anything staff can tick.
- Everything the ERP does for the sync on an ordinary save (queueing a document, writing a log
  row) is wrapped so that a failure is logged and the save goes on: Tally housekeeping must never
  be the reason an invoice cannot be submitted.
"""


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate, now_datetime, nowdate

SYNC_ROLES = ("System Manager", "Accounts Manager")  # the agent's API user
MANAGE_ROLES = ("System Manager", "DMS Management", "Accounts Manager")  # staff who press the buttons

SETTINGS = "Tally Sync Settings"
# The "Run" choice that means no timetable.
MANUAL = "Only on Run now"
LOG = "Tally Sync Log"
IMPORT = "import"
PUSH = "push"
DIRECTIONS = {IMPORT: "Tally to ERP", PUSH: "ERP to Tally"}

# Tally's own voucher type names, as the agent reads them (it spells one "Credit Note ( Purchase)").
IMPORT_VOUCHER_TYPES = (
	"Delivery Note",
	"Sales",
	"Purchase",
	"Purchase (New)",
	"Purchase Transit",
	"Credit Note",
	"Credit Note ( Purchase)",
	"Debit Note",
	"Debit Note (Sales)",
	"Bank Receipt",
	"Cash Receipt",
	"Bank Payment",
	"Cash Payment",
	"Payment",
	"Contra",
	"Journal",
	"Stock Journal",
	"Proforma Invoice",
	"Purchase Order ( Reorder Form)",
	"Purchase Order (Agst Dealer PO)",
	"Purchase Order (Agst Interstate Dealer PO)",
	"Purchase Order (Agst Intercity Dealer PO)",
)
# Pacific's four kinds of Purchase Order in Tally (the stray space in the first is Tally's own). Not pulled until
# somebody ticks them: they are a catch-up of history, and a PO made in the ERP and typed again in Tally would
# otherwise be made twice.
PURCHASE_ORDER_TYPES = IMPORT_VOUCHER_TYPES[-4:]
# A plain Journal is opt-in too, for a different reason: it is an accountant's adjustment between ledgers (a discount
# knocked off a dealer, a correction, a write-off), and it moves party balances. It was added to a Tally pull that sites
# had already saved, and a type with no saved row reads as ticked, so on-by-default would have pulled and submitted
# hundreds of adjustments the day this was deployed, with nobody having chosen it.
# A Proforma Invoice (an order booked, not yet billed; it becomes a Sales Order) is opt-in like the Purchase Orders, and
# is never submitted unless somebody asks: a submitted Sales Order is live work for picking and dispatch.
OPT_IN_TYPES = ("Journal", "Proforma Invoice") + PURCHASE_ORDER_TYPES
DEFAULT_IMPORT_TYPES = tuple(t for t in IMPORT_VOUCHER_TYPES if t not in OPT_IN_TYPES)

# Every kind of ERP document that could be sent to Tally, and whether the app can send it yet.
# Only a "built" type can be switched on; the rest are listed so staff can see what is planned.
PUSH_REGISTRY = [
	("Sales Invoice", True),
	("Credit Note", True),
	("Delivery Note", True),
	("Payment Entry", True),
	("Purchase Invoice", True),
	("Purchase Receipt", True),
	("Stock Entry", True),
	("Journal Entry", True),
]
# The ERP doctype behind each type, and the field every such document gets to carry its sync state.
PUSH_DOCTYPE = {"Credit Note": "Sales Invoice"}
STATE_FIELD = "tally_sync_status"


def push_doctype(label: str) -> str:
	return PUSH_DOCTYPE.get(label, label)


def state_fields(doctype: str) -> list[dict]:
	"""The five fields a document carries to show where it stands with Tally (the tick, Pending / Synced /
	Failed / Skipped, the Tally voucher number, when, and the message)."""
	from dms_erp.sales.setup import TALLY_SYNC_CUSTOM_FIELDS

	fields = [dict(f) for f in TALLY_SYNC_CUSTOM_FIELDS["Sales Invoice"]]
	if doctype != "Sales Invoice":
		fields[0]["insert_after"] = "posting_date"
		fields[0]["description"] = f"Send this {doctype} to Tally once it is submitted (re-tick after a failure to retry)."
	return fields


def ensure_state_fields(doctype: str):
	"""Create those fields on `doctype` the first time a type is switched on, not on every migrate: a site
	that never switches ERP -> Tally on gets no Tally field on any of its documents."""
	if frappe.get_meta(doctype).has_field(STATE_FIELD):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields({doctype: state_fields(doctype)}, ignore_validate=True)
	frappe.clear_cache(doctype=doctype)


def _built(label: str) -> bool:
	return dict(PUSH_REGISTRY).get(label, False)


# ------------------------------------------------------------------ reading the switches


def _value(field: str, default=None):
	"""A setting straight from the Singles table, or `default` when it has never been saved. (The usual
	single-value readers return 0 for an unsaved checkbox, which cannot tell "off" from "never set".)"""
	try:
		rows = frappe.db.sql("select value from `tabSingles` where doctype = %s and field = %s", (SETTINGS, field))
	except Exception:  # noqa: BLE001 -- before the first migrate there is no such table row to read; use the defaults
		return default
	return rows[0][0] if rows and rows[0][0] not in (None, "") else default


# What the agent writes while staff have the form open (see _set_single). A save made from a form loaded earlier
# carries the old values of these, so the controller puts the current ones back rather than let a save wind the
# heartbeat, the run state and the live log back to what they were when the page was opened.
BOOKKEEPING_FIELDS = tuple(
	["agent_last_seen", "agent_version"]
	+ [f"{d}_{f}" for d in ("import", "push") for f in ("last_run", "last_result", "run_requested_on", "run_state", "progress_done", "progress_total", "run_log")]
)


def _set_single(values, value=None):
	"""Write run bookkeeping (the agent's heartbeat, the live progress, the last result, a Run now request) without
	touching the document's `modified` time. Frappe refuses a save with "Document has been modified after you have
	opened it" when `modified` moved since the form was loaded, and the agent writes here every minute and every
	few seconds during a run, so a person editing these settings was often refused and had to reload and start
	over. Their own saves still bump `modified`, so two people editing at once are still caught."""
	frappe.db.set_single_value(SETTINGS, values, value, update_modified=False)


# The two switches in DMS Sales Settings: the field, its value on a site that never saved it, the direction's own checkbox.
DIRECTION_SWITCHES = {
	IMPORT: ("show_tally_to_erp", 1, "tally_to_erp_enabled"),
	PUSH: ("show_erp_to_tally", 0, "erp_to_tally_enabled"),
}


def direction_shown(direction: str) -> bool:
	"""Does this direction's part of Tally Sync Settings show? Yes when its switch in DMS Sales Settings is on -- and
	also whenever the direction itself is running, so nothing can ever be syncing from a section nobody can see."""
	field, default, enabled = DIRECTION_SWITCHES[direction]
	rows = frappe.db.sql("select value from `tabSingles` where doctype = 'DMS Sales Settings' and field = %s", (field,))
	switched_on = cint(rows[0][0] if rows and rows[0][0] not in (None, "") else default)
	return bool(switched_on) or bool(cint(_value(enabled, default)))


def apply_direction_switches(dms_settings) -> None:
	"""When a switch in DMS Sales Settings is turned off, that sync is turned off with it. Turning Tally -> ERP back on
	restores it (it is on by default); ERP -> Tally stays off until ticked in Tally Sync Settings, because it writes
	into the client's books."""
	before = dms_settings.get_doc_before_save()
	if not before:
		return
	for direction, (field, _default, enabled) in DIRECTION_SWITCHES.items():
		was, now = cint(before.get(field)), cint(dms_settings.get(field))
		if was and not now:
			_set_single({enabled: 0})
		elif now and not was and direction == IMPORT:
			# the same rule as ticking it on the form: start from today unless told otherwise
			_set_single({enabled: 1, "import_from_date": _value("import_from_date") or nowdate()})


def import_enabled() -> bool:
	"""Is Tally -> ERP allowed? The site_config kill switch wins, then the checkbox (default on)."""
	kill = frappe.conf.get("dms_erp_tally_vouchers_enabled")
	if kill is not None and not cint(kill):
		return False
	return bool(cint(_value("tally_to_erp_enabled", 1)))


def push_enabled(label: str | None = None) -> bool:
	"""Is ERP -> Tally on, and (when a type is named) is that type ticked and built?"""
	if not cint(_value("erp_to_tally_enabled", 0)):
		return False
	if label is None:
		return True
	if not _built(label):
		return False
	return bool(frappe.db.exists("Tally Sync Push Type", {"parent": SETTINGS, "parenttype": SETTINGS, "document_type": label, "enabled": 1}))


def push_from_date():
	value = _value("push_from_date")
	return getdate(value) if value else None


def push_to_date():
	value = _value("push_to_date")
	return getdate(value) if value else None


def auto_push_applies(label: str, posting_date=None) -> bool:
	"""Should a document of this type, dated `posting_date`, be queued for Tally by itself? Only when the
	type is ticked and the document is dated inside the range set in the settings: on or after the "from"
	day, so switching this on never sends the history, and, when a "to" day is set, not after it. Either end
	may be left open."""
	if not push_enabled(label):
		return False
	if not posting_date:
		return True
	day = getdate(posting_date)
	start, end = push_from_date(), push_to_date()
	return not ((start and day < start) or (end and day > end))


# The master kinds the pull may create, each behind its own tick (all off until somebody chooses them).
MASTER_SWITCHES = (("accounts", "pull_account_masters"), ("items", "pull_item_masters"), ("customers", "pull_customer_masters"), ("suppliers", "pull_supplier_masters"), ("godowns", "pull_godown_masters"))


def enabled_master_kinds() -> list[str]:
	return [kind for kind, field in MASTER_SWITCHES if cint(_value(field, 0))]


def enabled_import_types() -> list[str]:
	rows = frappe.get_all("Tally Sync Import Type", filters={"parent": SETTINGS, "parenttype": SETTINGS}, fields=["voucher_type", "enabled"], order_by="idx")
	return [r.voucher_type for r in rows if cint(r.enabled)] + _unlisted_types(rows)


def _unlisted_types(rows) -> list[str]:
	"""The on-by-default types with no row in the saved settings: all of them on a site that never saved, and a type
	added since the last save on one that did. The form shows such a type ticked, so it is treated as ticked."""
	listed = {r.voucher_type for r in rows}
	return [t for t in DEFAULT_IMPORT_TYPES if t not in listed]


def auto_submit_types() -> set[str]:
	"""Voucher types whose drafts the import submits itself: on for every type until it is unticked (the client's
	choice, so a pull matches what the migration did). A refused submit (ERPNext applies rules Tally does not --
	negative stock, closed periods) is not lost: that document stays a draft with the reason in the log."""
	try:
		rows = frappe.get_all(
			"Tally Sync Import Type",
			filters={"parent": SETTINGS, "parenttype": SETTINGS},
			fields=["voucher_type", "enabled", "auto_submit"],
		)
	except Exception:  # noqa: BLE001 -- before `bench migrate` adds the column there is nothing to read: leave them as drafts
		return set()
	return {r.voucher_type for r in rows if cint(r.enabled) and cint(r.auto_submit)} | set(_unlisted_types(rows))


def enabled_push_types() -> list[str]:
	if not push_enabled():
		return []
	rows = frappe.get_all("Tally Sync Push Type", filters={"parent": SETTINGS, "parenttype": SETTINGS, "enabled": 1}, pluck="document_type")
	return [t for t in rows if _built(t)]


def _hhmm(value, fallback: str) -> str:
	text = str(value or fallback)
	parts = text.split(":")
	return f"{int(parts[0]):02d}:{int(parts[1]):02d}" if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit() else fallback


def import_schedule() -> dict:
	"""The Tally -> ERP timetable in the form the agent's parse_schedule reads; empty means no timetable, so the agent
	pulls only when "Run now" is pressed.

	That is the default. It used to be daily at 22:00, so a site that had only switched the pull on, to try it, got a
	run that night that nobody asked for (291 drafts on Pacific). A timetable is now something somebody chooses."""
	style = _value("import_schedule_style", MANUAL)
	if style == "Weekly":
		return {"run_weekly": f"{str(_value('import_weekly_day', 'Sunday'))[:3]} {_hhmm(_value('import_daily_time'), '22:00')}"}
	if style == "Every few minutes":
		return {
			"run_every_minutes": str(max(1, cint(_value("import_every_minutes", 30)))),
			"run_between": f"{_hhmm(_value('import_between_from'), '07:00')}-{_hhmm(_value('import_between_to'), '22:00')}",
		}
	if style == "Daily":
		return {"run_daily_at": _hhmm(_value("import_daily_time"), "22:00")}
	return {}


# ------------------------------------------------------------------ the agent's calls


def _days_back() -> int:
	start = _value("import_from_date")
	if start:
		return max(0, (getdate(nowdate()) - getdate(start)).days)
	return max(0, cint(_value("import_from_days_back", 7)))


@frappe.whitelist(methods=["POST"])
def get_agent_settings(agent_version: str | None = None):
	"""What the agent should do now. Also its heartbeat: staff see "Tally last seen" on the settings form."""
	frappe.only_for(SYNC_ROLES)
	_set_single({"agent_last_seen": now_datetime(), "agent_version": (agent_version or "")[:60]})
	return {
		"importEnabled": import_enabled(),
		"import": {
			# The window starts on "from". daysBack is the same start as a number of days, for an agent that only
			# knows that (before the form had a date it was set by hand; that old value is used until a date is saved).
			"daysBack": _days_back(),
			"fromDate": str(_value("import_from_date") or "") or None,
			"toDate": str(_value("import_to_date") or "") or None,
			"types": enabled_import_types(),
			"masters": enabled_master_kinds(),
			"schedule": import_schedule(),
			"runRequestedOn": str(_value("import_run_requested_on") or "") or None,
		},
		"pushEnabled": push_enabled(),
		"pushTypes": enabled_push_types(),
		"pushRunRequestedOn": str(_value("push_run_requested_on") or "") or None,
	}


MAX_LOG_LINES = 200


def _append_log(direction: str, message: str, reset: bool = False):
	"""Add a timestamped line to the live run log (the last MAX_LOG_LINES are kept)."""
	field = f"{direction}_run_log"
	lines = [] if reset else [line for line in str(_value(field, "") or "").split("\n") if line]
	lines.append(f"{now_datetime().strftime('%H:%M:%S')}  {message}")
	_set_single(field, "\n".join(lines[-MAX_LOG_LINES:]))


@frappe.whitelist(methods=["POST"])
def report_progress(direction: str, message: str, done=None, total=None, start=0):
	"""The agent says what it is doing, step by step, while it works: shown live on the settings page. `start`
	begins a fresh run (clears the previous log); `done` / `total` drive the progress bar."""
	frappe.only_for(SYNC_ROLES)
	_check_direction(direction)
	values = {f"{direction}_run_state": "Running"}
	if cint(start):
		values.update({f"{direction}_progress_done": 0, f"{direction}_progress_total": 0})
	if done is not None:
		values[f"{direction}_progress_done"] = cint(done)
	if total is not None:
		values[f"{direction}_progress_total"] = cint(total)
	_set_single(values)
	_append_log(direction, (message or "")[:300], reset=bool(cint(start)))
	return {"ok": True}


@frappe.whitelist()
def get_progress(direction: str):
	"""What the form shows while a run is on: its state (Requested / Running / Finished / empty), the progress
	numbers and the log, oldest first."""
	frappe.only_for(MANAGE_ROLES + ("DMS Finance",))
	_check_direction(direction)
	state = _value(f"{direction}_run_state", "") or ""
	if not state and _value(f"{direction}_run_requested_on"):
		state = "Requested"
	return {
		"state": state,
		"requestedOn": str(_value(f"{direction}_run_requested_on") or "") or None,
		"done": cint(_value(f"{direction}_progress_done", 0)),
		"total": cint(_value(f"{direction}_progress_total", 0)),
		"log": [line for line in str(_value(f"{direction}_run_log", "") or "").split("\n") if line],
		"lastRun": str(_value(f"{direction}_last_run") or "") or None,
		"lastResult": _value(f"{direction}_last_result") or None,
	}


@frappe.whitelist(methods=["POST"])
def report_agent_run(direction: str, summary: str = ""):
	"""The agent finished a run: record when and what, clear a pending "Run now", and close the live log."""
	frappe.only_for(SYNC_ROLES)
	_check_direction(direction)
	_set_single(
		{f"{direction}_last_run": now_datetime(), f"{direction}_last_result": (summary or "")[:500], f"{direction}_run_requested_on": None, f"{direction}_run_state": "Finished"},
	)
	_append_log(direction, f"Finished: {(summary or '')[:300]}")
	return {"ok": True}


# ------------------------------------------------------------------ the form's buttons


@frappe.whitelist(methods=["POST"])
def request_run(direction: str):
	"""The "Run now" button. The ERP cannot call Tally, so this leaves a request for the agent."""
	frappe.only_for(MANAGE_ROLES)
	_check_direction(direction)
	if direction == IMPORT and not import_enabled():
		frappe.throw(_("Tally to ERP is switched off."), frappe.ValidationError)
	if direction == PUSH and not push_enabled():
		frappe.throw(_("ERP to Tally is switched off. Tick it and the documents to send, and save first."), frappe.ValidationError)
	_set_single({f"{direction}_run_requested_on": now_datetime(), f"{direction}_run_state": "Requested", f"{direction}_progress_done": 0, f"{direction}_progress_total": 0})
	_append_log(direction, f"Run requested by {frappe.session.user}; waiting for the agent on the Tally PC to pick it up (within about a minute).", reset=True)
	return {"requestedOn": str(now_datetime())}


@frappe.whitelist()
def push_preview():
	"""What "Sync now" is about to hand the agent: the submitted documents already queued as Pending, by type, with
	the dates they span and the range set in the settings, so the button can ask "send these?" first. Counted
	here, not by the agent: the ERP knows the queue, whereas how many vouchers Tally would give (the other
	direction) is only known once the agent has read Tally."""
	frappe.only_for(MANAGE_ROLES)
	types = []
	for label in enabled_push_types():
		doctype = push_doctype(label)
		filters = {"docstatus": 1, "sync_to_tally": 1, "tally_sync_status": "Pending"}
		if doctype == "Sales Invoice":  # an invoice and its credit note are two types on one doctype
			filters["is_return"] = 1 if label == "Credit Note" else 0
		row = frappe.get_all(doctype, filters=filters, fields=["count(name) as n", "min(posting_date) as first", "max(posting_date) as last"])[0]
		if cint(row.n):
			types.append({"type": label, "count": cint(row.n), "first": str(row["first"]), "last": str(row["last"])})
	return {
		"total": sum(t["count"] for t in types),
		"types": types,
		"fromDate": str(push_from_date() or "") or None,
		"toDate": str(push_to_date() or "") or None,
	}


@frappe.whitelist()
def recent_log(direction: str, limit: int = 15):
	"""The latest log rows for one direction, newest first, for the form's two result sections."""
	frappe.only_for(MANAGE_ROLES + ("DMS Finance",))
	_check_direction(direction)
	return frappe.get_all(
		LOG,
		filters={"direction": DIRECTIONS[direction]},
		fields=["name", "status", "reference_doctype", "reference_name", "tally_voucher_type", "tally_voucher_no", "message", "attempts", "last_tried"],
		order_by="last_tried desc",
		limit=min(cint(limit) or 15, 100),
	)


def _check_direction(direction: str):
	if direction not in DIRECTIONS:
		frappe.throw(_("direction must be 'import' or 'push'."), frappe.ValidationError)


# ------------------------------------------------------------------ the log


def write_log(
	direction: str,
	status: str,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	tally_voucher_type: str | None = None,
	tally_voucher_no: str | None = None,
	tally_guid: str | None = None,
	message: str | None = None,
):
	"""One row per voucher / document, updated in place on every try: a voucher that cannot be placed is tried
	again on every run, and a row per try would bury the log. A later success overwrites the earlier failure.
	Never raises: a log failure is logged and the sync goes on."""
	try:
		label = DIRECTIONS[direction]
		where = {"direction": label}
		if tally_guid:
			where["tally_guid"] = tally_guid
		elif reference_doctype and reference_name:
			where.update({"reference_doctype": reference_doctype, "reference_name": reference_name})
		existing = frappe.db.get_value(LOG, where, ["name", "attempts"], as_dict=True) if len(where) > 1 else None
		values = {
			"status": status,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"tally_voucher_type": tally_voucher_type,
			"tally_voucher_no": tally_voucher_no,
			"tally_guid": tally_guid,
			"message": (message or "")[:1000] or None,
			"last_tried": now_datetime(),
		}
		if existing:
			frappe.db.set_value(LOG, existing.name, {**values, "attempts": cint(existing.attempts) + 1}, update_modified=False)
		else:
			frappe.get_doc({"doctype": LOG, "direction": label, "attempts": 1, **values}).insert(ignore_permissions=True)
	except Exception:  # noqa: BLE001 -- by design, see the docstring
		frappe.log_error(title="Tally Sync Log could not be written")


def write_import_log(created: list[dict], unplaced: list[dict], matched: list[dict] | None = None):
	"""The Tally -> ERP results of one batch: a Success row per draft made, a Not placed row (with the
	reason) per voucher that could not be, a Skipped row per voucher the ERP already had."""
	for m in matched or []:
		write_log(IMPORT, "Skipped", m.get("doctype"), m.get("name"), m.get("type"), m.get("voucher"), m.get("guid"), f"Already in the ERP as {m.get('doctype')} {m.get('name')} ({m.get('why')}); not made again.")
	for c in created:
		if c.get("submitted"):
			message = "Draft made and submitted automatically."
		elif c.get("submitError"):
			message = f"Draft made, but it could not be submitted automatically: {c['submitError']} Check it, then submit."
		else:
			message = "Draft made; check it, then submit."
		write_log(IMPORT, "Success", c.get("doctype"), c.get("name"), c.get("type"), c.get("voucher"), c.get("guid"), message)
	for u in unplaced:
		write_log(IMPORT, "Not placed", None, None, u.get("type"), u.get("voucher"), u.get("guid"), u.get("reason"))


# ------------------------------------------------------------------ the settings document


class TallySyncSettingsController(Document):
	def onload(self):
		self.ensure_rows()
		self._tell_form_what_to_show()

	def on_update(self):
		self._tell_form_what_to_show()  # the form reloads from the save's reply, which does not run onload

	def _tell_form_what_to_show(self):
		self.set_onload("shown", {direction: direction_shown(direction) for direction in DIRECTION_SWITCHES})

	def validate(self):
		before = self.get_doc_before_save()
		if before:
			for field in BOOKKEEPING_FIELDS:
				self.set(field, before.get(field))
		self.ensure_rows()
		for row in self.push_types or []:
			if cint(row.enabled) and not _built(row.document_type):
				frappe.throw(_("{0} cannot be sent to Tally yet: it is not built. Untick it.").format(row.document_type))
		if cint(self.erp_to_tally_enabled):
			if not self.push_from_date:
				# Switching on must never send the history: start from today unless told otherwise.
				self.push_from_date = nowdate()
			if self.push_to_date and getdate(self.push_to_date) < getdate(self.push_from_date):
				frappe.throw(_("\"Send documents dated up to\" cannot be earlier than \"Send documents dated from\"."))
			for row in self.push_types or []:
				if cint(row.enabled):
					ensure_state_fields(push_doctype(row.document_type))
		if self.import_schedule_style == "Every few minutes" and cint(self.import_every_minutes) < 1:
			frappe.throw(_("Every (minutes) must be 1 or more."))
		if cint(self.tally_to_erp_enabled) and not self.import_from_date:
			# Same rule as sending: switching on starts from today, so the history is not pulled by surprise.
			self.import_from_date = nowdate()
		if self.import_from_date and self.import_to_date and getdate(self.import_to_date) < getdate(self.import_from_date):
			frappe.throw(_("\"Read vouchers dated up to\" cannot be earlier than \"Read vouchers dated from\"."))

	def ensure_rows(self):
		"""Every voucher type and every document type is always listed, so a type added later shows up on the form
		of a site that saved it long before."""
		have = {r.voucher_type for r in self.import_types or []}
		for t in IMPORT_VOUCHER_TYPES:
			if t not in have:
				self.append("import_types", {"voucher_type": t, "enabled": 0 if t in OPT_IN_TYPES else 1, "auto_submit": 0 if t == "Proforma Invoice" else 1})
		known = {r.document_type: r for r in self.push_types or []}
		for label, built in PUSH_REGISTRY:
			row = known.get(label) or self.append("push_types", {"document_type": label, "enabled": 0})
			row.availability = "Ready" if built else "Not built yet"
