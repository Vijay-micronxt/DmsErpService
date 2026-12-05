import base64
from io import BytesIO

import frappe
from frappe.tests.utils import FrappeTestCase
from openpyxl import Workbook, load_workbook

from dms_erp import bulk_sheet_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import PRICE_LISTS, setup_pricing
from dms_erp.warehouse import bay_api
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_item

SERIES = "BULK TEST SERIES"
BAY = "BULK-01"


def _xlsx(*rows):
	book = Workbook()
	for row in rows:
		book.active.append(list(row))
	out = BytesIO()
	book.save(out)
	return out.getvalue()


class TestBulkSheets(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		cls.item = make_item("BULK-TEST-ITEM", "Vitrified")
		make_bay(BAY)

	def setUp(self):
		for name in frappe.get_all("Product Series", filters={"series_name": ["like", "BULK TEST%"]}, pluck="name"):
			frappe.delete_doc("Product Series", name, force=True, ignore_permissions=True)

	def _series(self, name):
		return frappe.db.get_value("Product Series", {"series_name": name}, "name")

	def test_a_check_changes_nothing_and_applying_does(self):
		content = _xlsx(["Series Name", "Size", "Colour", f"Rate: {PRICE_LISTS[0]}"], [SERIES, "600x1200mm", "Ivory", 410])
		checked = bulk_sheet_api.import_rows("series", content, check_only=True)
		self.assertEqual((checked["created"], checked["applied"], checked["problems"]), (1, False, []))
		self.assertFalse(self._series(SERIES))
		applied = bulk_sheet_api.import_rows("series", content, check_only=False)
		self.assertTrue(applied["applied"])
		doc = frappe.get_doc("Product Series", self._series(SERIES))
		self.assertEqual((doc.size, doc.color), ("600x1200mm", "Ivory"))
		self.assertEqual([(r.price_list, r.rate) for r in doc.price_list_rates], [(PRICE_LISTS[0], 410)])
		again = bulk_sheet_api.import_rows("series", content, check_only=False)
		self.assertEqual((again["unchanged"], again["updated"], again["created"]), (1, 0, 0))

	def test_a_blank_cell_keeps_what_is_there(self):
		bulk_sheet_api.import_rows("series", _xlsx(["Series Name", "Size", "Finish"], [SERIES, "600x600mm", "Matt"]), False)
		bulk_sheet_api.import_rows("series", _xlsx(["Series Name", "Size", "Finish"], [SERIES, None, "Glossy"]), False)
		doc = frappe.get_doc("Product Series", self._series(SERIES))
		self.assertEqual((doc.size, doc.finish), ("600x600mm", "Glossy"))

	def test_one_bad_row_stops_the_whole_sheet(self):
		content = _xlsx(
			["Series Name", "Pieces per Box"],
			[SERIES, 4],
			["BULK TEST OTHER", "four"],
		)
		result = bulk_sheet_api.import_rows("series", content, check_only=False)
		self.assertFalse(result["applied"])
		self.assertEqual([p["row"] for p in result["problems"]], [3])
		self.assertFalse(self._series(SERIES))

	def test_item_attributes_are_updated_but_items_are_never_created(self):
		good = _xlsx(["Item Code", "Colour", "Pieces per Box"], [self.item, "Grey", 4])
		self.assertTrue(bulk_sheet_api.import_rows("items", good, False)["applied"])
		self.assertEqual(frappe.db.get_value("Item", self.item, ["custom_color", "custom_pieces_per_box"]), ("Grey", 4))
		unknown = bulk_sheet_api.import_rows("items", _xlsx(["Item Code", "Colour"], ["NO-SUCH-ITEM-XYZ", "Red"]), False)
		self.assertFalse(unknown["applied"])
		self.assertFalse(frappe.db.exists("Item", "NO-SUCH-ITEM-XYZ"))

	def test_a_bay_size_change_recalculates_capacity(self):
		before = bay_api.serialize_bay(bay_api.get_bay(BAY))
		result = bulk_sheet_api.import_rows("bays", _xlsx(["Bay Code", "Length (mm)", "Zone"], [BAY, 5000, "Q"]), False)
		self.assertTrue(result["applied"], result["problems"])
		bay = bay_api.get_bay(BAY)
		self.assertEqual((bay.custom_length_mm, bay.custom_zone), (5000, "Q"))
		self.assertNotEqual(bay.custom_capacity_boxes, before.get("capacityBoxes"))

	def test_a_new_bay_without_its_sizes_is_refused(self):
		result = bulk_sheet_api.import_rows("bays", _xlsx(["Bay Code", "Zone"], ["BULK-NEW", "Q"]), False)
		self.assertFalse(result["applied"])
		self.assertIn("A new bay needs", result["problems"][0]["message"])

	def test_a_downloaded_sheet_uploads_back_as_unchanged(self):
		for kind in ("series", "items", "bays"):
			with self.subTest(kind=kind):
				downloaded = bulk_sheet_api.download_sheet(kind)
				content = base64.b64decode(downloaded["content"])
				self.assertEqual(load_workbook(BytesIO(content)).sheetnames[1], "How to fill")
				result = bulk_sheet_api.import_rows(kind, content, check_only=True)
				self.assertEqual((result["problems"], result["updated"], result["created"]), ([], 0, 0))

	def test_a_user_without_the_role_is_refused(self):
		email = "bulk.noroles@test.example"
		if not frappe.db.exists("User", email):
			frappe.get_doc({"doctype": "User", "email": email, "first_name": "No", "send_welcome_email": 0}).insert(ignore_permissions=True)
		frappe.set_user(email)
		self.addCleanup(frappe.set_user, "Administrator")
		with self.assertRaises(frappe.PermissionError):
			bulk_sheet_api.download_sheet("series")
