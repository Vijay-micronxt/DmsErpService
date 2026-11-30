import re
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, nowdate

from dms_erp.sales import tally_sync as T
from dms_erp.warehouse import tally_push as P
from dms_erp.warehouse import tally_settings as S
from dms_erp.warehouse.test_tally_settings import _reset, _save, _tick


class _Doc:
	"""Enough of a document for the hooks and builders: values, .get(), .set(), and the copy loaded before saving."""

	def __init__(self, **kw):
		self.__dict__.update({"doctype": "Delivery Note", "name": "DN-TPUSH-1", "docstatus": 1, "posting_date": nowdate(), "sync_to_tally": 0, "is_return": 0, "tally_voucher_no": None, "tally_guid": None, "tally_sync_status": None, **kw})

	def get(self, key, default=None):
		return self.__dict__.get(key, default)

	def set(self, key, value):
		self.__dict__[key] = value

	def get_doc_before_save(self):
		return None


def _delivery_note(**kw):
	row = frappe._dict(idx=1, item_code="ITEM-A", warehouse="Bay D6 - PI", stock_uom="Box", stock_qty=2.0, qty=2.0, base_net_amount=1000.0)
	values = {
		"name": "DN-TPUSH-1",
		"company": "Pacific Inc",
		"customer": "CUST-1",
		"posting_date": "2026-10-19",
		"items": [row],
		"taxes": [frappe._dict(account_head="09% Output CGST - PI", base_tax_amount_after_discount_amount=90.0), frappe._dict(account_head="09% Output SGST - PI", base_tax_amount_after_discount_amount=90.0)],
		"base_rounding_adjustment": 0.0,
		"base_rounded_total": 1180.0,
		"base_grand_total": 1180.0,
	}
	values.update(kw)
	return _Doc(**values)


def _build(doc, builder, tracking_rows=None):
	cached = {
		("Company", "Pacific Inc", "abbr"): "PI",
		("Company", "Pacific Inc", "round_off_account"): "Round Off - PI",
		("Customer", "CUST-1", "customer_name"): "Khus Online Solutions Private Limited",
		("Warehouse", "Bay D6 - PI", "warehouse_name"): "No.256/7 - Bay D6",
		("Item", "ITEM-A", "has_batch_no"): 1,
	}
	with (
		patch.object(frappe, "get_cached_value", side_effect=lambda dt, dn, f: cached.get((dt, dn, f))),
		patch.object(T, "piece_unit", return_value=None),
		patch.object(T, "tally_batch_name", side_effect=lambda b, i: b),
		patch.object(T, "_row_allocations", return_value=[("Bay D6 - PI", "B-1", 1.0), ("Bay D6 - PI", "B-2", 1.0)]),
		patch.object(P, "default_income_account", return_value="18% GST Local Credit Sales - PI"),
	):
		return builder(doc)


