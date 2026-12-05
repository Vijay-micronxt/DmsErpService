import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.purchase import pickup_planner_api


class TestPickupPlannerList(FrappeTestCase):
	@staticmethod
	def _insert(doctype, created, **values):
		"""A record as the list reads it. Forced past validation: what goes on a run or a plan is
		covered by their own tests, this one is about the order and filtering of the joined list."""
		doc = frappe.get_doc({"doctype": doctype, "status": "Draft", **values})
		doc.flags.ignore_validate = True
		doc.flags.ignore_mandatory = True
		doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		frappe.db.set_value(doctype, doc.name, "creation", created, update_modified=False)
		return doc.name

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.old_run = cls._insert("Pickup Run", "2099-01-01 10:00:00", supplier="ZZPLANNER One", vehicle_type="ZZ Truck")
		cls.plan = cls._insert(
			"Route Plan",
			"2099-01-02 10:00:00",
			transporter="ZZ Transporter",
			stops=[{"sequence_no": 1, "supplier": "ZZPLANNER Two"}, {"sequence_no": 2, "supplier": "ZZPLANNER Three"}],
		)
		cls.new_run = cls._insert("Pickup Run", "2099-01-03 10:00:00", supplier="ZZPLANNER Four", vehicle_type="ZZ Truck")

	def _ids(self, **params):
		page = pickup_planner_api.list_pickups(**params)
		return [(i["kind"], (i.get("run") or i.get("plan"))["id"]) for i in page["items"]], page["total"]

	def test_both_kinds_come_in_one_list_newest_first(self):
		ids, total = self._ids(search="ZZPLANNER")
		self.assertEqual(ids, [("run", self.new_run), ("route", self.plan), ("run", self.old_run)])
		self.assertEqual(total, 3)

	def test_paging_runs_across_both_kinds(self):
		self.assertEqual(self._ids(search="ZZPLANNER", limit=2, offset=1), ([("route", self.plan), ("run", self.old_run)], 3))

	def test_a_route_plan_is_found_by_a_stop_supplier_and_filtered_by_status(self):
		self.assertEqual(self._ids(search="ZZPLANNER Three"), ([("route", self.plan)], 1))
		self.assertEqual(self._ids(search="ZZPLANNER Three", status="Completed"), ([], 0))
