"""Shared test fixtures for the warehouse module's test_*.py files (not itself a
test module — no test_ prefix)."""

import frappe

from dms_erp.warehouse.bay_api import create_bay
from dms_erp.warehouse.setup import setup_warehouse


def ensure_company() -> str:
	company = frappe.defaults.get_global_default("company")
	if company:
		return company
	company = frappe.get_all("Company", limit=1, pluck="name")
	if company:
		frappe.db.set_default("company", company[0])
		return company[0]
	doc = frappe.get_doc({"doctype": "Company", "company_name": "Pacific Test Co", "default_currency": "INR", "abbr": "PTC"})
	doc.insert(ignore_permissions=True)
	frappe.db.set_default("company", doc.name)
	return doc.name


def make_item(item_code: str, item_group: str = "Vitrified", has_batch_no: int = 1) -> str:
	if frappe.db.exists("Item", item_code):
		frappe.delete_doc("Item", item_code, force=True, ignore_permissions=True)
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": item_code,
			"item_name": item_code,
			"item_group": item_group,
			"stock_uom": "Box",
			"is_stock_item": 1,
			"has_batch_no": has_batch_no,
			"create_new_batch": 0,
		}
	).insert(ignore_permissions=True)
	return item_code


def make_supplier(supplier_name: str) -> str:
	if frappe.db.exists("Supplier", supplier_name):
		return supplier_name
	frappe.get_doc({"doctype": "Supplier", "supplier_name": supplier_name, "supplier_group": "All Supplier Groups"}).insert(ignore_permissions=True)
	return supplier_name


TEST_CUSTOMER_GROUP = "DMS Test Dealers"


def _test_customer_group() -> str:
	# ERPNext v15 refuses a Customer in a group-type Customer Group, and the root
	# "All Customer Groups" is one -- every dealer-creating test failed in setUpClass
	# on a stock v15 site because of it. A leaf group under the root is all it needs.
	if not frappe.db.exists("Customer Group", TEST_CUSTOMER_GROUP):
		frappe.get_doc(
			{
				"doctype": "Customer Group",
				"customer_group_name": TEST_CUSTOMER_GROUP,
				"parent_customer_group": "All Customer Groups",
				"is_group": 0,
			}
		).insert(ignore_permissions=True)
	return TEST_CUSTOMER_GROUP


def make_dealer(customer_name: str) -> str:
	if frappe.db.exists("Customer", customer_name):
		return customer_name
	frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_group": _test_customer_group(),
			"territory": "All Territories",
		}
	).insert(ignore_permissions=True)
	return customer_name


def make_dealer_addresses(dealer: str) -> tuple[str, str]:
	"""BRD C.3.3 made customer_address/shipping_address_name mandatory on every
	Sales Order/Quotation; every test that creates one needs a real Billing +
	Shipping Address on file for its dealer first, same as a genuine staff
	caller would. Idempotent like make_dealer -- reuses an existing pair rather
	than creating duplicates when called again for the same dealer."""
	from dms_erp.sales.dealer_address_api import create_dealer_address

	existing = frappe.get_all(
		"Dynamic Link",
		filters={"link_doctype": "Customer", "link_name": dealer, "parenttype": "Address"},
		pluck="parent",
	)
	if existing:
		rows = frappe.get_all("Address", filters={"name": ["in", existing]}, fields=["name", "address_type"])
		billing = next((r.name for r in rows if r.address_type == "Billing"), None)
		shipping = next((r.name for r in rows if r.address_type == "Shipping"), None)
		if billing and shipping:
			return billing, shipping

	billing = create_dealer_address(
		dealer=dealer,
		address_type="Billing",
		address_line1="1 Test Billing St",
		city="Test City",
		state="Gujarat",
		pincode="360001",
		is_primary=True,
	)["id"]
	shipping = create_dealer_address(
		dealer=dealer,
		address_type="Shipping",
		address_line1="1 Test Shipping St",
		city="Test City",
		state="Gujarat",
		pincode="360001",
		is_primary=True,
	)["id"]
	return billing, shipping


def bay_size_kwargs(dimensions: str = "36x8", height_ft: float = 8) -> dict:
	"""create_bay's seven size arguments from the "LxW" feet shorthand the tests already use,
	with the agreed default gap, margins and clearance."""
	length_ft, width_ft = (float(v) for v in dimensions.split("x"))
	return {
		"length_mm": length_ft * 304.8,
		"width_mm": width_ft * 304.8,
		"height_mm": height_ft * 304.8,
		"slot_gap_mm": 100,
		"back_margin_boxes": 4,
		"front_margin_boxes": 5,
		"top_clearance_mm": 15,
	}


def make_bay(code: str, bay_type: str = "main", dimensions: str = "36x8", zone: str = "Z", row: str = "R1", categories=None, parent_warehouse: str | None = None, wall_of: str | None = None):
	ensure_company()
	setup_warehouse()
	if frappe.db.exists("Warehouse", {"custom_bay_code": code}):
		frappe.delete_doc("Warehouse", frappe.db.get_value("Warehouse", {"custom_bay_code": code}, "name"), force=True, ignore_permissions=True)

	parent = parent_warehouse or frappe.db.get_value("Warehouse", {"warehouse_name": "Pacific Main — Morbi"}, "name")
	return create_bay(
		code=code,
		bay_type=bay_type,
		parent_warehouse=parent,
		zone=zone,
		row=row,
		suitable_categories=categories,
		wall_of=wall_of,
		**bay_size_kwargs(dimensions),
	)


def keep_drafts(test):
	"""For the Tally import tests that look at the drafts the pull makes: "Submit automatically" is on by
	default, which would submit them (needing real stock and ledgers) before the test could look. Tests of
	the auto-submit itself are in test_tally_autosubmit."""
	from unittest.mock import patch

	patcher = patch("dms_erp.warehouse.tally_settings.auto_submit_types", return_value=set())
	patcher.start()
	test.addCleanup(patcher.stop)