class TestDeliveryNoteXml(FrappeTestCase):
	def test_it_is_a_sales_shaped_voucher_marked_not_an_invoice_with_a_tracking_number_on_every_batch(self):
		xml = _build(_delivery_note(), P.build_delivery_note_xml)
		self.assertIn('VCHTYPE="Delivery Note"', xml)
		self.assertIn("<ISINVOICE>No</ISINVOICE>", xml)
		self.assertIn("<VOUCHERNUMBER>DN-TPUSH-1</VOUCHERNUMBER><REFERENCE>DN-TPUSH-1</REFERENCE>", xml)
		self.assertEqual(xml.count("<TRACKINGNUMBER>DN-TPUSH-1</TRACKINGNUMBER>"), 2)  # one per batch, none on a line
		self.assertIn("<LEDGERNAME>18% GST Local Credit Sales</LEDGERNAME>", xml)  # the migration's ledger name, suffix removed
		self.assertIn("<NARRATION>ERP Delivery Note DN-TPUSH-1</NARRATION>", xml)

	def test_it_balances_the_way_tally_checks_the_party_debit_equals_items_plus_taxes(self):
		xml = _build(_delivery_note(), P.build_delivery_note_xml)
		entries = re.findall(r"<LEDGERENTRIES.LIST><LEDGERNAME>(.*?)</LEDGERNAME>.*?<AMOUNT>(-?[\d.]+)</AMOUNT>", xml)
		items = re.findall(r"<ACCOUNTINGALLOCATIONS.LIST><LEDGERNAME>.*?</LEDGERNAME>.*?<AMOUNT>(-?[\d.]+)</AMOUNT>", xml)
		self.assertEqual(round(sum(float(a) for _n, a in entries) + sum(float(a) for a in items), 2), 0.0)
		self.assertEqual(entries[0], ("Khus Online Solutions Private Limited", "-1180.00"))

	def test_a_voucher_type_can_be_set_for_a_company_that_names_it_differently(self):
		with patch.dict(frappe.local.conf, {"dms_erp_tally_delivery_voucher_type": "Dispatch Note"}):
			xml = _build(_delivery_note(), P.build_delivery_note_xml)
		self.assertIn('VCHTYPE="Dispatch Note"', xml)

	def test_a_line_with_no_income_account_anywhere_is_refused_not_guessed(self):
		doc = _delivery_note()
		with patch.object(P, "default_income_account", return_value=None), self.assertRaises(T.TallyMappingError):
			cached = {("Company", "Pacific Inc", "abbr"): "PI", ("Item", "ITEM-A", "has_batch_no"): 1, ("Customer", "CUST-1", "customer_name"): "X"}
			with (
				patch.object(frappe, "get_cached_value", side_effect=lambda dt, dn, f: cached.get((dt, dn, f))),
				patch.object(T, "piece_unit", return_value=None),
				patch.object(T, "_row_allocations", return_value=[("Bay D6 - PI", "B-1", 2.0)]),
			):
				P.build_delivery_note_xml(doc)

	def test_the_income_account_comes_from_the_item_then_its_group_then_the_company(self):
		found = {("Item Default", "ITEM-A"): "Item Sales - PI", ("Item Group Default", "Group-1"): "Group Sales - PI"}

		def get_value(doctype, filters, field):
			return found.get((doctype, filters["parent"]))

		with patch.object(frappe.db, "get_value", side_effect=get_value), patch.object(frappe, "get_cached_value", side_effect=lambda dt, dn, f: "Group-1" if f == "item_group" else "Company Sales - PI"):
			self.assertEqual(P.default_income_account("ITEM-A", "Pacific Inc"), "Item Sales - PI")
			del found[("Item Default", "ITEM-A")]
			self.assertEqual(P.default_income_account("ITEM-A", "Pacific Inc"), "Group Sales - PI")
			del found[("Item Group Default", "Group-1")]
			self.assertEqual(P.default_income_account("ITEM-A", "Pacific Inc"), "Company Sales - PI")


