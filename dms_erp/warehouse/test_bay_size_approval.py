import json

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.approvals.api import decide_approval, preview_approval
from dms_erp.warehouse import bay_api
from dms_erp.warehouse.setup import setup_warehouse
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay

STAFF = "bay-size-staff@example.com"
OWNER = "bay-size-owner@example.com"


def _user(email, role):
	if not frappe.db.exists("User", email):
		frappe.get_doc({"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}).insert(
			ignore_permissions=True
		)
	frappe.get_doc("User", email).add_roles(role)
	return email


def _requests(bay_name):
	return frappe.get_all(
		"Approval Request",
		filters={"trigger_type": "Bay Size Change", "reference_name": bay_name},
		fields=["name", "status", "requested_by", "decided_by"],
		order_by="creation asc",
	)


class TestBaySizeApproval(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_warehouse()

	def setUp(self):
		# Rolled back with each test, so they are made again each time.
		_user(STAFF, "DMS Warehouse")
		_user(OWNER, "DMS Management")

	def tearDown(self):
		frappe.db.rollback()
		frappe.set_user("Administrator")

	def _bay(self, code="BSA-01"):
		bay = make_bay(code, bay_type="main")
		return bay["id"], bay["widthMm"]

	def test_a_size_change_by_staff_waits_and_the_bay_keeps_its_size(self):
		name, width = self._bay()
		capacity = bay_api.get_bay_detail("BSA-01")["capacityBoxes"]
		frappe.set_user(STAFF)
		result = bay_api.update_bay("BSA-01", {"widthMm": 1828.8}, reason="Wall moved")
		self.assertTrue(result["approvalRequired"])
		self.assertEqual(result["bay"]["widthMm"], width)
		self.assertEqual(result["bay"]["capacityBoxes"], capacity)
		pending = _requests(name)
		self.assertEqual([r.status for r in pending], ["Pending"])
		self.assertEqual(pending[0].requested_by, STAFF)

	def test_staff_must_say_why(self):
		self._bay()
		frappe.set_user(STAFF)
		with self.assertRaises(frappe.ValidationError):
			bay_api.update_bay("BSA-01", {"widthMm": 1828.8})

	def test_the_owner_signing_saves_the_size_and_recomputes_capacity(self):
		name, _width = self._bay()
		capacity = bay_api.get_bay_detail("BSA-01")["capacityBoxes"]
		frappe.set_user(STAFF)
		bay_api.update_bay("BSA-01", {"widthMm": 1828.8}, reason="Wall moved")
		request = _requests(name)[0].name
		frappe.set_user(OWNER)
		decide_approval(request, "Approved")
		bay = bay_api.get_bay_detail("BSA-01")
		self.assertEqual(bay["widthMm"], 1828.8)
		self.assertLess(bay["capacityBoxes"], capacity)
		row = _requests(name)[0]
		self.assertEqual((row.status, row.decided_by), ("Approved", OWNER))

	def test_the_owner_rejecting_leaves_the_bay_alone(self):
		name, width = self._bay()
		frappe.set_user(STAFF)
		bay_api.update_bay("BSA-01", {"widthMm": 1828.8}, reason="Wall moved")
		frappe.set_user(OWNER)
		decide_approval(_requests(name)[0].name, "Rejected", "No")
		self.assertEqual(bay_api.get_bay_detail("BSA-01")["widthMm"], width)

	def test_only_one_request_waits_per_bay(self):
		self._bay()
		frappe.set_user(STAFF)
		bay_api.update_bay("BSA-01", {"widthMm": 1828.8}, reason="Wall moved")
		with self.assertRaises(frappe.ValidationError):
			bay_api.update_bay("BSA-01", {"lengthMm": 13000}, reason="Again")

	def test_the_owner_changing_a_size_applies_it_at_once_and_it_is_logged(self):
		name, _width = self._bay()
		frappe.set_user(OWNER)
		bay = bay_api.update_bay("BSA-01", {"widthMm": 1828.8})
		self.assertEqual(bay["widthMm"], 1828.8)
		row = _requests(name)[0]
		self.assertEqual((row.status, row.decided_by), ("Approved", OWNER))

	def test_other_edits_and_the_unlocked_sizes_save_at_once_and_while_a_request_waits(self):
		_name, _width = self._bay()
		frappe.set_user(STAFF)
		bay_api.update_bay("BSA-01", {"widthMm": 1828.8}, reason="Wall moved")
		bay = bay_api.update_bay("BSA-01", {"slotGapMm": 120, "zone": "Z9"})
		self.assertEqual((bay["slotGapMm"], bay["zone"]), (120, "Z9"))

	def test_a_patch_that_repeats_the_saved_sizes_is_not_a_change(self):
		_name, width = self._bay()
		frappe.set_user(STAFF)
		bay = bay_api.update_bay("BSA-01", {"widthMm": width, "zone": "Z8"})
		self.assertNotIn("approvalRequired", bay)
		self.assertEqual(bay["zone"], "Z8")

	def test_staff_asking_and_the_other_edits_in_one_patch(self):
		_name, width = self._bay()
		frappe.set_user(STAFF)
		result = bay_api.update_bay("BSA-01", {"widthMm": 1828.8, "zone": "Z7"}, reason="Wall moved")
		self.assertTrue(result["approvalRequired"])
		self.assertEqual((result["bay"]["zone"], result["bay"]["widthMm"]), ("Z7", width))

	def test_the_owner_sees_before_and_after_with_capacity(self):
		name, _width = self._bay()
		frappe.set_user(STAFF)
		bay_api.update_bay("BSA-01", {"widthMm": 1828.8}, reason="Wall moved")
		frappe.set_user(OWNER)
		preview = preview_approval(_requests(name)[0].name)
		self.assertEqual(preview["kind"], "bay_size")
		self.assertGreater(preview["before"]["widthMm"], preview["after"]["widthMm"])
		self.assertGreater(preview["before"]["capacityBoxes"], preview["after"]["capacityBoxes"])

	def test_desk_cannot_change_a_saved_size_for_staff_but_can_for_the_owner(self):
		name, _width = self._bay()
		frappe.set_user(STAFF)
		doc = frappe.get_doc("Warehouse", name)
		doc.custom_width_mm = 1828.8
		with self.assertRaises(frappe.PermissionError):
			doc.save(ignore_permissions=True)
		frappe.set_user(OWNER)
		doc = frappe.get_doc("Warehouse", name)
		doc.custom_width_mm = 1828.8
		doc.save(ignore_permissions=True)
		self.assertEqual([r.status for r in _requests(name)], ["Approved"])
		self.assertEqual(json.loads(frappe.db.get_value("Approval Request", _requests(name)[0].name, "payload"))["sizes"], {"widthMm": 1828.8})

	def test_a_bay_with_no_sizes_yet_can_be_given_them(self):
		name, _width = self._bay()
		frappe.db.set_value("Warehouse", name, {"custom_length_mm": 0, "custom_width_mm": 0, "custom_height_mm": 0})
		frappe.set_user(STAFF)
		bay = bay_api.update_bay("BSA-01", {"lengthMm": 12192, "widthMm": 1828.8, "heightMm": 1828.8})
		self.assertNotIn("approvalRequired", bay)
