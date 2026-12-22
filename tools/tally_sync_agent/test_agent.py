"""Tests for the voucher window, batch reads and schedule in agent.py. Standard library only, no Tally or ERP:

    python -m unittest test_agent -v      (from this folder)
"""

import datetime
import os
import tempfile
import unittest
import urllib.error
from typing import ClassVar
from unittest import mock

import agent

DT = datetime.datetime


def make_config(extra=""):
	ini = (
		"[erp]\nurl = http://erp.test\napi_key = k\napi_secret = s\n"
		"[tally]\nurl = http://tally.test:9000\ncompany = Test Co\n" + extra
	)
	fd, path = tempfile.mkstemp(suffix=".ini")
	with os.fdopen(fd, "w", encoding="utf-8") as f:
		f.write(ini)
	try:
		return agent.Config(path)
	finally:
		os.remove(path)


class TestSinceFormula(unittest.TestCase):
	def _eval(self, formula, day):
		"""The formula as Python, run for one date -- the same comparisons Tally is given."""
		expr = (
			formula.replace("$$YearOfDate:$Date", str(day.year))
			.replace("$$MonthOfDate:$Date", str(day.month))
			.replace("$$DayOfDate:$Date", str(day.day))
			.replace(" OR ", " or ")
			.replace(" AND ", " and ")
			.replace(" = ", " == ")
		)
		return eval(expr)

	def test_it_selects_exactly_the_dates_on_or_after_the_start(self):
		# Month ends, year ends and a leap day, on both sides of several starts.
		for since in ("20260815", "20260101", "20261231", "20260301", "20240229", "20260430"):
			formula = agent.since_formula(since)
			start = datetime.datetime.strptime(since, "%Y%m%d").date()
			day = start - datetime.timedelta(days=800)
			while day < start + datetime.timedelta(days=800):
				self.assertEqual(self._eval(formula, day), day >= start, f"{since} vs {day}")
				day += datetime.timedelta(days=1)

	def test_it_is_one_sided_because_tally_refuses_a_long_two_sided_formula(self):
		self.assertNotIn("<=", agent.since_formula("20260815"))


class TestResolveSince(unittest.TestCase):
	TODAY = datetime.date(2026, 8, 20)

	def test_a_fixed_date_wins_over_days_back(self):
		cfg = make_config("[vouchers]\nfrom_date = 2026-08-01\nfrom_days_back = 7\n")
		self.assertEqual(agent.resolve_since(cfg, self.TODAY), "20260801")

	def test_days_back_counts_from_today_and_crosses_a_month(self):
		self.assertEqual(agent.resolve_since(make_config("[vouchers]\nfrom_days_back = 7\n"), self.TODAY), "20260813")
		self.assertEqual(agent.resolve_since(make_config("[vouchers]\nfrom_days_back = 25\n"), self.TODAY), "20260726")

	def test_nothing_set_means_the_whole_year(self):
		self.assertIsNone(agent.resolve_since(make_config(), self.TODAY))

	def test_dates_may_be_written_three_ways_and_a_bad_one_stops_the_agent(self):
		for text in ("2026-08-15", "15-08-2026", "20260815"):
			self.assertEqual(agent._yyyymmdd(text), "20260815")
		with self.assertRaises(SystemExit):
			agent._yyyymmdd("last week")


class TestTypes(unittest.TestCase):
	def test_tallys_odd_spacing_is_found_whichever_way_it_is_typed(self):
		self.assertEqual(agent._canon_types("Credit Note (Purchase), sales ,Debit Note"), ["Credit Note ( Purchase)", "Sales", "Debit Note"])

	def test_an_unknown_type_stops_the_agent_rather_than_being_ignored(self):
		with self.assertRaises(SystemExit):
			agent._canon_types("Sales, Salez")

	def test_none_given_means_all(self):
		self.assertIsNone(agent._canon_types(""))


class TestSchedule(unittest.TestCase):
	def sched(self, **items):
		return agent.parse_schedule(items)

	def test_daily_runs_today_if_the_time_is_ahead_else_tomorrow(self):
		s = self.sched(run_daily_at="22:00")
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 9, 0)), DT(2026, 8, 20, 22, 0))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 22, 0)), DT(2026, 8, 21, 22, 0))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 31, 23, 30)), DT(2026, 9, 1, 22, 0))  # month end
		self.assertEqual(agent.next_run(s, DT(2026, 12, 31, 23, 30)), DT(2027, 1, 1, 22, 0))  # year end

	def test_several_daily_times_pick_the_nearest(self):
		s = self.sched(run_daily_at="08:00, 13:30, 22:00")
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 9, 0)), DT(2026, 8, 20, 13, 30))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 23, 0)), DT(2026, 8, 21, 8, 0))

	def test_weekly_runs_on_the_named_day(self):
		s = self.sched(run_weekly="Sun 23:00")
		# 20 Aug 2026 is a Thursday
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 9, 0)), DT(2026, 8, 23, 23, 0))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 23, 23, 0)), DT(2026, 8, 30, 23, 0))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 23, 10, 0)), DT(2026, 8, 23, 23, 0))

	def test_every_n_minutes_within_hours(self):
		s = self.sched(run_every_minutes="30", run_between="07:00-22:00")
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 9, 10)), DT(2026, 8, 20, 9, 40))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 21, 50)), DT(2026, 8, 21, 7, 0))  # 22:20 is outside the hours
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 22, 0)), DT(2026, 8, 21, 7, 0))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 3, 0)), DT(2026, 8, 20, 7, 0))

	def test_every_n_minutes_without_hours_just_repeats(self):
		self.assertEqual(agent.next_run(self.sched(run_every_minutes="15"), DT(2026, 8, 20, 23, 50)), DT(2026, 8, 21, 0, 5))

	def test_hours_that_cross_midnight(self):
		s = self.sched(run_every_minutes="60", run_between="22:00-06:00")
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 23, 0)), DT(2026, 8, 21, 0, 0))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 21, 6, 0)), DT(2026, 8, 21, 22, 0))

	def test_styles_can_be_combined_and_the_earliest_wins(self):
		s = self.sched(run_daily_at="22:00", run_every_minutes="30", run_between="09:00-10:00")
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 9, 10)), DT(2026, 8, 20, 9, 40))
		self.assertEqual(agent.next_run(s, DT(2026, 8, 20, 11, 0)), DT(2026, 8, 20, 22, 0))

	def test_nothing_set_is_no_schedule(self):
		self.assertIsNone(agent.parse_schedule({}))
		self.assertIsNone(agent.parse_schedule({"run_daily_at": "  "}))

	def test_a_bad_time_or_day_stops_the_agent(self):
		for bad in ({"run_daily_at": "25:00"}, {"run_daily_at": "noon"}, {"run_weekly": "Someday 10:00"}):
			with self.assertRaises(SystemExit):
				agent.parse_schedule(bad)

	def test_it_is_read_from_the_config_file(self):
		cfg = make_config("[schedule]\nrun_daily_at = 22:00\n[vouchers]\nfrom_days_back = 7\ntypes = Sales, Delivery Note\nread_batch = 10\n")
		self.assertEqual(cfg.schedule, {"daily": [(22, 0)]})
		self.assertEqual((cfg.voucher_days_back, cfg.voucher_types, cfg.read_batch), (7, ["Sales", "Delivery Note"], 10))
		plain = make_config()
		self.assertEqual((plain.schedule, plain.voucher_days_back, plain.voucher_types, plain.read_batch), (None, None, None, 25))