class TestInvoiceBuiltFromANote(FrappeTestCase):
	"""In Pacific's Tally the note moves the stock; the invoice raised against it names it and moves nothing."""

	def _row(self, dn_detail="DNI-1"):
		return frappe._dict(dn_detail=dn_detail)

	def _tracking(self, note, parent="DN-1", meta_fields=("tally_voucher_no", "tally_sync_status")):
		meta = frappe._dict(has_field=lambda f: f in meta_fields)
		with (
			patch.object(frappe, "get_meta", return_value=meta),
			patch.object(frappe.db, "get_value", side_effect=lambda doctype, *a, **k: parent if doctype == "Delivery Note Item" else frappe._dict(note)),
		):
			return T.dn_tracking(self._row())

	def test_a_line_not_billed_from_a_note_lets_the_sale_move_the_stock(self):
		self.assertIsNone(T.dn_tracking(frappe._dict(dn_detail=None)))

	def test_a_note_that_came_from_tally_is_named_by_its_own_voucher_number(self):
		self.assertEqual(self._tracking({"tally_voucher_no": "4394/26-27"}), "4394/26-27")

	def test_a_note_this_erp_sent_is_named_by_its_erp_name(self):
		self.assertEqual(self._tracking({"tally_sync_status": "Synced"}, parent="DN-26-00007"), "DN-26-00007")

	def test_a_note_still_on_its_way_or_failed_makes_the_invoice_wait(self):
		for status in ("Pending", "Failed"):
			with self.assertRaises(T.TallyWaiting):
				self._tracking({"tally_sync_status": status})

	def test_a_note_that_never_went_to_tally_leaves_the_sale_moving_the_stock_as_before(self):
		for note in ({}, {"tally_sync_status": "Skipped"}, {"tally_sync_status": None}):
			self.assertIsNone(self._tracking(note))

	def test_a_site_whose_notes_have_no_sync_fields_is_not_affected(self):
		self.assertIsNone(self._tracking({}, meta_fields=()))

	def test_an_invoice_line_carries_the_tracking_number_on_its_batches(self):
		doc = _delivery_note(name="SINV-TPUSH-1", customer="CUST-1")
		doc.items[0].income_account = "18% GST Local Credit Sales - PI"
		with patch.object(T, "dn_tracking", return_value="DN-26-00007"):
			xml = _build(doc, T.build_voucher_xml)
		self.assertEqual(xml.count("<TRACKINGNUMBER>DN-26-00007</TRACKINGNUMBER>"), 2)
		self.assertIn("<ISINVOICE>Yes</ISINVOICE>", xml)

	def test_an_invoice_is_an_open_bill_on_the_dealer_named_after_the_erp_invoice_and_a_note_is_not(self):
		# Pacific's own sales vouchers carry a "New Ref" bill on the dealer's line; without it a receipt typed in Tally
		# against the invoice becomes an advance. A delivery note is not an invoice and has none.
		doc = _delivery_note(name="SINV-BILL-1", customer="CUST-1")
		doc.items[0].income_account = "18% GST Local Credit Sales - PI"
		with patch.object(T, "dn_tracking", return_value=None):
			invoice = _build(doc, T.build_voucher_xml)
		self.assertIn("<BILLALLOCATIONS.LIST><NAME>SINV-BILL-1</NAME><BILLTYPE>New Ref</BILLTYPE><AMOUNT>-1180.00</AMOUNT></BILLALLOCATIONS.LIST>", invoice)
		self.assertNotIn("<BILLALLOCATIONS.LIST><NAME>", _build(_delivery_note(), P.build_delivery_note_xml).replace("<BATCHALLOCATIONS.LIST>", ""))

	def test_an_invoice_waiting_for_its_note_stays_pending_with_a_reason_and_is_not_failed(self):
		sets = []
		with (
			patch.object(T, "_on", return_value=True),
			patch.object(T, "_assert_enabled"),
			patch.object(frappe, "only_for"),
			patch.object(frappe, "get_all", return_value=["SINV-W-1"]),
			patch.object(frappe, "get_doc", return_value=_delivery_note(name="SINV-W-1")),
			patch.object(T, "build_voucher_xml", side_effect=T.TallyWaiting("Waiting for Delivery Note DN-1 to reach Tally first.")),
			patch.object(T, "_set", side_effect=lambda name, **v: sets.append((name, v))),
		):
			out = T.get_pending_invoices()
		self.assertEqual(out, [])
		self.assertEqual(sets, [("SINV-W-1", {"tally_sync_error": "Waiting for Delivery Note DN-1 to reach Tally first."})])


