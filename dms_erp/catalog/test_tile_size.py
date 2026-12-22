from unittest.mock import MagicMock

from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog.tile_size import apply_tile_size, parse_size_mm


def _item(size, width, height, before=None):
	values = {"custom_size": size, "custom_width_mm": width, "custom_height_mm": height}
	item = MagicMock(**values)
	item.get.side_effect = lambda field: getattr(item, field)
	item.get_doc_before_save.return_value = before
	return item


def _dims(item):
	return item.custom_width_mm, item.custom_height_mm


class TestTileSize(FrappeTestCase):
	def test_parse(self):
		self.assertEqual(parse_size_mm("300x1200mm"), (300, 1200))
		self.assertEqual(parse_size_mm("600 X 600"), (600, 600))
		for bad in ("18x12", "12x12 inch", "", None, "Varies"):
			self.assertIsNone(parse_size_mm(bad))

	def test_empty_numbers_are_filled(self):
		item = _item("300x1200mm", 0, 0)
		apply_tile_size(item)
		self.assertEqual(_dims(item), (300, 1200))

	def test_numbers_follow_an_edited_size(self):
		item = _item("600x3000mm", 300, 600, before=_item("300x600mm", 300, 600))
		apply_tile_size(item)
		self.assertEqual(_dims(item), (600, 3000))

	def test_typed_numbers_win(self):
		item = _item("600x1200mm", 598, 1198, before=_item("300x600mm", 300, 600))
		apply_tile_size(item)
		self.assertEqual(_dims(item), (598, 1198))

	def test_unchanged_size_leaves_numbers_alone(self):
		item = _item("600x3000mm", 300, 600, before=_item("600x3000mm", 300, 600))
		apply_tile_size(item)
		self.assertEqual(_dims(item), (300, 600))