class FakeTally:
	"""Stands in for the Tally requests: records what was asked, answers with canned vouchers."""

	def __init__(self, index):
		self.index = index
		self.reads = []  # the guids of each detail request

	def details(self, cfg, guids):
		self.reads.append(list(guids))
		return {g: {"guid": g, "type": "Sales", "number": g, "rows": []} for g in guids if g not in getattr(self, "missing", ())}


class TestSendVouchers(unittest.TestCase):
	def setUp(self):
		self.cfg = make_config("[vouchers]\nread_batch = 2\n")
		self.index = [
			{"guid": f"g{i}", "type": "Sales", "number": f"S{i}", "date": f"202608{10 + i}", "cancelled": False, "optional": False} for i in range(1, 6)
		] + [
			{"guid": "gx", "type": "Sales", "number": "SX", "date": "20260815", "cancelled": True, "optional": False},
			{"guid": "go", "type": "Sales", "number": "SO", "date": "20260815", "cancelled": False, "optional": True},
			{"guid": "gj", "type": "Journal", "number": "J1", "date": "20260815", "cancelled": False, "optional": False},
		]
		self.tally = FakeTally(self.index)
		self.sent = []

		def erp(cfg, method, http="GET", data=None):
			import json

			if method.endswith("filter_new_tally_vouchers"):
				return json.loads(data["guids"])
			batch = json.loads(data["vouchers"])
			self.sent.append([v["guid"] for v in batch])
			return {"created": [{"voucher": v["number"]} for v in batch], "alreadyInErp": 0, "unplaced": [], "ignored": {}, "newItems": [], "newBatches": []}

		patches = [
			mock.patch.object(agent, "tally_voucher_index", side_effect=lambda cfg, since=None: self.index),
			mock.patch.object(agent, "tally_voucher_details", side_effect=self.tally.details),
			mock.patch.object(agent, "erp_call", side_effect=erp),
			mock.patch.object(agent, "tally_items", return_value={}),
		]
		for p in patches:
			p.start()
			self.addCleanup(p.stop)

	def test_cancelled_and_optional_vouchers_are_never_read_in_full(self):
		agent.send_vouchers(self.cfg, types=["Sales"])
		read = [g for batch in self.tally.reads for g in batch]
		self.assertNotIn("gx", read)
		self.assertNotIn("go", read)
		self.assertNotIn("gj", read)  # another type

	def test_vouchers_are_read_and_sent_in_batches_of_read_batch_oldest_first(self):
		agent.send_vouchers(self.cfg, types=["Sales"])
		self.assertEqual(self.tally.reads, [["g1", "g2"], ["g3", "g4"], ["g5"]])
		self.assertEqual(self.sent, [["g1", "g2"], ["g3", "g4"], ["g5"]])

	def test_types_are_sent_in_the_order_they_depend_on_each_other_whatever_their_dates(self):
		# the money and the sale are dated before the purchase that makes the sale's batch
		kinds = ["Bank Receipt", "Sales", "Credit Note", "Delivery Note", "Stock Journal", "Purchase", "Journal", "Proforma Invoice", "Purchase Order (Agst Dealer PO)"]
		self.index[:] = [{"guid": f"o{i}", "type": k, "number": str(i), "date": f"202608{10 + i}", "cancelled": False, "optional": False} for i, k in enumerate(kinds)]
		self.tally = FakeTally(self.index)
		with mock.patch.object(agent, "tally_voucher_details", side_effect=self.tally.details):
			agent.send_vouchers(self.cfg, types=kinds)
		sent = [kinds[int(g[1:])] for batch in self.sent for g in batch]
		self.assertEqual(sent, ["Proforma Invoice", "Purchase Order (Agst Dealer PO)", "Purchase", "Stock Journal", "Delivery Note", "Sales", "Credit Note", "Bank Receipt", "Journal"])

	def test_the_window_start_is_passed_to_tally_and_also_applied_here(self):
		with mock.patch.object(agent, "tally_voucher_index", side_effect=lambda cfg, since=None: self.index) as idx:
			agent.send_vouchers(self.cfg, since="20260813", types=["Sales"])
		idx.assert_called_once_with(self.cfg, "20260813")
		self.assertEqual([g for batch in self.sent for g in batch], ["g3", "g4", "g5"])

	def test_the_window_end_is_applied_here_and_the_tally_query_is_unchanged(self):
		with mock.patch.object(agent, "tally_voucher_index", side_effect=lambda cfg, since=None: self.index) as idx:
			agent.send_vouchers(self.cfg, since="20260812", until="20260814", types=["Sales"])
		idx.assert_called_once_with(self.cfg, "20260812")  # still just the start, as before
		self.assertEqual([g for batch in self.sent for g in batch], ["g2", "g3", "g4"])  # g1 is before, g5 after

		self.sent.clear()
		with mock.patch.object(agent, "tally_voucher_index", side_effect=lambda cfg, since=None: self.index):
			agent.send_vouchers(self.cfg, until="20260813", types=["Sales"])  # an end with no start
		self.assertEqual([g for batch in self.sent for g in batch], ["g1", "g2", "g3"])

	def test_the_window_reads_in_words(self):
		self.assertEqual(agent.window_text("20260801", "20260815"), "dated 20260801 to 20260815")
		self.assertEqual(agent.window_text("20260801"), "dated 20260801 or later")
		self.assertEqual(agent.window_text(None, "20260815"), "dated up to 20260815")
		self.assertEqual(agent.window_text(None), "this year")

	def test_a_voucher_tally_does_not_return_is_left_for_the_next_run_not_lost(self):
		self.tally.missing = {"g2"}
		agent.send_vouchers(self.cfg, types=["Sales"])
		self.assertEqual([g for batch in self.sent for g in batch], ["g1", "g3", "g4", "g5"])

	def test_a_dry_run_sends_nothing(self):
		agent.send_vouchers(self.cfg, dry_run=True, types=["Sales"])
		self.assertEqual(self.sent, [])


