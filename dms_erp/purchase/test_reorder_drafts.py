import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api, reorder_drafts
from dms_erp.purchase.reorder_api import reorder_suggestions
from dms_erp.purchase.setup import setup_purchase
from dms_erp.warehouse.test_fixtures import ensure_company, make_item, make_supplier


class TestReorderDrafts(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_purchase()
		cls.supplier = make_supplier("Reorder Draft Test Supplier")

	def _suggestion(self, item, urgency="Critical", qty=45, supplier=None):
		"""Hand-built so the test is about what gets drafted, not about the demand formula
		(test_reorder covers that) or whatever else the site's catalog currently needs."""
		return {
			"productId": item,
			"urgency": urgency,
			"suggestedQty": qty,
			"defaultSupplier": supplier,
			"reasons": ["Zero stock on hand"],
			"draftPurchaseOrder": None,
		}

	def test_urgent_items_get_a_draft_and_others_do_not(self):
		critical, high, watch = (make_item(f"RD-ITEM-{n}", "Vitrified") for n in ("CRIT", "HIGH", "WATCH"))
		created = reorder_drafts.create_urgent_reorder_drafts(
			[
				self._suggestion(critical, supplier=self.supplier),
				self._suggestion(high, "High", 5, self.supplier),
				self._suggestion(watch, "Watch", 10, self.supplier),
			]
		)
		# Both urgent items land on the supplier's one draft.
		self.assertEqual(len(set(created)), 1)
		doc = frappe.get_doc("Purchase Order", created[0])
		self.assertEqual((doc.docstatus, doc.supplier), (0, self.supplier))
		lines = {row.item_code: row.qty for row in doc.items}
		self.assertEqual((lines[critical], lines[high]), (45, 5))
		self.assertNotIn(watch, lines)

	def test_the_last_suppliers_is_used_when_the_item_has_no_default(self):
		item = make_item("RD-ITEM-LAST", "Vitrified")
		po_api.create_purchase_order(item=item, ordered_qty=1, supplier=self.supplier, expected_ready_date=add_days(today(), 20))
		created = reorder_drafts.create_urgent_reorder_drafts([self._suggestion(item)])
		self.assertEqual(frappe.db.get_value("Purchase Order", created[0], "supplier"), self.supplier)

	def test_an_item_with_no_supplier_at_all_is_left_for_a_person(self):
		item = make_item("RD-ITEM-NOSUP", "Vitrified")
		self.assertEqual(reorder_drafts.create_urgent_reorder_drafts([self._suggestion(item)]), [])

	def test_the_suggestions_name_the_draft_so_it_is_not_made_twice(self):
		item = make_item("RD-ITEM-SEEN", "Vitrified")
		draft = reorder_drafts.create_urgent_reorder_drafts([self._suggestion(item, supplier=self.supplier)])[0]
		row = next(s for s in reorder_suggestions() if s["productId"] == item)
		self.assertEqual(row["draftPurchaseOrder"], draft)
		# A draft is not stock on the way.
		self.assertEqual(row["openPurchaseOrderQty"], 0)
		self.assertEqual(reorder_drafts.create_urgent_reorder_drafts([row]), [])

		po_api.submit_draft_purchase_order(draft)
		row = next(s for s in reorder_suggestions() if s["productId"] == item)
		self.assertIsNone(row["draftPurchaseOrder"])

	def test_a_deleted_draft_is_not_remade_while_the_same_shortage_lasts(self):
		item = make_item("RD-ITEM-DEL", "Vitrified")
		urgent = self._suggestion(item, supplier=self.supplier)
		draft = reorder_drafts.create_urgent_reorder_drafts([urgent])[0]
		po_api.delete_draft_purchase_order(draft)
		self.assertEqual(reorder_drafts.create_urgent_reorder_drafts([urgent]), [])

	def test_an_item_that_turns_urgent_again_is_drafted_again(self):
		item = make_item("RD-ITEM-AGAIN", "Vitrified")
		urgent = self._suggestion(item, "High", 5, self.supplier)
		po_api.delete_draft_purchase_order(reorder_drafts.create_urgent_reorder_drafts([urgent])[0])
		self.assertEqual(reorder_drafts.create_urgent_reorder_drafts([self._suggestion(item, "Watch", 5, self.supplier)]), [])
		self.assertEqual(len(reorder_drafts.create_urgent_reorder_drafts([urgent])), 1)
