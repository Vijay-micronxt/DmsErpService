from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, nowdate

from dms_erp.sales import tally_sync as T
from dms_erp.warehouse import tally_settings as S


def _reset():
	"""A site where the settings were never saved."""
	frappe.db.delete("Singles", {"doctype": S.SETTINGS})
	frappe.db.delete("Tally Sync Push Type", {"parent": S.SETTINGS})
	frappe.db.delete("Tally Sync Import Type", {"parent": S.SETTINGS})
	frappe.db.delete("Tally Sync Log")
	frappe.clear_cache()


def _save(**values):
	doc = frappe.get_doc(S.SETTINGS)
	doc.update(values)
	doc.save(ignore_permissions=True)
	return doc


def _tick(doc, label, on=True):
	for row in doc.push_types:
		if row.document_type == label:
			row.enabled = 1 if on else 0
	doc.save(ignore_permissions=True)


class _Doc:
	"""Enough of a Sales Invoice for the hooks: values, .get(), and the copy Frappe loaded before saving."""

	def __init__(self, **kw):
		self.__dict__.update({"doctype": "Sales Invoice", "name": "SINV-TSET-1", "docstatus": 1, "posting_date": nowdate(), "sync_to_tally": 0, "is_return": 0, "tally_voucher_no": None, "tally_guid": None, **kw})

	def get(self, key, default=None):
		return self.__dict__.get(key, default)

	def get_doc_before_save(self):
		return None


def _invoice(**kw):
	return _Doc(**kw)