class TestPurchaseOrderLine(unittest.TestCase):
	def test_a_purchase_order_lines_due_date_is_read_as_tally_writes_it(self):
		block = (
			"<VOUCHER><GUID>g-po</GUID><VOUCHERTYPENAME>Purchase Order (Agst Dealer PO)</VOUCHERTYPENAME><VOUCHERNUMBER>DPO/1</VOUCHERNUMBER>"
			"<DATE>20260810</DATE><PARTYLEDGERNAME>Some Supplier</PARTYLEDGERNAME>"
			"<ALLINVENTORYENTRIES.LIST><STOCKITEMNAME>Item A</STOCKITEMNAME><RATE>558.00/Box</RATE>"
			"<BATCHALLOCATIONS.LIST><ACTUALQTY> 38 Box 0 peices</ACTUALQTY><AMOUNT>-21204.00</AMOUNT><ORDERDUEDATE>10-Aug-26</ORDERDUEDATE></BATCHALLOCATIONS.LIST>"
			"</ALLINVENTORYENTRIES.LIST></VOUCHER>"
		)
		row = agent._voucher_from_block(block)["rows"][0]
		self.assertEqual((row["item"], row["due"], row["rate"]), ("Item A", "10-Aug-26", "558.00/Box"))


class TestBatchRead(unittest.TestCase):
	def test_several_vouchers_come_back_from_one_request_keyed_by_id(self):
		xml = "".join(f'<VOUCHER REMOTEID="x"><GUID>{g}</GUID><VOUCHERTYPENAME>Sales</VOUCHERTYPENAME><VOUCHERNUMBER>N-{g}</VOUCHERNUMBER></VOUCHER>' for g in ("a1", "b2", "c3"))
		with mock.patch.object(agent, "_voucher_collection", return_value=xml) as call:
			out = agent.tally_voucher_details(make_config(), ["a1", "b2", "c3"])
		self.assertEqual(sorted(out), ["a1", "b2", "c3"])
		self.assertEqual(out["b2"]["number"], "N-b2")
		self.assertEqual(call.call_count, 1)
		self.assertEqual(call.call_args.kwargs["where"], '$GUID = "a1" OR $GUID = "b2" OR $GUID = "c3"')

	def test_asking_for_nothing_asks_tally_nothing(self):
		with mock.patch.object(agent, "_voucher_collection") as call:
			self.assertEqual(agent.tally_voucher_details(make_config(), []), {})
		call.assert_not_called()


class TestRunScheduled(unittest.TestCase):
	def test_it_waits_for_each_time_runs_the_window_and_survives_a_failed_run(self):
		cfg = make_config("[schedule]\nrun_daily_at = 22:00\n[vouchers]\nfrom_days_back = 7\ntypes = Sales\n")
		now = {"t": DT(2026, 8, 20, 21, 59, 0)}

		def sleep(seconds):
			now["t"] += datetime.timedelta(seconds=seconds)

		calls = []

		def fake_send(cfg_, dry, since, limit, types):
			calls.append((now["t"].strftime("%d %H:%M"), since, types))
			if len(calls) == 1:
				raise urllib.error.URLError("Tally is not running")

		with mock.patch.object(agent, "send_vouchers", side_effect=fake_send), mock.patch.object(agent, "resolve_since", return_value="20260813"):
			agent.run_scheduled(cfg, sleep=sleep, clock=lambda: now["t"], max_runs=2)
		# the first run failed; the second was still made, a day later
		self.assertEqual(calls, [("20 22:00", "20260813", ["Sales"]), ("21 22:00", "20260813", ["Sales"])])

	def test_without_a_schedule_it_stops_with_a_message(self):
		with self.assertRaises(SystemExit):
			agent.run_scheduled(make_config())


# the shape of Pacific's Tally: the groups the import cares about sit UNDER Current Assets / Current Liabilities
GROUPS = {
	"Current Assets": "Primary",
	"Current Liabilities": "Primary",
	"Sundry Debtors": "Current Assets",
	"Sundry Debtors (Parties)": "Sundry Debtors",
	"Dealers North": "Sundry Debtors (Parties)",
	"Sundry Creditors": "Current Liabilities",
	"Bank Accounts": "Current Assets",
	"Cash-in-Hand": "Current Assets",
	"Duties & Taxes": "Current Liabilities",
	"TDS Account": "Duties & Taxes",
	"Indirect Expenses": "Primary",
	"Sales Accounts": "Primary",
}


class TestLedgerKind(unittest.TestCase):
	def kind(self, name, parent):
		return agent.ledger_kind(name, parent, GROUPS)

	def test_a_debtor_is_a_customer_even_though_sundry_debtors_is_not_a_top_level_group(self):
		self.assertEqual(self.kind("Krupa Tiles", "Sundry Debtors"), "customer")  # parent is Current Assets, not Primary
		self.assertEqual(self.kind("Krupa Tiles", "Dealers North"), "customer")  # three groups below Sundry Debtors

	def test_the_other_kinds_follow_their_top_level_group(self):
		self.assertEqual(self.kind("BEJ Ceramic", "Sundry Creditors"), "supplier")
		self.assertEqual(self.kind("HDFC Current", "Bank Accounts"), "bank")
		self.assertEqual(self.kind("Cash", "Cash-in-Hand"), "cash")
		self.assertEqual(self.kind("09% Output CGST", "Duties & Taxes"), "tax")
		self.assertEqual(self.kind("TDS on Freight", "TDS Account"), "tax")  # a group nested under Duties & Taxes
		self.assertEqual(self.kind("Old Spelling", "Duty & Taxes"), "tax")
		self.assertEqual(self.kind("Loading Charges", "Indirect Expenses"), "account")
		self.assertEqual(self.kind("Sales Local", "Sales Accounts"), "account")

	def test_round_off_is_its_own_kind_and_an_unknown_group_is_a_plain_account(self):
		self.assertEqual(self.kind("Round Off", "Indirect Expenses"), "roundoff")
		self.assertEqual(self.kind("Something", "A Group Nobody Listed"), "account")
		self.assertEqual(self.kind("Something", ""), "account")

	def test_a_loop_in_the_groups_does_not_hang(self):
		self.assertEqual(agent.ledger_kind("X", "A", {"A": "B", "B": "A"}), "account")
		self.assertEqual(agent.ledger_kind("Loose Asset", "Current Assets", GROUPS), "account")


