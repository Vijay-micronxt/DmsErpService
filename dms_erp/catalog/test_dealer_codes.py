import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import dealer_codes
from dms_erp.catalog.setup import setup_catalog
from dms_erp.warehouse.test_fixtures import ensure_company, make_dealer, make_item


class TestDealerCodesOnDocuments(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		cls.dealer = make_dealer("Dealer Code Test Dealer")
		cls.item = make_item("DEALER-CODE-ITEM", "Vitrified")
		cls.stand_in = make_item("DEALER-CODE-STANDIN-ITEM", "Vitrified")
		for item, code in ((cls.item, "DCT-101"), (cls.stand_in, cls.stand_in)):
			doc = frappe.get_doc("Item", item)
			doc.append("customer_items", {"customer_name": cls.dealer, "ref_code": code})
			doc.save(ignore_permissions=True)

	def _doc(self, **extra):
		rows = [
			frappe._dict(item_code=self.item, customer_item_code=None),
			frappe._dict(item_code=self.stand_in, customer_item_code=self.stand_in),
			frappe._dict(item_code="NO-SUCH-CODE", customer_item_code="STALE"),
		]
		return frappe._dict(docstatus=0, customer=self.dealer, items=rows, **extra)

	def test_a_line_gets_the_dealers_own_code(self):
		doc = self._doc()
		dealer_codes.fill_lines(doc)
		self.assertEqual(doc["items"][0].customer_item_code, "DCT-101")

	def test_the_sample_stand_in_and_an_unknown_item_stay_blank(self):
		doc = self._doc()
		dealer_codes.fill_lines(doc)
		self.assertIsNone(doc["items"][1].customer_item_code)
		self.assertIsNone(doc["items"][2].customer_item_code)

	def test_a_quotation_to_a_customer_is_read_from_party_name(self):
		doc = frappe._dict(
			docstatus=0, quotation_to="Customer", party_name=self.dealer,
			items=[frappe._dict(item_code=self.item, customer_item_code=None)],
		)
		dealer_codes.fill_lines(doc)
		self.assertEqual(doc["items"][0].customer_item_code, "DCT-101")

	def test_a_cancelled_document_is_left_alone(self):
		doc = self._doc()
		doc.docstatus = 2
		dealer_codes.fill_lines(doc)
		self.assertIsNone(doc["items"][0].customer_item_code)

	def test_an_enquiry_line_gets_the_code_from_its_own_field_names(self):
		doc = frappe._dict(
			docstatus=0, dealer=self.dealer, items=[frappe._dict(item=self.item, customer_item_code=None)]
		)
		dealer_codes.fill_lines(doc)
		self.assertEqual(doc["items"][0].customer_item_code, "DCT-101")

	def test_the_setting_shows_and_hides_the_column(self):
		settings = frappe.get_single("DMS Sales Settings")
		for on in (1, 0):
			settings.show_dealer_item_code = on
			settings.save(ignore_permissions=True)
			self.assertEqual(dealer_codes.shown(), bool(on))
			for doctype in dealer_codes.LINE_DOCTYPES:
				self.assertEqual(frappe.get_meta(doctype).get_field("customer_item_code").hidden, 1 - on)
