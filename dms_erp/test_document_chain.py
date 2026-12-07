import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, today

from dms_erp import document_api, document_chain
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api, purchase_invoice_api, requirement_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.sales.setup import setup_sales
from dms_erp.warehouse.test_fixtures import ensure_company, make_item, make_supplier

READY_BY = str(add_days(today(), 30))
SALES_USER = "chain-sales@example.com"
OUTSIDER = "chain-outsider@example.com"


def _user(email: str, role: str | None):
	if frappe.db.exists("User", email):
		return
	user = frappe.get_doc({"doctype": "User", "email": email, "first_name": "Chain", "send_welcome_email": 0})
	user.insert(ignore_permissions=True)
	if role:
		user.add_roles(role)


class TestDocumentChain(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		setup_catalog()
		setup_purchase()
		setup_sales()
		setup_pricing()
		cls.item = make_item("CHAIN-ITEM", "Vitrified")
		cls.supplier = make_supplier("Chain Supplier")
		cls.warehouse = frappe.get_all("Warehouse", filters={"company": cls.company, "is_group": 0}, pluck="name")[0]
		frappe.db.set_single_value("Stock Settings", "default_warehouse", cls.warehouse)
		cls.account = frappe.get_all("Account", filters={"company": cls.company, "root_type": "Expense", "is_group": 0}, pluck="name")[0]
		_user(SALES_USER, "DMS Sales")
		_user(OUTSIDER, None)

	def tearDown(self):
		frappe.set_user("Administrator")

	def _inquiry(self) -> str:
		doc = frappe.get_doc(
			{"doctype": "Inquiry", "date": today(), "status": "Open", "source": "Phone", "items": [{"item": self.item, "qty": 40}]}
		)
		doc.flags.ignore_mandatory = True
		return doc.insert(ignore_permissions=True).name

	def _requirement(self, qty: float = 50, **kwargs) -> dict:
		return requirement_api.create_requirement([{"item": self.item, "qty": qty}], required_by=READY_BY, **kwargs)

	def _names(self, doctype: str, name: str) -> dict:
		return {(d["doctype"], d["name"]): d["relation"] for d in document_chain.get_document_chain(doctype, name)["documents"]}

	def test_requirement_is_ordered_in_parts_and_counts_draft_orders(self):
		requirement = self._requirement(50)
		self.assertEqual((requirement["status"], requirement["lines"][0]["pendingQty"]), ("Pending", 50))
		line = requirement["lines"][0]["id"]

		requirement_api.order_requirement(requirement["id"], READY_BY, self.supplier, [{"id": line, "qty": 20}], submit=False)
		after_draft = requirement_api.get_requirement(requirement["id"])
		self.assertEqual((after_draft["lines"][0]["draftOrderQty"], after_draft["lines"][0]["pendingQty"]), (20, 30))

		order = requirement_api.order_requirement(requirement["id"], READY_BY, self.supplier)
		self.assertEqual(flt(frappe.db.get_value("Purchase Order Item", {"parent": order["id"]}, "qty")), 30)
		after = requirement_api.get_requirement(requirement["id"])
		self.assertEqual(after["status"], "Partially Ordered")
		self.assertEqual(len(after["purchaseOrders"]), 2)
		with self.assertRaises(frappe.ValidationError):
			requirement_api.order_requirement(requirement["id"], READY_BY, self.supplier)

	def test_order_from_an_inquiry_records_a_requirement_only_when_submitted(self):
		inquiry = self._inquiry()
		order = po_api.create_purchase_order(
			item=self.item, ordered_qty=40, supplier=self.supplier, expected_ready_date=READY_BY, source_inquiry=inquiry, submit=False
		)["id"]
		self.assertFalse(frappe.db.exists("Material Request", {"custom_source_inquiry": inquiry}))

		po_api.submit_draft_purchase_order(order)
		requirement = frappe.db.get_value("Purchase Order Item", {"parent": order}, "material_request")
		self.assertEqual(frappe.db.get_value("Material Request", requirement, "custom_source_inquiry"), inquiry)
		self.assertEqual(requirement_api.get_requirement(requirement)["status"], "Ordered")

		chain = self._names("Purchase Order", order)
		self.assertEqual(chain[("Inquiry", inquiry)], "before")
		self.assertEqual(chain[("Material Request", requirement)], "before")

	def test_a_plain_order_records_no_requirement(self):
		order = po_api.create_purchase_order(item=self.item, ordered_qty=5, supplier=self.supplier, expected_ready_date=READY_BY)["id"]
		self.assertFalse(frappe.db.get_value("Purchase Order Item", {"parent": order}, "material_request"))

	def test_chain_reads_forward_and_backward_without_siblings(self):
		requirement = self._requirement(10)
		order = requirement_api.order_requirement(requirement["id"], READY_BY, self.supplier)["id"]
		frappe.db.set_value("Purchase Order Item", {"parent": order}, "rate", 100)
		invoice = purchase_invoice_api.create_purchase_invoice("Purchase Order", order, expense_account=self.account)["id"]

		forward = self._names("Material Request", requirement["id"])
		self.assertEqual(forward[("Material Request", requirement["id"])], "current")
		self.assertEqual((forward[("Purchase Order", order)], forward[("Purchase Invoice", invoice)]), ("after", "after"))

		backward = self._names("Purchase Invoice", invoice)
		self.assertEqual((backward[("Purchase Order", order)], backward[("Material Request", requirement["id"])]), ("before", "before"))

	def test_an_invoice_shows_the_receipt_made_beside_it_from_the_same_order(self):
		order = po_api.create_purchase_order(item=self.item, ordered_qty=5, supplier=self.supplier, expected_ready_date=READY_BY)["id"]
		frappe.db.set_value("Purchase Order Item", {"parent": order}, "rate", 100)
		invoice = purchase_invoice_api.create_purchase_invoice("Purchase Order", order, expense_account=self.account)["id"]
		receipt = frappe.get_doc(
			{"doctype": "Purchase Receipt", "supplier": self.supplier, "company": self.company, "items": [{"item_code": self.item, "qty": 5, "rate": 100, "warehouse": self.warehouse, "purchase_order": order}]}
		)
		receipt.flags.ignore_mandatory = True
		receipt.insert(ignore_permissions=True)

		from_invoice = self._names("Purchase Invoice", invoice)
		self.assertEqual(from_invoice[("Purchase Receipt", receipt.name)], "before")
		from_receipt = self._names("Purchase Receipt", receipt.name)
		self.assertEqual(from_receipt[("Purchase Invoice", invoice)], "after")

	def test_requirement_cannot_be_cancelled_while_ordered_and_can_be_amended(self):
		requirement = self._requirement(10)["id"]
		order = requirement_api.order_requirement(requirement, READY_BY, self.supplier, submit=False)["id"]
		with self.assertRaises(frappe.ValidationError):
			document_api.cancel_document("Material Request", requirement, "Not needed")

		po_api.delete_draft_purchase_order(order)
		document_api.cancel_document("Material Request", requirement, "Not needed")
		self.assertEqual(requirement_api.get_requirement(requirement)["status"], "Cancelled")
		amended = document_api.amend_document("Material Request", requirement)
		self.assertEqual(amended["lines"][0]["qty"], 10)
		document_api.save_amendment("Material Request", amended["name"], [{"rowId": amended["lines"][0]["rowId"], "item": self.item, "qty": 12, "rate": 0}])
		document_api.submit_amendment("Material Request", amended["name"])
		self.assertEqual(requirement_api.get_requirement(amended["name"])["lines"][0]["qty"], 12)

	def test_sales_may_raise_but_not_order_and_outsiders_see_nothing(self):
		frappe.set_user(SALES_USER)
		requirement = self._requirement(8, inquiry=self._inquiry())
		self.assertEqual(frappe.session.user, SALES_USER)
		self.assertEqual(requirement["raisedBy"], SALES_USER)
		with self.assertRaises(frappe.PermissionError):
			requirement_api.order_requirement(requirement["id"], READY_BY, self.supplier)

		frappe.set_user(OUTSIDER)
		with self.assertRaises(frappe.PermissionError):
			document_chain.get_document_chain("Material Request", requirement["id"])
		with self.assertRaises(frappe.PermissionError):
			requirement_api.list_requirements()

	def test_list_finds_a_requirement_by_item_and_status(self):
		requirement = self._requirement(7)["id"]
		found = requirement_api.list_requirements(search="CHAIN-ITEM", status="Pending", limit=100)
		self.assertIn(requirement, [r["id"] for r in found["items"]])
		self.assertEqual(requirement_api.list_requirements(search="no-such-text-zzq")["total"], 0)