class TestMastersCheck(unittest.TestCase):
	def xml(self, tag, rows):
		return "".join(f'<{tag} NAME="{n}" RESERVEDNAME=""><PARENT>{p}</PARENT></{tag}>' for n, p in rows)

	def test_names_and_parents_are_read_unescaped_with_tallys_primary_marker_cleaned(self):
		with mock.patch.object(agent, "_tally_export", return_value=self.xml("GROUP", [("Sundry Debtors", "&#4; Primary"), ("Dealers &amp; Co", "Sundry Debtors")])):
			got = agent._tally_names(make_config(), "Group", "GROUP")
		self.assertEqual(got, [("Sundry Debtors", "Primary"), ("Dealers & Co", "Sundry Debtors")])

	def test_a_tag_that_merely_starts_with_the_same_letters_is_not_a_master(self):
		xml = self.xml("LEDGER", [("Real Ledger", "Indirect Expenses")]) + '<LEDGERENTRIES NAME="not one"></LEDGERENTRIES>'
		with mock.patch.object(agent, "_tally_export", return_value=xml):
			self.assertEqual([n for n, _ in agent._tally_names(make_config(), "Ledger", "LEDGER")], ["Real Ledger"])

	def test_the_masters_are_assembled_with_a_kind_per_ledger_and_tallys_own_ledger_left_out(self):
		answers = {
			"Group": self.xml("GROUP", list(GROUPS.items())),
			"Ledger": self.xml("LEDGER", [("Krupa Tiles", "Dealers North"), ("HDFC Current", "Bank Accounts"), ("Profit &amp; Loss A/c", "")]),
			"StockItem": self.xml("STOCKITEM", [("Tile A", "Vitrified")]),
			"Godown": self.xml("GODOWN", [("Bay 1", "")]),
		}
		with mock.patch.object(agent, "_tally_export", side_effect=lambda cfg, kind, rid, static="", tdl="": next(v for k, v in answers.items() if f"<TYPE>{k}</TYPE>" in tdl)):
			masters = agent.tally_masters(make_config())
		self.assertEqual(masters["ledgers"], [{"name": "Krupa Tiles", "kind": "customer"}, {"name": "HDFC Current", "kind": "bank"}])
		self.assertEqual((masters["stock_items"], masters["godowns"]), (["Tile A"], ["Bay 1"]))

	def _run(self, result):
		import csv

		fd, path = tempfile.mkstemp(suffix=".csv")
		os.close(fd)
		masters = {"ledgers": [{"name": "x", "kind": "account"}], "stock_items": ["Tile A"], "godowns": ["Bay 1"]}
		with mock.patch.object(agent, "tally_masters", return_value=masters), mock.patch.object(agent, "erp_call", return_value=result):
			ok = agent.check_masters(make_config(), path)
		with open(path, encoding="utf-8-sig", newline="") as f:
			rows = list(csv.reader(f))
		os.remove(path)
		return ok, rows

	RESULT: ClassVar[dict] = {
		"company": {"name": "Pacific Inc", "abbr": "PI"},
		"setup": [{"check": "Import switched on", "ok": False, "detail": "off"}, {"check": "Fiscal Year", "ok": True, "detail": ""}],
		"counts": {"customers": {"inTally": 3, "missing": 1}, "suppliers": {"inTally": 0, "missing": 0}, "accounts": {"inTally": 1, "missing": 0}, "stockItems": {"inTally": 1, "missing": 0}, "godowns": {"inTally": 1, "missing": 0}},
		"missing": {"customers": ["New Dealer"], "suppliers": [], "accounts": [], "stockItems": [], "godowns": []},
		"missingTotal": {"customers": 1, "suppliers": 0, "accounts": 0, "stockItems": 0, "godowns": 0},
		"wrong": {"bank ledger whose account is not of type Bank": ["HDFC (HDFC - PI: no type)"]},
	}

	def test_findings_are_printed_and_written_to_a_csv_and_the_answer_is_not_ok(self):
		ok, rows = self._run(self.RESULT)
		self.assertFalse(ok)
		self.assertEqual(rows[0], ["What", "Name", "Problem"])
		self.assertIn(["Customers (debtor ledgers)", "New Dealer", "not in the ERP"], rows)
		self.assertIn(["Account", "HDFC (HDFC - PI: no type)", "bank ledger whose account is not of type Bank"], rows)
		self.assertIn(["Setting", "Import switched on", "off"], rows)
		self.assertEqual(len(rows), 4)  # header, the customer, the wrong account, the failed setting

	def test_when_everything_matches_it_says_so_and_the_csv_has_only_its_header(self):
		clean = {**self.RESULT, "setup": [{"check": "x", "ok": True, "detail": ""}], "missing": {k: [] for k in self.RESULT["missing"]}, "missingTotal": {k: 0 for k in self.RESULT["missing"]}, "wrong": {}}
		ok, rows = self._run(clean)
		self.assertTrue(ok)
		self.assertEqual(rows, [["What", "Name", "Problem"]])


def _settings(**over):
	base = {
		"importEnabled": True,
		"import": {"daysBack": 7, "types": ["Sales", "Contra"], "schedule": {"run_daily_at": "22:00"}, "runRequestedOn": None},
		"pushEnabled": False,
		"pushTypes": [],
		"pushRunRequestedOn": None,
	}
	for k, v in over.items():
		if k == "import":
			base["import"] = {**base["import"], **v}
		else:
			base[k] = v
	return base


class TestErpRetry(unittest.TestCase):
	"""A worker that answers 403 "not whitelisted" must not stop a sync: the call never ran, so ask again."""

	def _http_error(self, code):
		return urllib.error.HTTPError("http://erp/x", code, "err", {}, None)

	def test_a_403_is_retried_until_a_healthy_worker_answers(self):
		answers = [self._http_error(403), self._http_error(403), {"ok": 1}]

		def once(*a, **k):
			r = answers.pop(0)
			if isinstance(r, Exception):
				raise r
			return r

		with mock.patch.object(agent, "_erp_call_once", side_effect=once) as call, mock.patch.object(agent.time, "sleep") as sleep:
			self.assertEqual(agent.erp_call(None, "m"), {"ok": 1})
		self.assertEqual(call.call_count, 3)
		self.assertEqual(sleep.call_count, 2)

	def test_a_403_that_never_clears_is_raised_after_the_last_try(self):
		with mock.patch.object(agent, "_erp_call_once", side_effect=self._http_error(403)) as call, mock.patch.object(agent.time, "sleep"):
			with self.assertRaises(urllib.error.HTTPError):
				agent.erp_call(None, "m")
		self.assertEqual(call.call_count, agent.ERP_RETRIES)

	def test_a_401_is_not_retried(self):
		with mock.patch.object(agent, "_erp_call_once", side_effect=self._http_error(401)) as call, mock.patch.object(agent.time, "sleep") as sleep:
			with self.assertRaises(urllib.error.HTTPError):
				agent.erp_call(None, "m")
		self.assertEqual(call.call_count, 1)
		sleep.assert_not_called()

	def test_the_hint_no_longer_blames_the_key_for_a_403(self):
		self.assertIn("worker", agent.auth_hint(403))
		self.assertIn("typos", agent.auth_hint(401))
		self.assertEqual(agent.auth_hint(500), "")


