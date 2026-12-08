import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, today

from dms_erp import document_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.finance import payment_entry_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api, purchase_invoice_api, receipt_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.warehouse.test_fixtures import ensure_company, make_bay, make_item, make_supplier

READY_BY = str(add_days(today(), 30))
FINANCE_USER = "purchase-flow-finance@example.com"
SALES_USER = "purchase-flow-sales@example.com"


def _user(email: str, role: str):
	if frappe.db.exists("User", email):
		return
	user = frappe.get_doc({"doctype": "User", "email": email, "first_name": role, "send_welcome_email": 0})
	user.insert(ignore_permissions=True)
	user.add_roles(role)


class TestPurchaseFlow(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.company = ensure_company()
		setup_catalog()
		setup_purchase()
		setup_pricing()
		cls.item = make_item("PFLOW-ITEM", "Vitrified")
		cls.supplier = make_supplier("Purchase Flow Supplier")
		make_bay("PF-01")
		make_bay("PF-02")
		cls.account = frappe.get_all("Account", filters={"company": cls.company, "root_type": "Expense", "is_group": 0}, pluck="name")[0]
		cls.cash = frappe.get_all("Account", filters={"company": cls.company, "account_type": "Cash", "is_group": 0}, pluck="name")[0]
		_user(FINANCE_USER, "DMS Finance")
		_user(SALES_USER, "DMS Sales")

	def tearDown(self):
		frappe.set_user("Administrator")

	def _po(self, qty: float = 100) -> tuple[str, str]:
		po = po_api.create_purchase_order(item=self.item, ordered_qty=qty, supplier=self.supplier, expected_ready_date=READY_BY)["id"]
		frappe.db.set_value("Purchase Order Item", {"parent": po}, "rate", 200)
		doc = frappe.get_doc("Purchase Order", po)
		doc.run_method("calculate_taxes_and_totals")
		doc.db_update()
		return po, doc.items[0].name

	def _receipt(self, po: str, line: str, qty: float = 100, bay: str = "PF-01", batch: str = "PFLOW-B1") -> dict:
		return receipt_api.create_purchase_receipt(po, [{"poItem": line, "qty": qty, "bay": bay, "batchNo": batch}])

	def test_receipt_enters_stock_only_on_submit_and_records_the_bays(self):
		po, line = self._po()
		receipt = receipt_api.create_purchase_receipt(
			po,
			[
				{"poItem": line, "qty": 60, "bay": "PF-01", "batchNo": "PFLOW-B1"},
				{"poItem": line, "qty": 40, "bay": "PF-02", "batchNo": "PFLOW-B1"},
			],
		)
		self.assertEqual(receipt["state"], "draft")
		self.assertEqual(flt(frappe.db.get_value("Purchase Order Item", line, "received_qty")), 0)
		with self.assertRaises(frappe.ValidationError):
			self._receipt(po, line, qty=1)  # one draft at a time

		submitted = receipt_api.submit_purchase_receipt(receipt["id"])
		self.assertEqual(submitted["state"], "submitted")
		self.assertEqual(flt(frappe.db.get_value("Purchase Order Item", line, "received_qty")), 100)
		allocation = frappe.get_doc("Bay Allocation", {"purchase_receipt": receipt["id"]})
		self.assertEqual((allocation.total_qty, len(allocation.lines)), (100, 2))
		self.assertIsNotNone(receipt_api.get_receipt_options(po)["reason"])
		# Already here, so there is nothing left for a pickup to collect.
		self.assertLessEqual(po_api.remaining_ready_qty_for_line(line, ready_qty=100), 0)

	def test_receipt_refuses_more_than_ordered_a_missing_bay_and_a_truck_on_the_way(self):
		po, line = self._po()
		for bad in ({"qty": 101, "bay": "PF-01"}, {"qty": 10, "bay": ""}):
			with self.assertRaises(frappe.ValidationError):
				receipt_api.create_purchase_receipt(po, [{"poItem": line, "batchNo": "PFLOW-B1", **bad}])
		frappe.get_doc(
			{"doctype": "Inward Truck", "supplier": self.supplier, "items": [{"item": self.item, "boxes": 100, "purchase_order": po}], "status": "Scheduled", "lr_number": "PF-LR"}
		).insert(ignore_permissions=True, ignore_mandatory=True)
		with self.assertRaises(frappe.ValidationError):
			self._receipt(po, line)

	def test_cancelled_receipt_releases_its_bays_and_can_be_amended(self):
		po, line = self._po()
		receipt = self._receipt(po, line)["id"]
		receipt_api.submit_purchase_receipt(receipt)
		document_api.cancel_document("Purchase Receipt", receipt, "Wrong count")
		self.assertFalse(frappe.db.exists("Bay Allocation", {"purchase_receipt": receipt}))

		amended = document_api.amend_document("Purchase Receipt", receipt)["name"]
		receipt_api.submit_purchase_receipt(amended)
		self.assertEqual(flt(frappe.db.get_value("Purchase Order Item", line, "received_qty")), 100)
		self.assertTrue(frappe.db.exists("Bay Allocation", {"purchase_receipt": amended}))

	def test_invoice_draft_from_order_then_submit(self):
		po, _line = self._po()
		draft = purchase_invoice_api.create_purchase_invoice("Purchase Order", po, expense_account=self.account)
		self.assertEqual((draft["state"], draft["netTotal"]), ("draft", 20000))
		self.assertIn(draft["id"], [r["id"] for r in purchase_invoice_api.list_purchase_invoices(status="Draft")["items"]])
		with self.assertRaises(frappe.ValidationError):
			purchase_invoice_api.create_purchase_invoice("Purchase Order", po, expense_account=self.account)
		with self.assertRaises(frappe.ValidationError):
			purchase_invoice_api.submit_purchase_invoice(draft["id"])  # no supplier bill number

		line = draft["items"][0]
		purchase_invoice_api.update_draft_purchase_invoice(
			draft["id"], [{"rowId": line["rowId"], "qty": 50, "rate": 200}], bill_no=f"BILL-{po}"
		)
		submitted = purchase_invoice_api.submit_purchase_invoice(draft["id"])
		self.assertEqual((submitted["state"], submitted["netTotal"]), ("submitted", 10000))
		blockers = document_api.get_document_actions("Purchase Order", po)["blockers"]
		self.assertEqual([b["name"] for b in blockers], [draft["id"]])

	def test_invoice_from_receipt_blocks_cancelling_the_receipt(self):
		po, line = self._po()
		receipt = self._receipt(po, line)["id"]
		receipt_api.submit_purchase_receipt(receipt)
		invoice = purchase_invoice_api.create_purchase_invoice("Purchase Receipt", receipt, bill_no=f"BILL-{receipt}", expense_account=self.account)
		purchase_invoice_api.submit_purchase_invoice(invoice["id"])
		with self.assertRaises(frappe.ValidationError):
			document_api.cancel_document("Purchase Receipt", receipt, "Billed already")

	def _invoice(self) -> str:
		po, _line = self._po()
		invoice = purchase_invoice_api.create_purchase_invoice("Purchase Order", po, bill_no=f"BILL-{po}", expense_account=self.account)
		return purchase_invoice_api.submit_purchase_invoice(invoice["id"])["id"]

	def test_payment_draft_submit_cancel_and_amend(self):
		invoice = self._invoice()
		total = flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"))
		draft = payment_entry_api.create_payment("Purchase Invoice", invoice, amount=5000, account=self.cash)
		self.assertEqual((draft["state"], draft["direction"], draft["allocations"][0]["amount"]), ("draft", "Pay", 5000))
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount")), total)
		self.assertEqual(payment_entry_api.get_payment_options("Purchase Invoice", invoice)["suggested"], total - 5000)
		with self.assertRaises(frappe.ValidationError):
			payment_entry_api.create_payment("Purchase Invoice", invoice, amount=total, account=self.cash)

		changed = payment_entry_api.update_draft_payment(draft["id"], amount=6000, account=self.cash)
		self.assertEqual((changed["amount"], changed["allocations"][0]["amount"]), (6000, 6000))
		payment_entry_api.submit_payment(draft["id"])
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount")), total - 6000)
		self.assertEqual([b["doctype"] for b in document_api.get_document_actions("Purchase Invoice", invoice)["blockers"]], ["Payment Entry"])

		document_api.cancel_document("Payment Entry", draft["id"], "Wrong amount")
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount")), total)
		amended = document_api.amend_document("Payment Entry", draft["id"])["name"]
		payment_entry_api.update_draft_payment(amended, amount=7000, account=self.cash)
		payment_entry_api.submit_payment(amended)
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount")), total - 7000)

	def test_advance_on_a_purchase_order(self):
		po, _line = self._po()
		draft = payment_entry_api.create_payment("Purchase Order", po, amount=1000, account=self.cash)
		payment_entry_api.submit_payment(draft["id"])
		self.assertEqual(flt(frappe.db.get_value("Purchase Order", po, "advance_paid")), 1000)

	def test_an_advance_on_the_order_leaves_only_the_balance_on_the_bill(self):
		po, _line = self._po()
		advance = payment_entry_api.create_payment("Purchase Order", po, amount=1000, account=self.cash)
		payment_entry_api.submit_payment(advance["id"])

		self.assertEqual(purchase_invoice_api.preview_purchase_invoice("Purchase Order", po)["advance"], 1000)
		draft = purchase_invoice_api.create_purchase_invoice("Purchase Order", po, bill_no=f"BILL-{po}", expense_account=self.account)
		self.assertEqual(draft["advance"], 1000)
		invoice = purchase_invoice_api.submit_purchase_invoice(draft["id"])

		self.assertAlmostEqual(invoice["outstanding"], invoice["total"] - 1000, delta=1)
		self.assertEqual(payment_entry_api.get_payment_options("Purchase Invoice", draft["id"])["suggested"], invoice["outstanding"])

	def test_warehouse_staff_see_a_receipt_without_its_rates(self):
		po, line = self._po()
		receipt = self._receipt(po, line)["id"]
		_user("pflow-warehouse@example.com", "DMS Warehouse")
		frappe.set_user("pflow-warehouse@example.com")

		shown = receipt_api.get_purchase_receipt(receipt)
		self.assertEqual((shown["showRates"], shown["grandTotal"], shown["lines"][0]["rate"]), (False, None, None))
		preview = receipt_api.preview_purchase_receipt(po)
		self.assertEqual((preview["showRates"], preview["netTotal"], preview["taxes"]), (False, None, []))

	def test_staff_amendment_of_a_payment_waits_for_approval(self):
		invoice = self._invoice()
		payment = payment_entry_api.create_payment("Purchase Invoice", invoice, amount=1000, account=self.cash)["id"]
		payment_entry_api.submit_payment(payment)
		frappe.set_user(FINANCE_USER)
		self.assertTrue(document_api.cancel_document("Payment Entry", payment, "Typed twice")["approvalRequired"])
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Payment Entry", payment, "docstatus"), 1)

	def test_sales_staff_cannot_pay_or_receive(self):
		po, line = self._po()
		frappe.set_user(SALES_USER)
		self.assertEqual(payment_entry_api.get_payment_options("Purchase Order", po), {"allowed": False})
		with self.assertRaises(frappe.PermissionError):
			payment_entry_api.create_payment("Purchase Order", po, amount=1, account=self.cash)
		with self.assertRaises(frappe.PermissionError):
			self._receipt(po, line)
