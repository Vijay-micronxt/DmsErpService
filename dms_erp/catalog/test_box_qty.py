import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import box_qty
from dms_erp.catalog.setup import setup_catalog
from dms_erp.warehouse.test_fixtures import ensure_company, make_item


class TestBoxQty(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		cls.item = make_item("BOXQTY-TEXT-ITEM", "Vitrified")

	def test_split_rounds_to_whole_pieces_first(self):
		self.assertEqual(box_qty.split_qty(70.888889, 9), (70, 8))
		self.assertEqual(box_qty.split_qty(70.999999, 9), (71, 0))
		self.assertEqual(box_qty.split_qty(0.2, 5), (0, 1))

	def test_total_splits_each_item_before_adding(self):
		units = {"A": ("Box", 9), "B": ("Box", 5)}
		self.assertEqual(box_qty.total_text([("A", 1.111111), ("B", 2.4)], units), "3 Box 3 pcs")
		self.assertEqual(box_qty.total_text([("A", 0.222222)], units), "2 pcs")
		self.assertEqual(box_qty.total_text([("A", 3)], units), "3 Box")
		self.assertEqual(box_qty.total_text([("B", 0.4), ("B", 0.6)], units), "1 Box")

	def test_other_units_are_not_counted_as_boxes(self):
		units = {"A": ("Box", 9), "SLAB": ("Slabs", 0)}
		self.assertEqual(box_qty.total_text([("SLAB", 2.5)], units), "2.5 Slabs")
		self.assertEqual(box_qty.total_text([("SLAB", 5), ("A", 2)], units), "2 Box + 5 Slabs")

	def test_qty_text_reads_the_items_own_box_size(self):
		frappe.db.set_value("Item", self.item, {"stock_uom": "Box", "custom_pieces_per_box": 9})
		frappe.clear_document_cache("Item", self.item)
		self.assertEqual(box_qty.qty_text(self.item, 5.888889), "5 Box 8 pcs")
		self.assertEqual(box_qty.qty_text(self.item, 45), "45 Box")
		self.assertEqual(box_qty.qty_text(self.item, 0.222222), "2 pcs")

	def test_the_shipped_print_formats_use_it(self):
		from dms_erp.setup.print_formats import PRINT_FORMATS

		for spec in PRINT_FORMATS.values():
			self.assertNotIn("{{ row.qty }}", spec["html"])
