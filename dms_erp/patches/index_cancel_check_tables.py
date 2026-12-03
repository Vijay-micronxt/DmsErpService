"""Index the two columns the cancel and delete link checks scan without one.

Cancelling a Sales Invoice first asks "what is linked to this?" (Frappe's get_submitted_linked_docs, run by
the Desk on every Cancel click and not cached), and the real cancel and delete then ask again through
Frappe's cached dynamic-link lookup. Two of the lookups had no index to use, so each read a whole table:

- Serial and Batch Bundle.voucher_no: "which bundles belong to this voucher" is a full scan of ~117,000
  rows, the single largest part of the pre-cancel check. ERPNext indexes the bundle's voucher_type but not
  its voucher_no, and voucher_type alone is no use here (most bundles share a few types).
- GL Entry.against_voucher_type: `select distinct against_voucher_type` over ~122,000 rows. Frappe caches
  the answer for twelve hours, so it is paid by the first cancel or delete after a deploy, a cache clear or
  that expiry, which is what made the first one of a morning the slow one. (GL Entry.voucher_type needs
  nothing: it is already the first column of an index.)

Both are ERPNext's own fields, so they are indexed through a Property Setter (see patches/_indexes.py)."""

from dms_erp.patches._indexes import ensure_indexed

COLUMNS = (("Serial and Batch Bundle", "voucher_no"), ("GL Entry", "against_voucher_type"))


def execute():
	for doctype, fieldname in COLUMNS:
		ensure_indexed(doctype, fieldname)
