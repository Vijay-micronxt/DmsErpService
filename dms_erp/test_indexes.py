import frappe
from frappe.tests.utils import FrappeTestCase

from dms_erp.patches import index_cancel_check_tables, index_sales_invoice_amended_from
from dms_erp.patches._indexes import has_index


class _IndexPatchTest(FrappeTestCase):
	"""A patch that indexes an ERPNext field must build the index once and keep it through `bench migrate`
	(which drops any index the field's metadata does not ask for)."""

	def _setters(self, doctype, fieldname):
		return frappe.get_all(
			"Property Setter",
			filters={"doc_type": doctype, "field_name": fieldname, "property": "search_index"},
			fields=["name", "value"],
		)

	def _check(self, doctype, fieldname, run_patch):
		table = f"tab{doctype}"
		# the state of a site before the patch: no index and nothing asking for one
		frappe.db.sql_ddl(f"alter table `{table}` drop index if exists `{fieldname}`")
		frappe.db.sql_ddl(f"alter table `{table}` drop index if exists `{fieldname}_index`")
		for setter in self._setters(doctype, fieldname):
			frappe.delete_doc("Property Setter", setter.name, force=True, ignore_permissions=True)
		frappe.clear_cache(doctype=doctype)
		self.assertFalse(has_index(doctype, fieldname))

		run_patch()
		run_patch()  # running it again changes nothing

		self.assertTrue(has_index(doctype, fieldname))
		self.assertEqual([s.value for s in self._setters(doctype, fieldname)], ["1"])  # one setter, not one per run
		# `bench migrate` syncs the table to its metadata and drops any index the metadata does not ask for
		frappe.db.updatedb(doctype)
		self.assertTrue(has_index(doctype, fieldname))


class TestSalesInvoiceAmendedFromIndex(_IndexPatchTest):
	"""Deleting an invoice asks which invoices were amended from it; unindexed, that reads the whole table."""

	def test_the_patch_indexes_it_once_and_the_index_outlives_a_migrate(self):
		self._check("Sales Invoice", "amended_from", index_sales_invoice_amended_from.execute)


class TestCancelCheckIndexes(_IndexPatchTest):
	"""The link checks run on cancel and delete scan these two columns."""

	def test_the_bundle_voucher_no_is_indexed_once_and_kept(self):
		self._check("Serial and Batch Bundle", "voucher_no", index_cancel_check_tables.execute)

	def test_the_gl_entry_against_voucher_type_is_indexed_once_and_kept(self):
		self._check("GL Entry", "against_voucher_type", index_cancel_check_tables.execute)

	def test_the_patch_covers_exactly_these_two_columns(self):
		self.assertEqual(
			set(index_cancel_check_tables.COLUMNS),
			{("Serial and Batch Bundle", "voucher_no"), ("GL Entry", "against_voucher_type")},
		)


class TestApprovalRequestReferenceIndex(FrappeTestCase):
	"""Approval Request is the app's one Dynamic Link field. When any document is cancelled or deleted Frappe asks
	each Dynamic Link table "is this document referenced here?", filtering on reference_name, so an unindexed
	one is read in full every time."""

	def test_the_reference_name_field_asks_for_an_index_and_the_table_has_it(self):
		field = frappe.get_meta("Approval Request").get_field("reference_name")
		self.assertEqual(field.fieldtype, "Dynamic Link")
		self.assertTrue(field.search_index)
		self.assertTrue(has_index("Approval Request", "reference_name"))  # present once the site has migrated