class TestSettings(FrappeTestCase):
	def setUp(self):
		super().setUp()
		_reset()

	def tearDown(self):
		_reset()
		super().tearDown()

	# ------------------------------------------------------------ defaults and the kill switch
	def test_a_site_that_never_saved_the_settings_pulls_from_tally_and_does_not_send(self):
		self.assertTrue(S.import_enabled())
		self.assertFalse(S.push_enabled())
		self.assertFalse(S.push_enabled("Sales Invoice"))
		self.assertEqual(S.enabled_import_types(), list(S.DEFAULT_IMPORT_TYPES))  # the Purchase Order types are off until ticked
		self.assertEqual(S.enabled_push_types(), [])

	def test_a_plain_journal_is_listed_but_off_until_somebody_ticks_it(self):
		# A type with no saved row reads as ticked, so a Journal on by default would have been pulled and submitted
		# on every site that had saved the form before it existed.
		self.assertIn("Journal", S.IMPORT_VOUCHER_TYPES)
		self.assertNotIn("Journal", S.DEFAULT_IMPORT_TYPES)
		self.assertNotIn("Journal", S.enabled_import_types())
		self.assertEqual(S.PURCHASE_ORDER_TYPES, S.IMPORT_VOUCHER_TYPES[-4:])  # the slice the Purchase Order types rely on
		doc = frappe.get_single(S.SETTINGS)
		doc.set("import_types", [])
		doc.ensure_rows()
		by_type = {r.voucher_type: r for r in doc.import_types}
		self.assertEqual((by_type["Journal"].enabled, by_type["Sales"].enabled), (0, 1))
		_save(import_types=[{"voucher_type": "Journal", "enabled": 1, "auto_submit": 0}])
		self.assertIn("Journal", S.enabled_import_types())

	def _switch(self, **values):
		doc = frappe.get_doc("DMS Sales Settings")
		doc.update(values)
		doc.flags.ignore_mandatory = True
		doc.save(ignore_permissions=True)
		self.addCleanup(frappe.db.delete, "Singles", {"doctype": "DMS Sales Settings", "field": ["like", "show_%_to_%"]})

	def test_by_default_only_tally_to_erp_is_shown(self):
		frappe.db.delete("Singles", {"doctype": "DMS Sales Settings", "field": ["like", "show_%_to_%"]})
		self.assertEqual((S.direction_shown(S.IMPORT), S.direction_shown(S.PUSH)), (True, False))
		form = frappe.get_doc(S.SETTINGS)
		form.run_method("onload")
		self.assertEqual(form.get("__onload")["shown"], {S.IMPORT: True, S.PUSH: False})

	def test_the_dms_switches_show_a_direction_and_switching_off_stops_it(self):
		self._switch(show_tally_to_erp=1, show_erp_to_tally=1)
		self.assertTrue(S.direction_shown(S.PUSH))
		self.assertFalse(S.push_enabled())  # shown is not the same as sending: that is still ticked by hand
		_save(erp_to_tally_enabled=1)
		self._switch(show_tally_to_erp=0, show_erp_to_tally=0)
		self.assertEqual((S.import_enabled(), S.push_enabled()), (False, False))
		self.assertEqual((S.direction_shown(S.IMPORT), S.direction_shown(S.PUSH)), (False, False))
		self._switch(show_tally_to_erp=1, show_erp_to_tally=1)
		self.assertEqual((S.import_enabled(), S.push_enabled()), (True, False))

	def test_a_direction_that_is_running_is_never_hidden(self):
		self._switch(show_erp_to_tally=0)
		_save(erp_to_tally_enabled=1)
		self.assertTrue(S.direction_shown(S.PUSH))

	def test_no_master_is_created_until_its_kind_is_ticked(self):
		self.assertEqual(S.get_agent_settings()["import"]["masters"], [])
		_save(pull_customer_masters=1, pull_item_masters=1)
		self.assertEqual(S.get_agent_settings()["import"]["masters"], ["items", "customers"])
		_save(pull_customer_masters=0, pull_item_masters=0)
		self.assertEqual(S.enabled_master_kinds(), [])

	def test_pulling_can_be_switched_off_and_on(self):
		_save(tally_to_erp_enabled=0)
		self.assertFalse(S.import_enabled())
		_save(tally_to_erp_enabled=1)
		self.assertTrue(S.import_enabled())

	def test_the_site_config_kill_switch_beats_the_checkbox(self):
		_save(tally_to_erp_enabled=1)
		with patch.dict(frappe.local.conf, {"dms_erp_tally_vouchers_enabled": 0}):
			self.assertFalse(S.import_enabled())
		with patch.dict(frappe.local.conf, {"dms_erp_tally_vouchers_enabled": 1}):
			self.assertTrue(S.import_enabled())

	# ------------------------------------------------------------ editing while the agent writes
	def _modified(self):
		return frappe.db.sql("select value from `tabSingles` where doctype = %s and field = 'modified'", S.SETTINGS)[0][0]

	def test_what_the_agent_writes_does_not_make_an_open_form_stale(self):
		_save()  # a saved Single has a modified time
		opened = frappe.get_doc(S.SETTINGS)  # the form somebody has open
		before = self._modified()
		with patch.object(S, "now_datetime", return_value=frappe.utils.add_to_date(None, minutes=5)):
			S.get_agent_settings("v-test")
			S.report_progress("import", "Reading...", start=1)
			S.report_agent_run("import", "done")
			S.request_run("import")
		self.assertEqual(self._modified(), before)
		opened.import_every_minutes = 33
		opened.save(ignore_permissions=True)  # no "Document has been modified after you have opened it"
		self.assertEqual(frappe.db.get_single_value(S.SETTINGS, "import_every_minutes"), 33)

	def test_a_save_from_an_older_form_does_not_wind_the_agents_bookkeeping_back(self):
		_save()
		opened = frappe.get_doc(S.SETTINGS)
		S.get_agent_settings("dms tally agent test")
		S.report_progress("import", "Reading vouchers 1 to 25", done=25, total=394, start=1)
		opened.import_every_minutes = 44
		opened.save(ignore_permissions=True)
		now = frappe.get_doc(S.SETTINGS)
		self.assertEqual(now.agent_version, "dms tally agent test")
		self.assertEqual((now.import_run_state, now.import_progress_done, now.import_progress_total), ("Running", 25, 394))
		self.assertIn("Reading vouchers 1 to 25", now.import_run_log)

	def test_two_people_saving_the_settings_are_still_caught(self):
		_save()
		first, second = frappe.get_doc(S.SETTINGS), frappe.get_doc(S.SETTINGS)
		first.import_every_minutes = 10
		first.save(ignore_permissions=True)
		second.import_every_minutes = 20
		frappe.db.sql("update `tabSingles` set value = %s where doctype = %s and field = 'modified'", (frappe.utils.add_to_date(None, minutes=1).isoformat(sep=" "), S.SETTINGS))
		with self.assertRaises(frappe.TimestampMismatchError):
			second.save(ignore_permissions=True)

	def test_every_voucher_type_and_document_type_is_listed_on_the_form(self):
		doc = frappe.get_doc(S.SETTINGS)
		doc.run_method("onload")
		self.assertEqual([r.voucher_type for r in doc.import_types], list(S.IMPORT_VOUCHER_TYPES))
		self.assertEqual([r.document_type for r in doc.push_types], [label for label, _ in S.PUSH_REGISTRY])
		by_type = {r.document_type: r.availability for r in doc.push_types}
		self.assertEqual(set(by_type.values()), {"Ready"})  # every type listed can be sent now

	def test_only_the_ticked_voucher_types_are_pulled(self):
		doc = frappe.get_doc(S.SETTINGS)
		doc.run_method("onload")
		for row in doc.import_types:
			row.enabled = 1 if row.voucher_type in ("Sales", "Contra") else 0
		doc.save(ignore_permissions=True)
		self.assertEqual(S.enabled_import_types(), ["Sales", "Contra"])

	# ------------------------------------------------------------ ERP -> Tally
	def test_switching_sending_on_starts_from_today_and_creates_the_sync_fields(self):
		doc = _save(erp_to_tally_enabled=1)
		_tick(doc, "Sales Invoice")
		self.assertEqual(str(S.push_from_date()), nowdate())
		self.assertTrue(frappe.get_meta("Sales Invoice").has_field("tally_sync_status"))
		self.assertTrue(S.push_enabled("Sales Invoice"))
		self.assertFalse(S.push_enabled("Delivery Note"))
		self.assertEqual(S.enabled_push_types(), ["Sales Invoice"])

	def test_a_type_that_is_not_built_cannot_be_switched_on(self):
		not_built = [(label, False if label == "Payment Entry" else built) for label, built in S.PUSH_REGISTRY]
		with patch.object(S, "PUSH_REGISTRY", not_built):
			doc = _save(erp_to_tally_enabled=1)
			with self.assertRaises(frappe.ValidationError):
				_tick(doc, "Payment Entry")

	def test_a_ticked_type_sends_nothing_while_the_main_switch_is_off(self):
		doc = _save(erp_to_tally_enabled=1)
		_tick(doc, "Sales Invoice")
		_save(erp_to_tally_enabled=0)
		self.assertFalse(S.push_enabled("Sales Invoice"))
		self.assertEqual(S.enabled_push_types(), [])

	def test_documents_before_the_from_date_are_never_sent_automatically(self):
		doc = _save(erp_to_tally_enabled=1, push_from_date=nowdate())
		_tick(doc, "Sales Invoice")
		self.assertTrue(S.auto_push_applies("Sales Invoice", nowdate()))
		self.assertTrue(S.auto_push_applies("Sales Invoice", add_days(nowdate(), 3)))
		self.assertFalse(S.auto_push_applies("Sales Invoice", add_days(nowdate(), -1)))
		self.assertFalse(S.auto_push_applies("Delivery Note", nowdate()))

	def test_documents_after_the_to_date_are_not_sent_automatically(self):
		self.addCleanup(_save, push_to_date=None)  # the settings are one shared record: leave the end open for the next test
		doc = _save(erp_to_tally_enabled=1, push_from_date=add_days(nowdate(), -5), push_to_date=add_days(nowdate(), 2))
		_tick(doc, "Sales Invoice")
		self.assertTrue(S.auto_push_applies("Sales Invoice", add_days(nowdate(), -5)))  # the first day is in
		self.assertTrue(S.auto_push_applies("Sales Invoice", nowdate()))
		self.assertTrue(S.auto_push_applies("Sales Invoice", add_days(nowdate(), 2)))  # the last day is in
		self.assertFalse(S.auto_push_applies("Sales Invoice", add_days(nowdate(), 3)))
		self.assertFalse(S.auto_push_applies("Sales Invoice", add_days(nowdate(), -6)))

	def test_an_empty_to_date_leaves_the_end_open_and_a_backwards_range_is_refused(self):
		self.addCleanup(_save, push_to_date=None)
		doc = _save(erp_to_tally_enabled=1, push_from_date=nowdate(), push_to_date=None)
		_tick(doc, "Sales Invoice")
		self.assertTrue(S.auto_push_applies("Sales Invoice", add_days(nowdate(), 400)))
		with self.assertRaises(frappe.ValidationError):
			_save(erp_to_tally_enabled=1, push_from_date=nowdate(), push_to_date=add_days(nowdate(), -1))

	def test_a_fixed_import_window_is_passed_to_the_agent_and_a_backwards_one_refused(self):
		self.addCleanup(_save, import_from_date=None, import_to_date=None)
		_save(import_from_date="2026-08-01", import_to_date="2026-08-15")
		out = S.get_agent_settings()
		self.assertEqual((out["import"]["fromDate"], out["import"]["toDate"]), ("2026-08-01", "2026-08-15"))
		with self.assertRaises(frappe.ValidationError):
			_save(import_from_date="2026-08-15", import_to_date="2026-08-01")
		doc = _save(import_from_date=None, import_to_date=add_days(nowdate(), 5))  # no start given: it starts today, as sending does
		self.assertEqual(str(doc.import_from_date), nowdate())
		self.assertEqual(S.get_agent_settings()["import"]["daysBack"], 0)  # an older agent that only knows days gets today too

	def test_the_sync_now_preview_counts_the_queue_by_type_and_skips_empty_types(self):
		_save(erp_to_tally_enabled=1, push_from_date="2026-12-01", push_to_date="2026-12-31")
		self.addCleanup(_save, push_to_date=None)
		asked = []

		def fake_get_all(doctype, filters=None, fields=None, **kw):
			asked.append((doctype, dict(filters)))
			n = {("Sales Invoice", 0): 3, ("Sales Invoice", 1): 0, ("Delivery Note", None): 2}[(doctype, filters.get("is_return"))]
			return [frappe._dict({"n": n, "first": "2026-12-01", "last": "2026-12-02" if n else None})]

		with (
			patch.object(S, "enabled_push_types", return_value=["Sales Invoice", "Credit Note", "Delivery Note"]),
			patch.object(S.frappe, "get_all", side_effect=fake_get_all),
		):
			out = S.push_preview()
		self.assertEqual([t["type"] for t in out["types"]], ["Sales Invoice", "Delivery Note"])  # Credit Note has none queued
		self.assertEqual([t["count"] for t in out["types"]], [3, 2])
		self.assertEqual(out["total"], 5)
		self.assertEqual((out["fromDate"], out["toDate"]), ("2026-12-01", "2026-12-31"))
		# only what is queued is counted, and an invoice and a credit note are told apart
		self.assertTrue(all(f["tally_sync_status"] == "Pending" and f["docstatus"] == 1 for _, f in asked))
		self.assertEqual({(d, f.get("is_return")) for d, f in asked}, {("Sales Invoice", 0), ("Sales Invoice", 1), ("Delivery Note", None)})

	def test_the_preview_is_empty_when_sending_is_off(self):
		_save(erp_to_tally_enabled=0)
		self.assertEqual(S.push_preview()["total"], 0)

	# ------------------------------------------------------------ what the agent is told
	def test_the_agent_is_told_what_to_do_and_its_visit_is_recorded(self):
		doc = _save(erp_to_tally_enabled=1, import_from_date=add_days(nowdate(), -10), import_schedule_style="Daily", import_daily_time="21:30:00")
		_tick(doc, "Sales Invoice")
		out = S.get_agent_settings(agent_version="agent 2026.11")
		self.assertTrue(out["importEnabled"])
		self.assertEqual(out["import"]["daysBack"], 10)
		self.assertEqual((out["import"]["fromDate"], out["import"]["toDate"]), (str(add_days(nowdate(), -10)), None))
		self.assertEqual(out["import"]["schedule"], {"run_daily_at": "21:30"})
		self.assertEqual(out["import"]["types"], list(S.DEFAULT_IMPORT_TYPES))
		self.assertTrue(out["pushEnabled"])
		self.assertEqual(out["pushTypes"], ["Sales Invoice"])
		self.assertIsNone(out["import"]["runRequestedOn"])
		self.assertEqual(frappe.db.get_single_value(S.SETTINGS, "agent_version"), "agent 2026.11")
		self.assertIsNotNone(frappe.db.get_single_value(S.SETTINGS, "agent_last_seen"))

	def test_nothing_is_pulled_by_itself_until_somebody_chooses_a_timetable(self):
		# Switching the pull on must not mean a run tonight: the agent gets no timetable and waits for Run now.
		self.assertEqual(S.import_schedule(), {})
		_save(tally_to_erp_enabled=1)
		self.assertEqual(S.get_agent_settings()["import"]["schedule"], {})
		self.assertEqual(frappe.get_meta(S.SETTINGS).get_field("import_schedule_style").default, S.MANUAL)
		S.request_run("import")
		self.assertIsNotNone(S.get_agent_settings()["import"]["runRequestedOn"])

	def test_the_schedule_choices_become_what_the_agent_reads(self):
		_save(import_schedule_style="Weekly", import_weekly_day="Sunday", import_daily_time="23:00:00")
		self.assertEqual(S.import_schedule(), {"run_weekly": "Sun 23:00"})
		_save(import_schedule_style="Every few minutes", import_every_minutes=15, import_between_from="07:00:00", import_between_to="22:00:00")
		self.assertEqual(S.import_schedule(), {"run_every_minutes": "15", "run_between": "07:00-22:00"})
		_save(import_schedule_style="Daily", import_daily_time="06:15:00")
		self.assertEqual(S.import_schedule(), {"run_daily_at": "06:15"})
		_save(import_schedule_style=S.MANUAL)
		self.assertEqual(S.import_schedule(), {})

	def test_the_run_now_buttons_leave_a_request_the_agents_report_clears(self):
		S.request_run("import")
		self.assertIsNotNone(S.get_agent_settings()["import"]["runRequestedOn"])
		S.report_agent_run("import", "7 drafts made")
		self.assertIsNone(S.get_agent_settings()["import"]["runRequestedOn"])
		self.assertEqual(frappe.db.get_single_value(S.SETTINGS, "import_last_result"), "7 drafts made")
		self.assertIsNotNone(frappe.db.get_single_value(S.SETTINGS, "import_last_run"))

	def test_the_sending_button_refuses_while_sending_is_off_and_pulling_while_it_is_off(self):
		with self.assertRaises(frappe.ValidationError):
			S.request_run("push")
		_save(tally_to_erp_enabled=0)
		with self.assertRaises(frappe.ValidationError):
			S.request_run("import")
		with self.assertRaises(frappe.ValidationError):
			S.request_run("sideways")

	# ------------------------------------------------------------ the live run
	def test_before_any_run_there_is_nothing_to_show(self):
		self.assertEqual(S.get_progress("import"), {"state": "", "requestedOn": None, "done": 0, "total": 0, "log": [], "lastRun": None, "lastResult": None})

	def test_pressing_run_now_shows_that_the_agent_is_being_waited_for(self):
		S.request_run("import")
		d = S.get_progress("import")
		self.assertEqual((d["state"], d["done"], d["total"]), ("Requested", 0, 0))
		self.assertIn("waiting for the agent", d["log"][0])
		self.assertIsNotNone(d["requestedOn"])

	def test_the_agents_steps_appear_in_order_with_a_progress_bar(self):
		S.request_run("import")
		S.report_progress("import", "Run started on the Tally PC.", start=1)
		S.report_progress("import", "Reading the voucher list from Tally...")
		S.report_progress("import", "Reading vouchers 1 to 25 of 60 from Tally...", done=0, total=60)
		S.report_progress("import", "Sent 25: 24 draft(s) made", done=25, total=60)
		d = S.get_progress("import")
		self.assertEqual((d["state"], d["done"], d["total"]), ("Running", 25, 60))
		self.assertEqual([line[10:] for line in d["log"]], ["Run started on the Tally PC.", "Reading the voucher list from Tally...", "Reading vouchers 1 to 25 of 60 from Tally...", "Sent 25: 24 draft(s) made"])
		self.assertRegex(d["log"][0], r"^\d\d:\d\d:\d\d  ")  # each line is time-stamped

	def test_a_new_run_starts_a_fresh_log_and_a_finished_one_says_so(self):
		S.report_progress("import", "first run", start=1)
		S.report_progress("import", "second run", start=1)
		self.assertEqual(len(S.get_progress("import")["log"]), 1)
		S.request_run("import")
		S.report_progress("import", "working")
		S.report_agent_run("import", "7 drafts made")
		d = S.get_progress("import")
		self.assertEqual(d["state"], "Finished")
		self.assertIsNone(d["requestedOn"])
		self.assertIn("Finished: 7 drafts made", d["log"][-1])
		self.assertEqual(d["lastResult"], "7 drafts made")

	def test_the_two_directions_keep_separate_progress(self):
		S.report_progress("import", "pulling", start=1, done=1, total=2)
		S.report_progress("push", "sending", start=1)
		self.assertEqual((S.get_progress("import")["done"], S.get_progress("push")["done"]), (1, 0))
		self.assertIn("pulling", S.get_progress("import")["log"][0])
		self.assertIn("sending", S.get_progress("push")["log"][0])

	def test_the_log_keeps_only_the_latest_lines(self):
		S.report_progress("import", "start", start=1)
		for i in range(S.MAX_LOG_LINES + 30):
			S.report_progress("import", f"line {i}")
		log = S.get_progress("import")["log"]
		self.assertEqual(len(log), S.MAX_LOG_LINES)
		self.assertTrue(log[-1].endswith(f"line {S.MAX_LOG_LINES + 29}"))

	def test_progress_refuses_an_unknown_direction(self):
		with self.assertRaises(frappe.ValidationError):
			S.report_progress("sideways", "x")
		with self.assertRaises(frappe.ValidationError):
			S.get_progress("sideways")

	# ------------------------------------------------------------ the log
	def test_a_voucher_has_one_log_row_updated_on_every_try_and_a_success_replaces_a_failure(self):
		S.write_log(S.IMPORT, "Not placed", tally_guid="g-1", tally_voucher_type="Sales", tally_voucher_no="S1", message="Customer not in the ERP: X")
		S.write_log(S.IMPORT, "Not placed", tally_guid="g-1", tally_voucher_type="Sales", tally_voucher_no="S1", message="Customer not in the ERP: X")
		rows = frappe.get_all(S.LOG, filters={"tally_guid": "g-1"}, fields=["status", "attempts", "message"])
		self.assertEqual((len(rows), rows[0].status, rows[0].attempts), (1, "Not placed", 2))
		S.write_log(S.IMPORT, "Success", "Sales Invoice", "SINV-9", "Sales", "S1", "g-1", "Draft made.")
		rows = frappe.get_all(S.LOG, filters={"tally_guid": "g-1"}, fields=["status", "attempts", "reference_name"])
		self.assertEqual((len(rows), rows[0].status, rows[0].reference_name, rows[0].attempts), (1, "Success", "SINV-9", 3))

	def test_a_sent_document_is_keyed_by_its_doctype_and_name_and_directions_stay_apart(self):
		S.write_log(S.PUSH, "Failed", "Sales Invoice", "SINV-1", "Sales", message="Ledger 'X' does not exist!")
		S.write_log(S.PUSH, "Success", "Sales Invoice", "SINV-1", "Sales", "SINV-1", message="Sent to Tally.")
		S.write_log(S.IMPORT, "Success", "Sales Invoice", "SINV-1", "Sales", "S1", "g-2")
		self.assertEqual(frappe.db.count(S.LOG, {"direction": "ERP to Tally", "reference_name": "SINV-1"}), 1)
		self.assertEqual(frappe.db.get_value(S.LOG, {"direction": "ERP to Tally", "reference_name": "SINV-1"}, "status"), "Success")
		self.assertEqual(frappe.db.count(S.LOG, {"direction": "Tally to ERP"}), 1)

	def test_an_import_batch_logs_what_was_made_and_what_could_not_be_placed(self):
		S.write_import_log(
			[{"doctype": "Delivery Note", "name": "DN-1", "type": "Delivery Note", "voucher": "4400", "guid": "g-a"}],
			[{"type": "Sales", "voucher": "PI/1", "guid": "g-b", "reason": "Godown not in the ERP: Bay Z"}],
		)
		by = {r.tally_guid: r for r in frappe.get_all(S.LOG, fields=["tally_guid", "status", "reference_name", "message"])}
		self.assertEqual((by["g-a"].status, by["g-a"].reference_name), ("Success", "DN-1"))
		self.assertEqual((by["g-b"].status, by["g-b"].message), ("Not placed", "Godown not in the ERP: Bay Z"))

	def test_a_log_failure_never_breaks_the_caller(self):
		with patch.object(frappe, "get_doc", side_effect=RuntimeError("disk full")), patch.object(frappe, "log_error") as logged:
			S.write_log(S.PUSH, "Success", "Sales Invoice", "SINV-NEW", message="x")  # no exception
		logged.assert_called_once()

	def test_recent_log_lists_the_newest_first_for_one_direction(self):
		S.write_log(S.PUSH, "Success", "Sales Invoice", "SINV-A", message="a")
		S.write_log(S.IMPORT, "Success", tally_guid="g-x", message="b")
		rows = S.recent_log("push")
		self.assertEqual([r.reference_name for r in rows], ["SINV-A"])

	# ------------------------------------------------------------ Sales Invoice, through the settings
	def _on(self, from_date=None):
		doc = _save(erp_to_tally_enabled=1, **({"push_from_date": from_date} if from_date else {}))
		_tick(doc, "Sales Invoice")

	def test_with_sending_off_a_submitted_invoice_is_not_touched(self):
		with patch.object(T, "_set") as setter:
			T.on_submit(_invoice())
		setter.assert_not_called()

	def test_with_sending_on_a_new_invoice_is_queued_by_itself(self):
		self._on()
		with patch.object(T, "_set") as setter:
			T.on_submit(_invoice())
		self.assertEqual(setter.call_args.kwargs, {"sync_to_tally": 1, "tally_sync_status": "Pending", "tally_sync_error": None})

	def test_an_invoice_dated_before_the_from_date_is_left_alone_unless_it_was_ticked(self):
		self._on(from_date=nowdate())
		old = _invoice(posting_date=add_days(nowdate(), -5))
		with patch.object(T, "_set") as setter:
			T.on_submit(old)
		setter.assert_not_called()
		ticked = _invoice(posting_date=add_days(nowdate(), -5), sync_to_tally=1)
		with patch.object(T, "_set") as setter:
			T.on_submit(ticked)
		self.assertEqual(setter.call_args.kwargs["tally_sync_status"], "Pending")

	def test_an_invoice_or_credit_note_that_came_from_tally_is_skipped_and_logged(self):
		self._on()
		_tick(_save(), "Credit Note")
		with patch.object(T, "_set") as setter:
			T.on_submit(_invoice(tally_guid="abc"))
		self.assertEqual(setter.call_args.kwargs["tally_sync_status"], "Skipped")
		with patch.object(T, "_set"):
			T.on_submit(_invoice(is_return=1, name="SINV-RET-1", tally_guid="g-ret"))
		self.assertEqual(frappe.db.get_value(S.LOG, {"reference_name": "SINV-RET-1"}, "status"), "Skipped")

	def test_a_problem_in_the_sync_never_stops_an_invoice_being_saved(self):
		self._on()
		with patch.object(T, "_queue_if_requested", side_effect=RuntimeError("boom")), patch.object(frappe, "log_error") as logged:
			T.on_submit(_invoice())  # does not raise
			T.on_update_after_submit(_invoice())
			T.on_cancel(_invoice())
		self.assertEqual(logged.call_count, 2)  # submit and update; a cancel of a never-queued invoice has nothing to do

	def test_the_agents_endpoints_refuse_while_sending_is_off(self):
		with self.assertRaises(frappe.ValidationError):
			T.get_pending_invoices()
		with self.assertRaises(frappe.ValidationError):
			T.report_sync_result("SINV-1", 1)

	def test_a_report_from_the_agent_is_logged(self):
		self._on()
		real = frappe.db.get_value

		def get_value(doctype, *args, **kwargs):
			# the status check inside report_sync_result says Pending; everything else (the log's lookups) is real
			return "Pending" if doctype == "Sales Invoice" else real(doctype, *args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=get_value), patch.object(T, "_set"):
			T.report_sync_result("SINV-REP-1", 1, tally_voucher_no="SINV-REP-1")
			T.report_sync_result("SINV-REP-2", 0, error="Ledger 'X' does not exist!")
		self.assertEqual(frappe.db.get_value(S.LOG, {"reference_name": "SINV-REP-1"}, "status"), "Success")
		failed = frappe.db.get_value(S.LOG, {"reference_name": "SINV-REP-2"}, ["status", "message"], as_dict=True)
		self.assertEqual((failed.status, failed.message), ("Failed", "Ledger 'X' does not exist!"))