class TestQueueingDeliveryNotes(FrappeTestCase):
	def setUp(self):
		super().setUp()
		_reset()

	def tearDown(self):
		_reset()
		super().tearDown()

	def _on(self, from_date=None):
		doc = _save(erp_to_tally_enabled=1, **({"push_from_date": from_date} if from_date else {}))
		_tick(doc, "Delivery Note")

	def test_switching_delivery_notes_on_creates_their_sync_fields(self):
		self._on()
		self.assertTrue(frappe.get_meta("Delivery Note").has_field("tally_sync_status"))
		self.assertTrue(S.push_enabled("Delivery Note"))
		self.assertFalse(S.push_enabled("Sales Invoice"))

	def test_with_sending_off_a_submitted_note_is_not_touched(self):
		with patch.object(P, "_set") as setter:
			P.on_submit(_Doc())
		setter.assert_not_called()

	def test_with_sending_on_a_new_note_is_queued_by_itself(self):
		self._on()
		with patch.object(P, "_set") as setter:
			P.on_submit(_Doc())
		self.assertEqual(setter.call_args.args[:2], ("Delivery Note", "DN-TPUSH-1"))
		self.assertEqual(setter.call_args.kwargs, {"sync_to_tally": 1, "tally_sync_status": "Pending", "tally_sync_error": None})

	def test_a_note_dated_before_the_from_date_is_left_alone_unless_ticked(self):
		self._on(from_date=nowdate())
		with patch.object(P, "_set") as setter:
			P.on_submit(_Doc(posting_date=add_days(nowdate(), -4)))
		setter.assert_not_called()
		with patch.object(P, "_set") as setter:
			P.on_submit(_Doc(posting_date=add_days(nowdate(), -4), sync_to_tally=1))
		self.assertEqual(setter.call_args.kwargs["tally_sync_status"], "Pending")

	def test_a_note_from_tally_or_a_return_is_skipped_with_a_reason_and_logged(self):
		self._on()
		with patch.object(P, "_set") as setter:
			P.on_submit(_Doc(tally_voucher_no="4394/26-27"))
		self.assertEqual(setter.call_args.kwargs["tally_sync_status"], "Skipped")
		with patch.object(P, "_set"):
			P.on_submit(_Doc(is_return=1, name="DN-RET-1"))
		self.assertEqual(frappe.db.get_value(S.LOG, {"reference_name": "DN-RET-1"}, "status"), "Skipped")

	def test_a_queued_note_is_not_queued_twice_and_a_synced_one_is_never_requeued(self):
		self._on()
		class Stale(_Doc):
			def get_doc_before_save(self):
				return _Doc(tally_sync_status="Synced", tally_synced_voucher_no="4400/26-27", tally_synced_on=None, tally_sync_error=None)

		calls = []
		with patch.object(P, "_set", side_effect=lambda dt, name, **v: calls.append(v)):
			P.on_update_after_submit(Stale(tally_sync_status="", sync_to_tally=1))
		self.assertEqual([c for c in calls if c.get("tally_sync_status") == "Pending"], [])  # restored the Synced mark, never queued

	def test_cancelling_after_it_reached_tally_keeps_the_voucher_and_adds_a_note(self):
		class Cancelled(_Doc):
			def get_doc_before_save(self):
				return _Doc(tally_sync_status="Synced", tally_synced_voucher_no="4400/26-27", tally_synced_on=None, tally_sync_error=None)

		calls = []
		with patch.object(P, "_set", side_effect=lambda dt, name, **v: calls.append(v)):
			P.on_cancel(Cancelled(docstatus=2, tally_sync_status=""))
		self.assertIn("4400/26-27", calls[-1]["tally_sync_error"])
		self.assertEqual(calls[-1]["tally_sync_status"], "Synced")

	def test_a_problem_in_the_sync_never_stops_a_delivery_note_being_saved(self):
		self._on()
		with patch.object(P, "_queue", side_effect=RuntimeError("boom")), patch.object(frappe, "log_error") as logged:
			P.on_submit(_Doc())
			P.on_update_after_submit(_Doc())
			P.on_cancel(_Doc())
		self.assertEqual(logged.call_count, 2)


