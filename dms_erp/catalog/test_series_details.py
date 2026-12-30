import json

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.catalog import series_api, series_details
from dms_erp.catalog.setup import setup_catalog
from dms_erp.warehouse.test_fixtures import ensure_company, make_item


class TestSeriesDetails(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()

	def tearDown(self):
		frappe.set_user("Administrator")

	def _series(self, name, **fields):
		series = series_api.create_series(series_name=name)["id"]
		frappe.db.set_value("Product Series", series, fields)
		return series

	def _item(self, code, series, **fields):
		item = make_item(code, "Vitrified")
		frappe.db.set_value("Item", item, {"custom_series_ref": series, **fields})
		return item

	def _changes(self, preview, item):
		(row,) = [r for r in preview["items"] if r["item"] == item]
		return {c["field"]: c for c in row["changes"]}

	def test_blank_fields_are_filled_and_filled_ones_kept_by_default(self):
		series = self._series("SD Fill Series", finish="Glossy", thickness="9mm", pieces_per_box=4)
		blank = self._item("SD-BLANK", series)
		kept = self._item("SD-KEPT", series, custom_finish="Matt")
		preview = series_details.preview_series_details(series)
		self.assertEqual(set(self._changes(preview, blank)), {"finish", "thickness", "pieces_per_box"})
		self.assertEqual(set(self._changes(preview, kept)), {"thickness", "pieces_per_box"})

		series_details.apply_series_details(series, [blank, kept])
		self.assertEqual(frappe.db.get_value("Item", blank, "custom_finish"), "Glossy")
		self.assertEqual(frappe.db.get_value("Item", kept, "custom_finish"), "Matt")
		self.assertEqual(frappe.db.get_value("Item", kept, "custom_thickness"), "9mm")
		self.assertEqual(series_details.preview_series_details(series)["items"], [])

	def test_overwrite_replaces_and_is_marked_in_the_preview(self):
		series = self._series("SD Overwrite Series", finish="Glossy")
		item = self._item("SD-OVER", series, custom_finish="Matt")
		self.assertEqual(series_details.preview_series_details(series)["items"], [])
		change = self._changes(series_details.preview_series_details(series, True), item)["finish"]
		self.assertEqual((change["old"], change["new"], change["overwrite"]), ("Matt", "Glossy", True))

		series_details.apply_series_details(series, [item], overwrite=True)
		self.assertEqual(frappe.db.get_value("Item", item, "custom_finish"), "Glossy")

	def test_the_desk_button_sends_items_as_json_text(self):
		# frappe.call from Desk form-encodes a list as JSON text, which the list[str] signature refused.
		series = self._series("SD Desk Series", finish="Glossy")
		item = self._item("SD-DESK", series)
		result = series_details.apply_series_details(series, json.dumps([item]), fields=json.dumps(["finish"]))
		self.assertEqual(result["applied"], 1)
		self.assertEqual(frappe.db.get_value("Item", item, "custom_finish"), "Glossy")

	def test_only_the_chosen_fields_and_items_change(self):
		series = self._series("SD Pick Series", finish="Glossy", thickness="9mm")
		chosen, left = self._item("SD-CHOSEN", series), self._item("SD-LEFT", series)
		result = series_details.apply_series_details(series, [chosen], fields=["finish"])
		self.assertEqual(result["applied"], 1)
		self.assertEqual(frappe.db.get_value("Item", chosen, "custom_finish"), "Glossy")
		self.assertFalse(frappe.db.get_value("Item", chosen, "custom_thickness"))
		self.assertFalse(frappe.db.get_value("Item", left, "custom_finish"))

	def test_an_item_of_another_series_is_refused(self):
		series = self._series("SD Own Series", finish="Glossy")
		other = self._series("SD Other Series")
		stranger = self._item("SD-STRANGER", other)
		with self.assertRaises(frappe.ValidationError):
			series_details.apply_series_details(series, [stranger])

	def test_needs_purchase_or_management(self):
		series = self._series("SD Role Series", finish="Glossy")
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			series_details.preview_series_details(series)