class TestStateFieldIndex(FrappeTestCase):
	"""The agent polls `tally_sync_status = 'Pending'` on every switched-on type each minute; unindexed that is
	a full scan of the document table every time."""

	def test_a_new_state_field_is_created_with_an_index(self):
		for doctype in ("Sales Invoice", "Delivery Note", "Journal Entry"):
			field = next(f for f in S.state_fields(doctype) if f["fieldname"] == S.STATE_FIELD)
			self.assertEqual(field.get("search_index"), 1, doctype)

	def test_the_patch_indexes_a_field_a_site_made_without_one_and_keeps_it(self):
		from dms_erp.patches import index_tally_sync_status
		from dms_erp.patches._indexes import has_index

		doctypes = frappe.get_all("Custom Field", filters={"fieldname": S.STATE_FIELD}, pluck="dt")
		if not doctypes:
			self.skipTest("no document type carries the Tally sync state field on this site")
		doctype = doctypes[0]
		field = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": S.STATE_FIELD}, "name")
		# the state of a site that made the field before it asked for an index
		frappe.db.sql_ddl(f"alter table `tab{doctype}` drop index if exists `{S.STATE_FIELD}`")
		frappe.db.sql_ddl(f"alter table `tab{doctype}` drop index if exists `{S.STATE_FIELD}_index`")
		frappe.db.set_value("Custom Field", field, "search_index", 0, update_modified=False)
		frappe.clear_cache(doctype=doctype)
		self.assertFalse(has_index(doctype, S.STATE_FIELD))

		index_tally_sync_status.execute()
		index_tally_sync_status.execute()  # running it again changes nothing

		self.assertTrue(has_index(doctype, S.STATE_FIELD))
		self.assertEqual(frappe.db.get_value("Custom Field", field, "search_index"), 1)
		# the next `bench migrate` syncs the table to its metadata and must not drop what the patch built
		frappe.db.updatedb(doctype)
		self.assertTrue(has_index(doctype, S.STATE_FIELD))