class TestAgentCalls(FrappeTestCase):
	def setUp(self):
		super().setUp()
		_reset()

	def tearDown(self):
		_reset()
		super().tearDown()

	def test_delivery_notes_come_before_invoices_and_each_says_what_it_is(self):
		doc = _save(erp_to_tally_enabled=1)
		_tick(doc, "Delivery Note")
		invoice = {"invoice": "SINV-1", "voucher_number": "SINV-1", "reference": "SINV-1", "voucher_type": "Sales", "date": "20261119", "voucher_xml": "<V/>"}
		with (
			patch.object(P, "_pending_delivery_notes", return_value=[{"doctype": "Delivery Note", "name": "DN-1"}]),
			patch.object(T, "_on", return_value=True),
			patch.object(T, "get_pending_invoices", return_value=[invoice]),
		):
			out = P.get_pending_documents()
		self.assertEqual([(d["doctype"], d["name"]) for d in out], [("Delivery Note", "DN-1"), ("Sales Invoice", "SINV-1")])
		self.assertEqual(out[1]["voucher_type"], "Sales")

	def test_with_everything_off_nothing_is_offered(self):
		self.assertEqual(P.get_pending_documents(), [])

	def test_a_note_that_cannot_be_converted_is_failed_with_the_reason_and_the_rest_carry_on(self):
		doc = _save(erp_to_tally_enabled=1)
		_tick(doc, "Delivery Note")
		sets = []
		real_get_doc, real_get_all = frappe.get_doc, frappe.get_all
		with (
			patch.object(frappe, "get_all", side_effect=lambda *a, **k: ["DN-BAD", "DN-OK"] if a and a[0] == "Delivery Note" else real_get_all(*a, **k)),
			patch.object(frappe, "get_doc", side_effect=lambda *a, **k: _delivery_note(name=a[1]) if len(a) == 2 and a[0] == "Delivery Note" else real_get_doc(*a, **k)),
			patch.object(P, "build_delivery_note_xml", side_effect=lambda d: (_ for _ in ()).throw(T.TallyMappingError("Row 1 (ITEM-A): no batch")) if d.name == "DN-BAD" else "<V/>"),
			patch.object(P, "_set", side_effect=lambda dt, name, **v: sets.append((name, v["tally_sync_status"]))),
		):
			out = P._pending_delivery_notes(20)
		self.assertEqual([d["name"] for d in out], ["DN-OK"])
		self.assertEqual(sets, [("DN-BAD", "Failed")])
		self.assertEqual(frappe.db.get_value(S.LOG, {"reference_name": "DN-BAD"}, ["status", "message"], as_dict=True), {"status": "Failed", "message": "Row 1 (ITEM-A): no batch"})

	def test_the_agents_answer_is_recorded_once_and_logged(self):
		doc = _save(erp_to_tally_enabled=1)
		_tick(doc, "Delivery Note")
		state = {"status": "Pending"}
		real_get_value = frappe.db.get_value
		with (
			patch.object(frappe.db, "get_value", side_effect=lambda *a, **k: state["status"] if a and a[0] == "Delivery Note" else real_get_value(*a, **k)),
			patch.object(P, "_set", side_effect=lambda dt, name, **v: state.update(status=v["tally_sync_status"])),
		):
			self.assertEqual(P.report_result("Delivery Note", "DN-REP-1", 1, "4401/26-27"), {"updated": True})
			self.assertEqual(P.report_result("Delivery Note", "DN-REP-1", 0, error="late duplicate answer"), {"updated": False})
		self.assertEqual(frappe.db.get_value(S.LOG, {"reference_name": "DN-REP-1"}, ["status", "tally_voucher_no"], as_dict=True), {"status": "Success", "tally_voucher_no": "4401/26-27"})

	def test_a_failure_from_tally_is_logged_with_tallys_own_words(self):
		doc = _save(erp_to_tally_enabled=1)
		_tick(doc, "Delivery Note")
		real_get_value = frappe.db.get_value
		with (
			patch.object(frappe.db, "get_value", side_effect=lambda *a, **k: "Pending" if a and a[0] == "Delivery Note" else real_get_value(*a, **k)),
			patch.object(P, "_set"),
		):
			P.report_result("Delivery Note", "DN-REP-2", 0, error="Stock Item 'X' does not exist!")
		self.assertEqual(frappe.db.get_value(S.LOG, {"reference_name": "DN-REP-2"}, ["status", "message"], as_dict=True), {"status": "Failed", "message": "Stock Item 'X' does not exist!"})

	def test_sales_invoice_answers_go_to_the_invoice_code_and_other_types_are_refused(self):
		with patch.object(T, "report_sync_result", return_value={"updated": True}) as inv:
			self.assertEqual(P.report_result("Sales Invoice", "SINV-1", 1, "SINV-1"), {"updated": True})
		inv.assert_called_once_with("SINV-1", 1, "SINV-1", None)
		with self.assertRaises(frappe.ValidationError):
			P.report_result("Payment Entry", "PE-1", 1)

	def test_a_note_answer_is_refused_while_sending_notes_is_off(self):
		with self.assertRaises(frappe.ValidationError):
			P.report_result("Delivery Note", "DN-1", 1)