class TestService(unittest.TestCase):
	NOW = DT(2026, 8, 20, 21, 0, 0)

	def tick(self, settings, state=None, now=None, sent=None):
		"""One look at the settings with every outside call faked; returns what was done."""
		state = {} if state is None else state
		cfg = make_config()
		with (
			mock.patch.object(agent, "fetch_settings", return_value=settings),
			mock.patch.object(agent, "sync_once", return_value=sent or {"sent": 0, "failed": 0, "waiting": False}) as push,
			mock.patch.object(agent, "send_vouchers", return_value="7 draft(s) made") as pull,
			mock.patch.object(agent, "report_run") as report,
			mock.patch.object(agent, "report_progress"),
		):
			agent.service_tick(cfg, state, clock=lambda: now or self.NOW)
		return push, pull, report, state

	def test_when_the_erp_cannot_be_reached_nothing_happens(self):
		push, pull, report, _ = self.tick(None)
		for call in (push, pull, report):
			call.assert_not_called()

	def test_sending_on_makes_a_pass_and_reports_only_when_something_was_sent(self):
		push, _, report, _ = self.tick(_settings(pushEnabled=True, pushTypes=["Sales Invoice"]))
		push.assert_called_once()
		report.assert_not_called()  # nothing queued, nobody asked: no chatter
		_, _, report, _ = self.tick(_settings(pushEnabled=True, pushTypes=["Sales Invoice"]), sent={"sent": 3, "failed": 1, "waiting": False})
		report.assert_called_once_with(mock.ANY, "push", "3 sent to Tally, 1 failed")

	def test_sync_now_is_answered_even_when_nothing_was_queued(self):
		_, _, report, _ = self.tick(_settings(pushEnabled=True, pushTypes=["Sales Invoice"], pushRunRequestedOn="2026-08-20 20:59:00"))
		report.assert_called_once_with(mock.ANY, "push", "0 sent to Tally, 0 failed")

	def test_sending_off_sends_nothing_but_still_answers_a_sync_now(self):
		push, _, report, _ = self.tick(_settings(pushEnabled=False, pushRunRequestedOn="2026-08-20 20:59:00"))
		push.assert_not_called()
		report.assert_any_call(mock.ANY, "push", "ERP to Tally is switched off, so nothing was sent.")

	def test_sending_on_but_no_type_ticked_sends_nothing(self):
		push, _, _, _ = self.tick(_settings(pushEnabled=True, pushTypes=[]))
		push.assert_not_called()

	def test_a_tally_that_is_closed_is_reported_and_retried(self):
		_, _, report, _ = self.tick(_settings(pushEnabled=True, pushTypes=["Sales Invoice"]), sent={"sent": 0, "failed": 0, "waiting": True}, now=self.NOW)
		report.assert_not_called()  # nothing sent, nobody asked: it just tries again next look

	def test_a_fixed_window_from_the_settings_wins_over_the_days_back(self):
		settings = _settings(**{"import": {"fromDate": "2026-08-01", "toDate": "2026-08-15", "runRequestedOn": "2026-08-20 20:59:00"}})
		_, pull, _, _ = self.tick(settings, now=DT(2026, 8, 20, 21, 0))
		pull.assert_called_once_with(mock.ANY, False, "20260801", None, ["Sales", "Contra"], progress=mock.ANY, until="20260815")

	def test_a_from_date_alone_has_no_end_and_only_daysBack_is_the_old_behaviour(self):
		settings = _settings(**{"import": {"fromDate": "2026-08-01", "runRequestedOn": "2026-08-20 20:59:00"}})
		_, pull, _, _ = self.tick(settings, now=DT(2026, 8, 20, 21, 0))
		pull.assert_called_once_with(mock.ANY, False, "20260801", None, ["Sales", "Contra"], progress=mock.ANY)

	def test_the_import_waits_for_its_time_then_runs_the_window_of_the_ticked_types(self):
		state = {}
		_, pull, report, state = self.tick(_settings(), state, now=DT(2026, 8, 20, 21, 0))
		pull.assert_not_called()  # 22:00 is still an hour away
		self.assertEqual(state["next_import"], DT(2026, 8, 20, 22, 0))
		with mock.patch.object(agent.datetime, "date", wraps=datetime.date) as d:
			d.today.return_value = datetime.date(2026, 8, 20)
			_, pull, report, state = self.tick(_settings(), state, now=DT(2026, 8, 20, 22, 0, 5))
		pull.assert_called_once_with(mock.ANY, False, "20260813", None, ["Sales", "Contra"], progress=mock.ANY)
		report.assert_called_once_with(mock.ANY, "import", "7 draft(s) made")
		self.assertEqual(state["next_import"], DT(2026, 8, 21, 22, 0))  # and the next one is tomorrow

	def test_run_now_pulls_at_once_even_before_its_time(self):
		_, pull, report, _ = self.tick(_settings(**{"import": {"runRequestedOn": "2026-08-20 20:59:00"}}), now=DT(2026, 8, 20, 9, 0))
		pull.assert_called_once()
		report.assert_called_once_with(mock.ANY, "import", "7 draft(s) made")

	def test_pulling_switched_off_does_nothing_and_answers_a_run_now(self):
		_, pull, report, _ = self.tick(_settings(importEnabled=False, **{"import": {"runRequestedOn": "2026-08-20 20:59:00"}}))
		pull.assert_not_called()
		report.assert_called_once_with(mock.ANY, "import", "Tally to ERP is switched off, so nothing was pulled.")

	def test_no_voucher_type_ticked_pulls_nothing_and_says_so(self):
		_, pull, report, _ = self.tick(_settings(**{"import": {"types": [], "runRequestedOn": "x"}}))
		pull.assert_not_called()
		report.assert_called_once_with(mock.ANY, "import", "No voucher types are ticked, so nothing was pulled.")

	def test_a_changed_timetable_is_picked_up(self):
		_, _, _, state = self.tick(_settings(), now=self.NOW)
		self.assertEqual(state["next_import"], DT(2026, 8, 20, 22, 0))
		_, _, _, state = self.tick(_settings(**{"import": {"schedule": {"run_daily_at": "21:30"}}}), state, now=self.NOW)
		self.assertEqual(state["next_import"], DT(2026, 8, 20, 21, 30))

	def test_a_failed_pull_is_reported_and_the_next_one_is_still_planned(self):
		cfg = make_config()
		state = {}
		with (
			mock.patch.object(agent, "fetch_settings", return_value=_settings(**{"import": {"runRequestedOn": "x"}})),
			mock.patch.object(agent, "sync_once"),
			mock.patch.object(agent, "send_vouchers", side_effect=urllib.error.URLError("Tally is not running")),
			mock.patch.object(agent, "report_run") as report,
			mock.patch.object(agent, "report_progress"),
		):
			agent.service_tick(cfg, state, clock=lambda: self.NOW)
		self.assertIn("Could not reach Tally or the ERP", report.call_args.args[2])
		self.assertEqual(state["next_import"], DT(2026, 8, 20, 22, 0))


