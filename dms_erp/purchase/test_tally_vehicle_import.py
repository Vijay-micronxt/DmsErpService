import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase.tally_vehicle_import import (
	_vehicle_row,
	group_transporters,
	plate_of,
)


class TestTallyVehicleImport(FrappeTestCase):
	def test_registration_numbers_are_recognised_however_typed(self):
		for text in ("TN59CC7340", "tn 59 cc 7340", "TN-59-CC-7340", "TN59CC7340 -3", "TN59CC7340-2"):
			self.assertEqual(plate_of(text), "TN59CC7340")

	def test_bill_numbers_and_names_are_not_vehicles(self):
		for text in ("VL/CN/24524/25-26", "SGL/24-25/0061", "Shankar M", "NA", "", None):
			self.assertIsNone(plate_of(text))

	def test_only_a_full_load_becomes_the_capacity(self):
		self.assertEqual(_vehicle_row("KA01AB1234", [], 41260)["capacity_tonnes"], 41.3)
		self.assertEqual(_vehicle_row("KA01AB1234", [], 7260)["capacity_tonnes"], 0)

	def test_spellings_and_slips_are_one_transporter_but_two_busy_firms_are_not(self):
		def rows(name, gstin, count):
			return [frappe._dict(transporter=name, transporter_gstin=gstin) for _ in range(count)]

		main = rows("Indian Roadlines", "24AAAAA1111A1Z9", 10)
		other_state = rows("INDIAN ROADLINES", "29AAAAA1111A1Z9", 2)
		mistyped = rows("Indian Roadline", "24AAAAA1111B1Z9", 1)
		no_gstin = rows("indian roadlines.", "", 1)
		another_firm = rows("Indian Roadlines Pvt Ltd", "24BBBBB2222B1Z9", 6)
		group_transporters(main + other_state + mistyped + no_gstin + another_firm)

		self.assertEqual({r.transporter_key for r in main + other_state + mistyped + no_gstin}, {"AAAAA1111A"})
		self.assertEqual({r.transporter_key for r in another_firm}, {"BBBBB2222B"})
