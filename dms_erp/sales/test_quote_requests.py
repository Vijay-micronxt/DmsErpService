from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.approvals import api as approvals_api
from dms_erp.auth import utils as auth_utils
from dms_erp.auth.dealer_api import _dealer_portal_user
from dms_erp.catalog import dealer_catalog_api
from dms_erp.catalog.setup import setup_catalog
from dms_erp.pricing import api as pricing_api
from dms_erp.pricing.setup import setup_pricing
from dms_erp.sales import dealer_portal_api, discounts, inquiry_api, quotation_api
from dms_erp.sales.setup import setup_sales
from dms_erp.setup.permissions import setup_permissions
from dms_erp.warehouse.test_fixtures import (
	ensure_company,
	make_dealer,
	make_dealer_addresses,
	make_item,
	make_supplier,
)

ACCOUNTS_USER = "quote.accounts@test.example"
PURCHASE_USER = "quote.purchase@test.example"


def _staff(email, role):
	if not frappe.db.exists("User", email):
		frappe.get_doc({"doctype": "User", "email": email, "first_name": role, "send_welcome_email": 0}).insert(ignore_permissions=True)
	frappe.get_doc("User", email).add_roles(role)
	return email


def _notices(user, document_name):
	return frappe.get_all("Notification Log", filters={"for_user": user, "document_name": document_name}, pluck="subject")