class TestFetchSettings(unittest.TestCase):
	def test_it_asks_with_its_version_and_returns_the_answer(self):
		with mock.patch.object(agent, "erp_call", return_value={"importEnabled": True}) as call:
			self.assertEqual(agent.fetch_settings(make_config()), {"importEnabled": True})
		self.assertEqual(call.call_args.args[1], "dms_erp.warehouse.tally_settings.get_agent_settings")
		self.assertEqual(call.call_args.kwargs["data"], {"agent_version": agent.AGENT_VERSION})

	def test_an_unreachable_erp_or_one_without_the_settings_gives_none_not_a_crash(self):
		err = urllib.error.HTTPError("http://erp", 417, "no such method", {}, None)
		for failure in (err, urllib.error.URLError("down"), OSError("reset")):
			with mock.patch.object(agent, "erp_call", side_effect=failure):
				self.assertIsNone(agent.fetch_settings(make_config()))


class TestScheduledRunAndAnOutage(unittest.TestCase):
	"""At 22:00 daily: whatever stops that run, it is not made up later; the next day's 22:00 does the work."""

	def look(self, state, moment, pull=None, settings="default", run_now=None):
		cfg = make_config()
		if settings == "default":
			settings = _settings(**({"import": {"runRequestedOn": run_now}} if run_now else {}))
		pull = pull or mock.Mock(return_value="7 draft(s) made")
		with (
			mock.patch.object(agent, "fetch_settings", return_value=settings),
			mock.patch.object(agent, "send_vouchers", pull),
			mock.patch.object(agent, "report_progress"),
			mock.patch.object(agent, "report_run") as report,
		):
			agent.service_tick(cfg, state, lambda: moment)
		return pull, report

	def test_it_runs_at_the_planned_time_once(self):
		state = {}
		self.look(state, DT(2026, 8, 20, 21, 0))
		early, _ = self.look(state, DT(2026, 8, 20, 21, 59))
		on_time, _ = self.look(state, DT(2026, 8, 20, 22, 0, 30))
		again, _ = self.look(state, DT(2026, 8, 20, 22, 1, 30))
		self.assertEqual((early.call_count, on_time.call_count, again.call_count), (0, 1, 0))
		self.assertEqual(state["next_import"], DT(2026, 8, 21, 22, 0))

	def test_tally_closed_at_the_planned_time_is_not_retried_when_it_opens(self):
		state = {}
		self.look(state, DT(2026, 8, 20, 21, 0))
		closed = mock.Mock(side_effect=agent.urllib.error.URLError("connection refused"))
		failed, report = self.look(state, DT(2026, 8, 20, 22, 0, 30), pull=closed)
		self.assertEqual(failed.call_count, 1)
		self.assertIn("Could not reach Tally", report.call_args.args[2])
		for later in (DT(2026, 8, 20, 22, 5), DT(2026, 8, 21, 9, 0), DT(2026, 8, 21, 21, 59)):
			open_again, _ = self.look(state, later)
			self.assertEqual(open_again.call_count, 0, later)
		next_day, _ = self.look(state, DT(2026, 8, 21, 22, 0, 20))
		self.assertEqual(next_day.call_count, 1)

	def test_a_pc_asleep_through_the_planned_time_does_not_run_on_waking(self):
		state = {}
		self.look(state, DT(2026, 8, 20, 21, 0))
		on_waking, _ = self.look(state, DT(2026, 8, 21, 8, 30))
		self.assertEqual(on_waking.call_count, 0)
		self.assertEqual(state["next_import"], DT(2026, 8, 21, 22, 0))
		tonight, _ = self.look(state, DT(2026, 8, 21, 22, 0, 10))
		self.assertEqual(tonight.call_count, 1)

	def test_the_erp_unreachable_at_the_planned_time_does_not_run_when_it_returns(self):
		state = {}
		self.look(state, DT(2026, 8, 20, 21, 0))
		self.look(state, DT(2026, 8, 20, 22, 0, 30), settings=None)  # no internet
		back, _ = self.look(state, DT(2026, 8, 20, 23, 10))
		self.assertEqual(back.call_count, 0)
		self.assertEqual(state["next_import"], DT(2026, 8, 21, 22, 0))

	def test_a_few_minutes_late_still_runs(self):
		state = {}
		self.look(state, DT(2026, 8, 20, 21, 0))
		late, _ = self.look(state, DT(2026, 8, 20, 22, 8))
		self.assertEqual(late.call_count, 1)

	def test_an_agent_started_after_the_planned_time_waits_for_the_next(self):
		state = {}
		started, _ = self.look(state, DT(2026, 8, 20, 22, 30))
		self.assertEqual((started.call_count, state["next_import"]), (0, DT(2026, 8, 21, 22, 0)))

	def test_run_now_still_runs_whenever_the_agent_sees_it(self):
		state = {}
		self.look(state, DT(2026, 8, 20, 21, 0))
		pressed, _ = self.look(state, DT(2026, 8, 21, 8, 30), run_now="2026-08-21 08:00:00")
		self.assertEqual(pressed.call_count, 1)


