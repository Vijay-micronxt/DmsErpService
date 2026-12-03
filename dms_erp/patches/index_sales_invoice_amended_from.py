"""Index Sales Invoice.amended_from.

Frappe asks "is any invoice amended from this one?" when an invoice is deleted or cancelled, and the column
has no index in ERPNext, so every such question reads the whole invoice table. On a migrated site (17,000
invoices) that was about 1.7 s a lookup and over 3 s to delete one invoice. ERPNext's own field, so this
goes through a Property Setter (see patches/_indexes.py) rather than our own field definition."""

from dms_erp.patches._indexes import ensure_indexed


def execute():
	ensure_indexed("Sales Invoice", "amended_from")