class TestQuoteRequestAndShortfall(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		ensure_company()
		setup_catalog()
		setup_pricing()
		setup_sales()
		setup_permissions()
		cls.supplier = make_supplier("Quote Request Test Supplier")
		cls.dealer = make_dealer("Quote Request Test Dealer")
		cls.dealer_user = _dealer_portal_user(cls.dealer)
		make_dealer_addresses(cls.dealer)
		cls.item = make_item("QR-TEST-ITEM", "Vitrified")
		dealer_catalog_api.set_product_visibility(cls.dealer, cls.item, True)
		pricing_api.ensure_price_record(cls.item, cls.supplier, 300, 20, "2026-08-01")
		pricing_api.approve_price(item=cls.item, final_price=360, reason="Launch")
		cls.accounts = _staff(ACCOUNTS_USER, "Accounts User")
		cls.purchase = _staff(PURCHASE_USER, "DMS Purchase")

	def tearDown(self):
		frappe.set_user("Administrator")

	def _enquiry(self, boxes=5):
		frappe.set_user(self.dealer_user)
		return dealer_portal_api.raise_inquiries(items=[{"item": self.item, "qty": 0, "enteredBoxes": boxes}])["enquiry"]

	def _drafts(self, inquiry):
		return frappe.get_all("Quotation", filters={"custom_inquiry": inquiry}, fields=["name", "docstatus"])

	def test_asking_for_a_quotation_makes_one_draft_and_tells_accounts(self):
		inquiry = self._enquiry()
		dealer_portal_api.request_quotation(inquiry)
		dealer_portal_api.request_quotation(inquiry)
		frappe.set_user("Administrator")
		drafts = self._drafts(inquiry)
		self.assertEqual([d.docstatus for d in drafts], [0])
		notices = _notices(self.accounts, drafts[0].name)
		self.assertEqual(len(notices), 1)
		self.assertIn("ready to review", notices[0])
		quotation = frappe.get_doc("Quotation", drafts[0].name)
		self.assertEqual(quotation.items[0].rate, 360)
		self.assertEqual(inquiry_api.get_inquiry(inquiry)["draftQuotation"], quotation.name)

	def test_the_dealer_is_never_shown_the_draft(self):
		inquiry = self._enquiry()
		dealer_portal_api.request_quotation(inquiry)
		draft = self._drafts(inquiry)[0].name
		seen = [dealer_portal_api.get_my_inquiry(inquiry), dealer_portal_api.list_my_inquiries(limit=50)]
		for payload in seen:
			text = frappe.as_json(payload)
			self.assertNotIn(draft, text)
			self.assertNotIn("draftQuotation", text)

	def test_accounts_can_edit_and_submit_the_draft(self):
		inquiry = self._enquiry()
		dealer_portal_api.request_quotation(inquiry)
		draft = self._drafts(inquiry)[0].name
		frappe.set_user(self.accounts)
		quotation_api.update_quotation_line_qty(draft, self.item, 7)
		quotation_api.submit_draft_quotation(draft)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Quotation", draft, "docstatus"), 1)

	def test_a_discount_on_the_draft_waits_for_management(self):
		inquiry = self._enquiry()
		dealer_portal_api.request_quotation(inquiry)
		draft = self._drafts(inquiry)[0].name
		frappe.set_user("Administrator")
		frappe.db.set_single_value("DMS Sales Settings", "discount_approval_threshold_pct", 0)
		frappe.db.set_value("Quotation Item", {"parent": draft}, "discount_percentage", 3)
		frappe.set_user(self.accounts)
		queued = quotation_api.submit_draft_quotation(draft)
		self.assertTrue(queued["approvalRequired"])
		with self.assertRaises(frappe.ValidationError):
			quotation_api.submit_draft_quotation(draft)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Quotation", draft, "docstatus"), 0)
		request = queued["approval"]["id"]
		# Raised after the request: the approval does not cover it.
		frappe.db.set_value("Quotation Item", {"parent": draft}, "discount_percentage", 9)
		frappe.db.savepoint("before_refused_approval")
		with self.assertRaises(frappe.ValidationError):
			approvals_api.decide_approval(request, "Approved")
		frappe.db.rollback(save_point="before_refused_approval")  # as the failed request would
		frappe.db.set_value("Quotation Item", {"parent": draft}, "discount_percentage", 3)
		approvals_api.decide_approval(request, "Approved")
		quotation = frappe.get_doc("Quotation", draft)
		self.assertEqual((quotation.docstatus, quotation.items[0].discount_percentage), (1, 3))

	def test_a_draft_that_cannot_be_made_still_reaches_accounts(self):
		inquiry = self._enquiry()
		with patch("dms_erp.sales.utils.default_billing_shipping_for", return_value=(None, None)):
			self.assertEqual(dealer_portal_api.request_quotation(inquiry), {"flagged": 1})
		frappe.set_user("Administrator")
		self.assertEqual(self._drafts(inquiry), [])
		self.assertIn("address", _notices(self.accounts, inquiry)[0])

	def test_a_failure_while_drafting_does_not_lose_the_request(self):
		inquiry = self._enquiry()
		with patch("dms_erp.sales.quotation_api._create_quotation", side_effect=RuntimeError("boom")):
			self.assertEqual(dealer_portal_api.request_quotation(inquiry), {"flagged": 1})
		frappe.set_user("Administrator")
		self.assertTrue(frappe.db.get_value("Inquiry", inquiry, "dealer_requested_quote"))
		self.assertNotIn("boom", _notices(self.accounts, inquiry)[0])

	def test_purchase_is_told_how_much_to_check_with_the_factory(self):
		inquiry = self._enquiry(boxes=500)  # the item holds no stock
		frappe.set_user("Administrator")
		notices = _notices(self.purchase, inquiry)
		self.assertEqual(len(notices), 1)
		self.assertIn("Check with factory", notices[0])
		frappe.set_user(self.dealer_user)
		self.assertEqual(dealer_portal_api.get_my_inquiry(inquiry)["items"][0]["factoryCheckBoxes"], 500)


class TestAccountsSignIn(FrappeTestCase):
	def test_accounts_staff_sign_in_as_finance_without_becoming_a_dms_role(self):
		user = _staff(ACCOUNTS_USER, "Accounts User")
		profile = auth_utils.build_user_profile(user)
		self.assertEqual((profile["primary_role"], profile["app_roles"]), ("finance", ["finance"]))
		self.assertEqual(auth_utils.resolve_app_roles(["Accounts User"]), [])
		self.assertEqual(auth_utils.resolve_session_roles(["Accounts User", "DMS Sales"]), ["sales"])


class TestDiscountPresets(FrappeTestCase):
	def test_the_setting_is_read_in_order_and_junk_is_skipped(self):
		self.assertEqual(discounts.parse_presets("2, 3%, 5; 3, x, 0, 120, 7.5"), [2, 3, 5, 7.5])

	def test_an_empty_setting_falls_back_to_the_default(self):
		frappe.db.set_single_value("DMS Sales Settings", "discount_presets", "")
		self.assertEqual(discounts.list_discount_presets(), [2, 3, 5])
		frappe.db.set_single_value("DMS Sales Settings", "discount_presets", "4, 8")
		self.assertEqual(discounts.list_discount_presets(), [4, 8])