class TestPullMasters(unittest.TestCase):
	LEDGERS = """<LEDGER NAME="Dealer A" RESERVEDNAME=""><ADDRESS.LIST TYPE="String"><ADDRESS TYPE="String">old road</ADDRESS></ADDRESS.LIST>
<PARENT TYPE="String">Sundry Debtors (Direct)</PARENT><PARTYGSTIN TYPE="String">29AAGFA8283P1ZM</PARTYGSTIN>
<LEDMAILINGDETAILS.LIST><ADDRESS.LIST TYPE="String"><ADDRESS>12 Main Road</ADDRESS><ADDRESS>Bangalore</ADDRESS></ADDRESS.LIST>
<PINCODE TYPE="String">560010</PINCODE><STATE TYPE="String">Karnataka</STATE><COUNTRY TYPE="String">India</COUNTRY></LEDMAILINGDETAILS.LIST></LEDGER>"""

	def run_pull(self, kinds, missing, dry_run=False):
		calls = []

		def erp(cfg, method, http="GET", data=None):
			import json

			if method.endswith("check_tally_masters"):
				return {"missing": missing}
			calls.append({k: json.loads(v) for k, v in data.items()})
			kind = next(iter(data))
			return {"created": {kind: [r["name"] for r in json.loads(data[kind])]}, "skipped": [], "notes": []}

		tree = [("Main", "Primary"), ("Bay 1", "Main")]
		with (
			mock.patch.object(agent, "erp_call", side_effect=erp),
			mock.patch.object(agent, "tally_masters", return_value={"ledgers": [], "stock_items": [], "godowns": []}),
			mock.patch.object(agent, "_tally_export", return_value=self.LEDGERS),
			mock.patch.object(agent, "_tally_names", return_value=tree),
			mock.patch.object(agent, "tally_item_details", return_value=[{"name": "Tile 1", "unit": "Box"}, {"name": "Tile 2", "unit": "Box"}]),
		):
			summary = agent.pull_masters(make_config(), kinds, dry_run)
		return summary, calls

	def test_only_the_missing_of_the_chosen_kinds_are_sent(self):
		summary, calls = self.run_pull(["customers", "items"], {"customers": ["Dealer A"], "stockItems": ["Tile 2"], "godowns": ["Bay 1"]})
		self.assertEqual([next(iter(c)) for c in calls], ["items", "customers"])  # no godowns: not chosen
		self.assertEqual([r["name"] for r in calls[0]["items"]], ["Tile 2"])
		dealer = calls[1]["customers"][0]
		self.assertEqual(
			(dealer["group"], dealer["address"], dealer["pincode"], dealer["state"], dealer["gstin"]),
			("Sundry Debtors (Direct)", ["12 Main Road", "Bangalore"], "560010", "Karnataka", "29AAGFA8283P1ZM"),
		)
		self.assertIn("Masters created: 1 items, 1 customers", summary)

	def test_accounts_carry_their_own_tally_group_and_kind(self):
		ledgers = [("Binder Clip", "Indirect Expenses"), ("09% Input CGST", "Duties & Taxes")]
		calls = []

		def erp(cfg, method, http="GET", data=None):
			import json

			if method.endswith("check_tally_masters"):
				return {"missing": {"accounts": ["09% Input CGST", "Binder Clip"]}}
			calls.append({k: json.loads(v) for k, v in data.items()})
			return {"created": {}, "skipped": [], "notes": []}

		masters = {"ledgers": [{"name": "Binder Clip", "kind": "account"}, {"name": "09% Input CGST", "kind": "tax"}], "stock_items": [], "godowns": []}
		with (
			mock.patch.object(agent, "erp_call", side_effect=erp),
			mock.patch.object(agent, "tally_masters", return_value=masters),
			mock.patch.object(agent, "_tally_names", return_value=ledgers),
		):
			agent.pull_masters(make_config(), ["accounts"])
		self.assertEqual(
			calls,
			[{"accounts": [{"name": "09% Input CGST", "group": "Duties & Taxes", "kind": "tax"}, {"name": "Binder Clip", "group": "Indirect Expenses", "kind": "account"}]}],
		)

	def test_accounts_go_ten_at_a_time(self):
		names = [f"L{i:02d}" for i in range(25)]
		sizes = []

		def erp(cfg, method, http="GET", data=None):
			import json

			if method.endswith("check_tally_masters"):
				return {"missing": {"accounts": names}}
			sizes.append(len(json.loads(data["accounts"])))
			return {"created": {}, "skipped": [], "notes": []}

		with (
			mock.patch.object(agent, "erp_call", side_effect=erp),
			mock.patch.object(agent, "tally_masters", return_value={"ledgers": [], "stock_items": [], "godowns": []}),
			mock.patch.object(agent, "_tally_names", return_value=[(n, "Indirect Expenses") for n in names]),
		):
			agent.pull_masters(make_config(), ["accounts"])
		self.assertEqual(sizes, [10, 10, 5])

	def test_godowns_carry_their_parent(self):
		_, calls = self.run_pull(["godowns"], {"godowns": ["Main", "Bay 1"]})
		self.assertEqual(calls[0]["godowns"], [{"name": "Main", "parent": "Primary", "has_children": True}, {"name": "Bay 1", "parent": "Main", "has_children": False}])

	def test_a_dry_run_sends_nothing(self):
		summary, calls = self.run_pull(["items"], {"stockItems": ["Tile 1"]}, dry_run=True)
		self.assertEqual(calls, [])
		self.assertIn("Dry run", summary)


class TestRunService(unittest.TestCase):
	def test_it_looks_at_the_erp_every_interval_and_survives_a_failing_look(self):
		cfg = make_config("[agent]\ninterval_seconds = 45\n")
		naps, calls = [], []

		def tick(cfg_, state, clock):
			calls.append(1)
			if len(calls) == 1:
				raise RuntimeError("boom")

		with mock.patch.object(agent, "service_tick", side_effect=tick):
			agent.run_service(cfg, sleep=naps.append, max_ticks=3)
		self.assertEqual((len(calls), naps), (3, [45, 45]))  # the first look failed; the other two still happened


