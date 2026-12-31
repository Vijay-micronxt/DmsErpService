import base64

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from dms_erp import print_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.purchase import po_api
from dms_erp.purchase.setup import setup_purchase
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)


class TestPrintApi(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_purchase()
		cls.supplier = make_supplier("Print Test Supplier")
		cls.dealer = make_dealer("Print Test Dealer & Sons")
		cls.billing_address, cls.shipping_address = make_dealer_addresses(cls.dealer)
		cls.item = make_item("PRINT-TEST-ITEM", "Vitrified")
		frappe.db.set_value("Item", cls.item, "custom_weight_per_box_kg", 25)
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, add_days(today(), -1))
		pricing_api.approve_price(item=cls.item, final_price=500, reason="Launch")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_a_document_prints_with_the_print_format_desk_has_for_its_doctype(self):
		# The point of the change: edit the format in Desk and the staff app's printout changes with it.
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=30, expected_ready_date=add_days(today(), 10), supplier=self.supplier
		)
		frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": "Print Test Desk Format",
				"doc_type": "Purchase Order",
				"module": "Purchase",
				"print_format_type": "Jinja",
				"custom_format": 1,
				"standard": "No",
				"html": "<div>DESK-EDITED {{ doc.name }} / {{ doc.supplier }}</div>",
			}
		).insert(ignore_permissions=True)
		frappe.make_property_setter(
			{"doctype": "Purchase Order", "doctype_or_field": "DocType", "property": "default_print_format", "value": "Print Test Desk Format"}
		)

		html = print_api.render_purchase_order_html(po["id"])

		self.assertIn(f"DESK-EDITED {po['id']} / {self.supplier}", html)

	def test_download_pdf_returns_a_pdf_and_only_for_printable_documents(self):
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=30, expected_ready_date=add_days(today(), 10), supplier=self.supplier
		)

		result = print_api.download_pdf("Purchase Order", po["id"])

		self.assertTrue(result["filename"].endswith(".pdf"))
		self.assertTrue(base64.b64decode(result["content"]).startswith(b"%PDF"))
		with self.assertRaises(frappe.PermissionError):
			print_api.download_pdf("User", "Administrator")

	def test_a_named_desk_print_format_can_be_asked_for(self):
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=30, expected_ready_date=add_days(today(), 10), supplier=self.supplier
		)
		frappe.get_doc(
			{
				"doctype": "Print Format",
				"name": "Print Test Named Format",
				"doc_type": "Purchase Order",
				"module": "Purchase",
				"print_format_type": "Jinja",
				"custom_format": 1,
				"standard": "No",
				"html": "<div>NAMED-FORMAT {{ doc.name }}</div>",
			}
		).insert(ignore_permissions=True)

		html = print_api.render_purchase_order_html(po["id"], print_format="Print Test Named Format")

		self.assertIn(f"NAMED-FORMAT {po['id']}", html)

	def test_with_no_default_format_set_the_standard_desk_layout_is_used_not_a_blank_page(self):
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=30, expected_ready_date=add_days(today(), 10), supplier=self.supplier
		)

		html = print_api.render_purchase_order_html(po["id"])

		self.assertIn(po["id"], html)
		self.assertIn("PRINT-TEST-ITEM", html)

	def test_a_staff_user_without_desk_print_permission_can_still_print(self):
		# DMS roles were never given read/print on every doctype in Desk; the staff-role check is the gate.
		po = po_api.create_purchase_order(
			item=self.item, ordered_qty=30, expected_ready_date=add_days(today(), 10), supplier=self.supplier
		)
		user = "print-test-staff@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc({"doctype": "User", "email": user, "first_name": "Print", "roles": [{"role": "DMS Purchase"}]}).insert(
				ignore_permissions=True
			)
		frappe.set_user(user)

		html = print_api.render_purchase_order_html(po["id"])

		self.assertIn(po["id"], html)
		self.assertEqual(frappe.session.user, user)

	def test_printing_requires_a_staff_role(self):
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			print_api.render_quotation_html("anything")

	def test_dealer_price_list_prints_only_the_dealers_own_rate(self):
		html = print_api.render_dealer_price_list_html(self.dealer)

		self.assertIn("Price List", html)
		self.assertIn("Prepared for", html)
		self.assertIn("Print Test Dealer &amp; Sons", html)
		# No item on this list has an approved MRP, so no MRP column is shown.
		self.assertNotIn("MRP / box", html)

	def test_a_draft_delivery_note_or_invoice_is_not_printable(self):
		for doctype, fn in (
			("Delivery Note", print_api.render_delivery_note_html),
			("Sales Invoice", print_api.render_sales_invoice_html),
			("Purchase Receipt", print_api.render_purchase_receipt_html),
			("Purchase Invoice", print_api.render_purchase_invoice_html),
			("Payment Entry", print_api.render_payment_entry_html),
		):
			draft = frappe.get_all(doctype, filters={"docstatus": 0}, limit=1, pluck="name")
			if draft:
				with self.assertRaises(frappe.DoesNotExistError):
					fn(draft[0])

	def test_purchase_invoice_and_payment_entry_are_printable_pdfs_too(self):
		for doctype in ("Material Request", "Purchase Receipt", "Purchase Invoice", "Payment Entry"):
			self.assertIn(doctype, print_api.PRINTABLE)
			self.assertIn(doctype, print_api.POSTED_ONLY)
