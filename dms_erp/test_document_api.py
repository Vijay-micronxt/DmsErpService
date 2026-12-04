import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp import document_api
from dms_erp.approvals import api as approvals_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.warehouse.test_fixtures import ensure_company, make_item, make_supplier

PURCHASE_USER = "document-api-purchase@example.com"
SALES_USER = "document-api-sales@example.com"
READY_BY = str(add_days(today(), 30))


def _user(email: str, role: str):
	if frappe.db.exists("User", email):
		return
	user = frappe.get_doc({"doctype": "User", "email": email, "first_name": role, "send_welcome_email": 0})
	user.insert(ignore_permissions=True)
	user.add_roles(role)


class TestDocumentApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_purchase()
		setup_pricing()
		cls.item = make_item("DOC-API-ITEM", "Vitrified")
		cls.supplier = make_supplier("Document API Supplier")
		_user(PURCHASE_USER, "DMS Purchase")
		_user(SALES_USER, "DMS Sales")

	def tearDown(self):
		frappe.set_user("Administrator")

	def _po(self) -> str:
		return po_api.create_purchase_order(item=self.item, ordered_qty=100, supplier=self.supplier, expected_ready_date=READY_BY)["id"]

	def _lines(self, amendment: dict, **changes) -> list[dict]:
		return [{"rowId": r["rowId"], "item": r["item"], "qty": r["qty"], "rate": r["rate"], **changes} for r in amendment["lines"]]

	def test_staff_cancel_waits_for_approval_then_cancels(self):
		po = self._po()
		frappe.set_user(PURCHASE_USER)
		result = document_api.cancel_document("Purchase Order", po, "Wrong supplier")
		self.assertTrue(result["approvalRequired"])
		self.assertEqual(frappe.db.get_value("Purchase Order", po, "docstatus"), 1)
		self.assertEqual(document_api.get_document_actions("Purchase Order", po)["pending"]["action"], "cancel")
		with self.assertRaises(frappe.ValidationError):
			document_api.cancel_document("Purchase Order", po, "Asking twice")

		frappe.set_user("Administrator")
		self.assertEqual(approvals_api.preview_approval(result["approval"]["id"])["kind"], "cancel")
		approvals_api.decide_approval(result["approval"]["id"], "Approved")
		self.assertEqual(frappe.db.get_value("Purchase Order", po, "docstatus"), 2)

	def test_management_cancels_at_once(self):
		po = self._po()
		self.assertTrue(document_api.cancel_document("Purchase Order", po, "Duplicate")["cancelled"])
		self.assertEqual(frappe.db.get_value("Purchase Order", po, "docstatus"), 2)

	def test_amendment_is_edited_then_submitted_after_approval(self):
		po = self._po()
		document_api.cancel_document("Purchase Order", po, "Quantity was wrong")

		frappe.set_user(PURCHASE_USER)
		amendment = document_api.amend_document("Purchase Order", po)
		self.assertEqual(amendment["amendedFrom"], po)
		self.assertEqual(document_api.amend_document("Purchase Order", po)["name"], amendment["name"])
		saved = document_api.save_amendment("Purchase Order", amendment["name"], self._lines(amendment, qty=60, rate=250))
		self.assertEqual(saved["netTotal"], 15000)

		result = document_api.submit_amendment("Purchase Order", amendment["name"])
		self.assertTrue(result["approvalRequired"])
		with self.assertRaises(frappe.ValidationError):
			document_api.save_amendment("Purchase Order", amendment["name"], self._lines(amendment, qty=1))
		with self.assertRaises(frappe.ValidationError):
			document_api.discard_amendment("Purchase Order", amendment["name"])

		frappe.set_user("Administrator")
		preview = approvals_api.preview_approval(result["approval"]["id"])
		self.assertEqual(preview["kind"], "amendment")
		self.assertEqual(preview["after"][0]["qty"], 60)
		approvals_api.decide_approval(result["approval"]["id"], "Approved")
		self.assertEqual(frappe.db.get_value("Purchase Order", amendment["name"], "docstatus"), 1)

	def test_discarding_an_amendment_allows_amending_again(self):
		po = self._po()
		document_api.cancel_document("Purchase Order", po, "Mistake")
		amendment = document_api.amend_document("Purchase Order", po)
		self.assertTrue(document_api.discard_amendment("Purchase Order", amendment["name"])["discarded"])
		self.assertIsNone(document_api.get_document_actions("Purchase Order", po)["amendment"])

	def test_reason_role_and_state_are_checked(self):
		po = self._po()
		with self.assertRaises(frappe.ValidationError):
			document_api.cancel_document("Purchase Order", po, "  ")
		with self.assertRaises(frappe.ValidationError):
			document_api.amend_document("Purchase Order", po)
		with self.assertRaises(frappe.ValidationError):
			document_api.get_document_actions("User", "Administrator")
		frappe.set_user(SALES_USER)
		with self.assertRaises(frappe.PermissionError):
			document_api.cancel_document("Purchase Order", po, "Not mine to cancel")