class TestProgressReporting(unittest.TestCase):
	def test_a_pull_says_each_step_with_a_progress_count(self):
		cfg = make_config("[vouchers]\nread_batch = 2\n")
		index = [{"guid": f"g{i}", "type": "Sales", "number": f"S{i}", "date": f"202608{10 + i}", "cancelled": False, "optional": False} for i in range(1, 6)]
		said = []

		def erp(cfg_, method, http="GET", data=None):
			import json

			if method.endswith("filter_new_tally_vouchers"):
				return json.loads(data["guids"])
			batch = json.loads(data["vouchers"])
			unplaced = [{"type": "Sales", "voucher": batch[0]["number"], "reason": "Customer not in the ERP: X"}] if batch[0]["number"] == "S3" else []
			return {"created": [{"voucher": v["number"]} for v in batch if not unplaced], "alreadyInErp": 0, "unplaced": unplaced, "ignored": {}, "newItems": [], "newBatches": []}

		with (
			mock.patch.object(agent, "tally_voucher_index", return_value=index),
			mock.patch.object(agent, "tally_voucher_details", side_effect=lambda cfg_, guids: {g: {"guid": g, "type": "Sales", "number": g.replace("g", "S"), "rows": []} for g in guids}),
			mock.patch.object(agent, "erp_call", side_effect=erp),
			mock.patch.object(agent, "tally_items", return_value={}),
		):
			agent.send_vouchers(cfg, since="20260801", types=["Sales"], progress=lambda m, done=None, total=None: said.append((m, done, total)))
		text = [m for m, _d, _t in said]
		self.assertTrue(text[0].startswith("Reading the voucher list from Tally (dated 20260801 or later)"))
		self.assertIn("Tally has 5 voucher(s) in the window: 5 of the chosen types, 0 cancelled or optional left alone.", text)
		self.assertIn("5 of them are not in the ERP yet.", text)
		self.assertIn(("Reading vouchers 1 to 2 of 5 from Tally...", 0, 5), said)
		self.assertIn(("Reading vouchers 3 to 4 of 5 from Tally...", 2, 5), said)
		self.assertTrue(any(m.startswith("Sent 2: 2 draft(s) made") and d == 2 and t == 5 for m, d, t in said))
		self.assertIn("  not placed: Sales S3 -- Customer not in the ERP: X", text)  # the reason is shown as it happens

	def test_sending_to_tally_says_what_it_sends_and_how_each_went(self):
		said = []
		pending = [
			{"doctype": "Delivery Note", "name": "DN-1", "voucher_xml": "<V/>", "date": "20261102", "voucher_type": "Delivery Note", "reference": "DN-1"},
			{"doctype": "Sales Invoice", "name": "SINV-2", "voucher_xml": "<V/>", "date": "20261102", "voucher_type": "Sales", "reference": "SINV-2"},
		]
		results = iter([(True, None), (False, "Ledger 'X' does not exist!")])
		with (
			mock.patch.object(agent, "erp_call", side_effect=lambda cfg, method, http="GET", data=None: pending if "get_pending" in method else {}),
			mock.patch.object(agent, "tally_find_voucher", side_effect=[None, ("1", "20261102"), None]),
			mock.patch.object(agent, "tally_create_voucher", side_effect=lambda cfg, xml: next(results)),
		):
			done = agent.sync_once(make_config(), progress=lambda m, done=None, total=None: said.append(m))
		self.assertEqual((done["sent"], done["failed"]), (1, 1))
		self.assertEqual(said, ["Sending Delivery Note DN-1 to Tally...", "  DN-1: created in Tally as 1", "Sending Sales Invoice SINV-2 to Tally...", "  SINV-2: FAILED -- Ledger 'X' does not exist!"])

	def test_progress_is_optional_and_a_failure_to_report_never_stops_the_work(self):
		with mock.patch.object(agent, "erp_call", side_effect=OSError("ERP down")):
			agent.report_progress(make_config(), "import", "anything")  # swallowed
		with mock.patch.object(agent, "erp_call", return_value=[]):
			self.assertEqual(agent.sync_once(make_config()), {"sent": 0, "failed": 0, "waiting": False})

	def test_a_service_pull_opens_the_live_log_before_it_starts_work(self):
		cfg = make_config()
		settings = _settings(**{"import": {"runRequestedOn": "x"}})
		with (
			mock.patch.object(agent, "fetch_settings", return_value=settings),
			mock.patch.object(agent, "sync_once"),
			mock.patch.object(agent, "send_vouchers", return_value="done") as pull,
			mock.patch.object(agent, "report_run"),
			mock.patch.object(agent, "report_progress") as progress,
		):
			agent.service_tick(cfg, {}, clock=lambda: DT(2026, 8, 20, 21, 0))
		self.assertTrue(progress.call_args_list[0].kwargs["start"])
		self.assertIn("Run started on the Tally PC", progress.call_args_list[0].args[2])
		self.assertTrue(callable(pull.call_args.kwargs["progress"]))


class NewItemRowsTests(unittest.TestCase):
	def details(self):
		return [
			{"name": "Tile A 02 Pcs", "group": "Series One", "guid": "g-a", "unit": "Box of 2 peices", "hsn": "69072100", "igst": "18"},
			{"name": "Spacers 100", "group": "Primary", "guid": "g-s", "unit": "Pack of 100 peices", "hsn": "39253000", "igst": "18"},
			{"name": "Slab B", "group": "Slabs", "guid": "g-b", "unit": "Slabs", "hsn": "6907", "igst": ""},
			{"name": "Already Here", "group": "Series One", "guid": "g-h", "unit": "Box of 2 peices", "hsn": "69072100", "igst": "18"},
		]

	def test_only_the_missing_items_are_written_in_the_migrated_shape(self):
		rows = agent.new_item_rows(self.details(), {"tile a 02 pcs", "Spacers 100", "Slab B"})
		by = {r["item_code"]: r for r in rows if r.get("item_code")}
		self.assertEqual(sorted(by), ["Slab B", "Spacers 100", "Tile A 02 Pcs"])
		a = by["Tile A 02 Pcs"]
		self.assertEqual((a["stock_uom"], a["item_group"], a["tally_guid"], a["custom_pieces_per_box"], a["has_batch_no"]), ("Box", "Series One", "g-a", 2, 1))
		self.assertEqual((a["uoms.uom"], a["uoms.conversion_factor"]), ("peices", 0.5))

	def test_a_pack_is_one_box_with_its_own_unit_row_and_a_primary_group_is_the_root_group(self):
		rows = agent.new_item_rows(self.details(), {"Spacers 100"})
		self.assertEqual([(r.get("uoms.uom"), r.get("uoms.conversion_factor")) for r in rows], [("peices", 0.01), ("Pack", 1)])
		self.assertEqual((rows[0]["stock_uom"], rows[0]["item_group"]), ("Box", "All Item Groups"))
		self.assertFalse(rows[1].get("item_code"))  # the second unit sits on a row of its own

	def test_an_item_without_a_six_or_eight_digit_hsn_is_purchase_only(self):
		row = agent.new_item_rows(self.details(), {"Slab B"})[0]
		self.assertEqual((row["stock_uom"], row["is_sales_item"], row["gst_hsn_code"], row["tally_hsn_code"]), ("Slabs", 0, "", "6907"))


if __name__ == "__main__":
	unittest.main()
