from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase.reorder_api import reorder_suggestions
from dms_erp.purchase.report.purchase_requirements.purchase_requirements import execute


class TestPurchaseRequirementsReport(FrappeTestCase):
	def test_rows_match_the_suggestions_the_staff_app_shows(self):
		_, data = execute({"only_needs_attention": 1})
		expected = reorder_suggestions(include_healthy=False)
		self.assertEqual([d["item"] for d in data], [r["productId"] for r in expected])
		self.assertEqual([d["suggested"] for d in data], [r["suggestedQty"] for r in expected])

	def test_urgency_filter_keeps_only_that_urgency(self):
		_, data = execute({"urgency": "Critical"})
		self.assertTrue(all(d["urgency"] == "Critical" for d in data))

	def test_healthy_items_only_appear_when_asked_for(self):
		_, attention = execute({"only_needs_attention": 1})
		self.assertFalse(any(d["urgency"] == "Healthy" for d in attention))
