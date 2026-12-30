"""The purchase order list, the inquiry list and the global search read a page in a fixed number of queries,
and answer exactly what the one-at-a-time code answers. Each used to cost a handful of queries per row (80 for
13 purchase orders, 103 for 20 inquiries, 34 for one search box), and each is held here to two things: the
same output as before, and a query count that does not grow with the rows."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp import search_api
from dms_erp.loaded import Loaded, fetch_rows
from dms_erp.pricing import api as pricing_api
from dms_erp.purchase import po_api
from dms_erp.sales import inquiry_api


def _queries(fn):
	"""(result, number of database queries it ran)"""
	seen = []
	real = frappe.db.sql

	def spy(query, *args, **kwargs):
		seen.append(query)
		return real(query, *args, **kwargs)

	with patch.object(frappe.db, "sql", spy):
		result = fn()
	return result, len(seen)


class TestLoadedRows(FrappeTestCase):
	def test_a_loaded_row_reads_a_missing_field_as_none_and_keeps_items_apart_from_dict_items(self):
		row = Loaded(name="X", items=[1, 2])
		self.assertEqual((row.name, row.items, row.nothing_here, row.get("nothing_here"), row.get("name")), ("X", [1, 2], None, None, "X"))
		with self.assertRaises(AttributeError):
			_ = row.__not_a_field__  # dunder lookups (copy, pickle) must not be answered with None

	def test_fetch_rows_casts_numbers_like_a_loaded_document_and_skips_fields_the_site_lacks(self):
		stored = [frappe._dict(name="X", qty=None, received_qty=None)]  # what get_all returns for NULL numbers
		with patch.object(frappe, "get_all", return_value=stored) as get_all:
			row = fetch_rows("Purchase Order Item", ["name", "qty", "received_qty", "no_such_field"], {})[0]
		self.assertEqual((row.qty, row.received_qty), (0, 0))  # a NULL number reads 0, as on a loaded document
		self.assertNotIn("no_such_field", get_all.call_args.kwargs["fields"])  # left out rather than breaking the query
		self.assertIsNone(row.no_such_field)


class TestPurchaseOrderList(FrappeTestCase):
	def _names(self, n=20):
		names = frappe.get_all("Purchase Order", pluck="name", order_by="creation desc", limit=n)
		if not names:
			self.skipTest("needs a purchase order")
		return names

	def test_the_batched_page_serializes_exactly_what_a_loaded_document_does(self):
		names = self._names()
		batched = [po_api._serialize(doc) for doc in po_api._purchase_orders_by_name(names)]
		self.assertEqual(batched, [po_api._serialize(frappe.get_doc("Purchase Order", n)) for n in names])

	def test_a_page_costs_a_few_queries_not_six_per_purchase_order(self):
		po_api.list_purchase_orders(limit=20)  # warm the metadata and item caches
		page, count = _queries(lambda: po_api.list_purchase_orders(limit=20))
		self.assertTrue(page["items"])
		self.assertLessEqual(count, 10, count)  # was about 6 queries per purchase order


class TestPriceBatch(FrappeTestCase):
	"""get_prices_for_dealers must answer what get_price_for_dealer does for every pair, whatever the prices."""

	def test_it_matches_the_single_lookup_for_tier_fallback_zero_duplicates_and_a_dealers_own_list(self):
		items = frappe.get_all("Item", pluck="name", limit=28)
		dealers = frappe.get_all("Customer", pluck="name", limit=6)
		if len(items) < 28 or len(dealers) < 3:
			self.skipTest("needs 28 items and 3 customers")
		self.addCleanup(frappe.db.rollback)
		standard = pricing_api.DEALER_CLASSIFICATION_STANDARD

		def price(item, price_list, rate, modified):
			frappe.get_doc(
				{"doctype": "Item Price", "name": frappe.generate_hash(length=10), "item_code": item, "price_list": price_list,
				 "price_list_rate": rate, "selling": 1, "modified": modified, "creation": modified}
			).db_insert()

		for i, item in enumerate(items):
			kind = i % 7
			if kind == 0:
				price(item, standard, 100 + i, "2026-01-01 00:00:00")  # the tier's rate
			elif kind == 1:
				price(item, pricing_api.DEALER_PRICE_LIST, 200 + i, "2026-01-01 00:00:00")  # no tier rate: the flat list
			elif kind == 2:
				price(item, standard, 100 + i, "2026-01-01 00:00:00")
				price(item, pricing_api.DEALER_PRICE_LIST, 200 + i, "2026-01-01 00:00:00")  # both: the tier wins
			elif kind == 3:
				price(item, standard, 0, "2026-01-01 00:00:00")
				price(item, pricing_api.DEALER_PRICE_LIST, 200 + i, "2026-01-01 00:00:00")  # a rate of 0 is a rate: no fallback
			elif kind == 4:
				price(item, standard, 111, "2026-01-01 00:00:00")
				price(item, standard, 999, "2026-06-01 00:00:00")  # two rows on one list: the newest
			elif kind == 5:
				price(item, "TMP-OWN-LIST", 50 + i, "2026-01-01 00:00:00")
				price(item, pricing_api.DEALER_PRICE_LIST, 200 + i, "2026-01-01 00:00:00")
		frappe.db.set_value("Customer", dealers[1], "default_price_list", "TMP-OWN-LIST", update_modified=False)
		frappe.db.set_value("Customer", dealers[2], "custom_dealer_classification", "Master Dealer", update_modified=False)

		pairs = [(item, dealer) for item in items for dealer in [*dealers, "NO-SUCH-DEALER"]]
		batch = pricing_api.get_prices_for_dealers(pairs)
		self.assertEqual(len(batch), len(pairs))
		for item, dealer in pairs:
			self.assertEqual(batch[(item, dealer)], pricing_api.get_price_for_dealer(item, dealer), (item, dealer))
		self.assertTrue(any(rate == 0 for rate in batch.values()))  # the zero case really ran
		self.assertTrue(any(rate is None for rate in batch.values()))

	def test_no_pairs_asks_nothing(self):
		self.assertEqual(_queries(lambda: pricing_api.get_prices_for_dealers([]))[1], 0)


class TestInquiryList(FrappeTestCase):
	def _names(self, n=20):
		names = frappe.get_all("Inquiry", pluck="name", order_by="creation desc", limit=n)
		if not names:
			self.skipTest("needs an inquiry")
		return names

	def test_the_batched_page_serializes_exactly_what_a_loaded_document_does(self):
		names = self._names()
		self.assertEqual(inquiry_api._serialize_page(names), [inquiry_api._serialize(frappe.get_doc("Inquiry", n)) for n in names])

	def test_a_page_costs_a_few_queries_not_five_per_inquiry(self):
		inquiry_api.list_inquiries(limit=20)  # warm the caches
		page, count = _queries(lambda: inquiry_api.list_inquiries(limit=20))
		self.assertTrue(page["items"])
		self.assertLessEqual(count, 15, count)  # was about 5 queries per inquiry

	def test_the_single_inquiry_endpoint_still_prices_its_own_rows(self):
		name = self._names(1)[0]
		self.assertEqual(inquiry_api.get_inquiry(name), inquiry_api._serialize_page([name])[0])


class TestGlobalSearch(FrappeTestCase):
	TERMS = ("tile", "a", "SINV", "DN-", "PUR", "2026", "%", "_", 'x"y', "o'brien", "zzzz-none")

	def test_the_one_query_returns_what_searching_each_source_separately_does(self):
		sources = search_api._visible_sources()
		for term in self.TERMS:
			alone = {s["doctype"]: found for s in sources if (found := search_api._search_source(s, term))}
			self.assertEqual(search_api._search_all(sources, term), alone, term)

	def test_a_search_costs_a_few_queries_whatever_the_number_of_sources(self):
		search_api.global_search("tile")  # warm the metadata cache
		_found, count = _queries(lambda: search_api.global_search("tile"))
		# Was 34: an existence check and a search for each of 17 sources. Now the sources are one query, plus
		# one for the dealer codes on Items (they sit in a child table the one query cannot reach).
		self.assertLessEqual(count, 4, count)

	def test_an_item_is_found_by_the_code_a_dealer_knows_it_by(self):
		row = frappe.db.sql(
			"select parent, ref_code from `tabItem Customer Detail` where parenttype = 'Item' and ref_code is not null and ref_code != '' limit 1",
			as_dict=True,
		)
		if not row:
			self.skipTest("needs an item with a dealer code")
		found = search_api.global_search(row[0].ref_code)
		items = [r["name"] for g in found["groups"] if g["doctype"] == "Item" for r in g["results"]]
		self.assertIn(row[0].parent, items)

	def test_visible_sources_never_asks_one_doctype_at_a_time(self):
		with patch.object(frappe.db, "exists", side_effect=AssertionError("asked per doctype")):
			self.assertTrue(search_api._visible_sources())

	def test_a_term_too_short_to_search_still_lists_matching_doctypes_without_searching(self):
		out, count = _queries(lambda: search_api.global_search("a"))
		self.assertEqual(out["groups"], [])
		self.assertLessEqual(count, 2, count)

	def test_a_source_with_none_of_its_search_fields_on_this_site_is_skipped_not_a_broken_query(self):
		real = next(s for s in search_api._visible_sources() if s["doctype"] == "Customer")
		hollow = {**real, "doctype": "Supplier", "label": "Hollow", "search": ["no_such_field", "nor_this_one"]}
		found = search_api._search_all([hollow, real], "a")
		self.assertNotIn("Supplier", found)  # nothing to match against, so no rows (and no SQL error)
		self.assertEqual(found, search_api._search_all([real], "a"))
		self.assertEqual(search_api._search_all([hollow], "a"), {})
