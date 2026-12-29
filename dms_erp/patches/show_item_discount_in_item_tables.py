"""Show Price and Discount (%) in the items table of a Quotation and a Sales Order, beside Rate.

ERPNext lists only Item, Qty, Rate and Amount there, so a per-line discount sat inside each row's edit form
and staff could not see or change it across a document at a glance, as they can in the staff app.
"""

from dms_erp.sales.setup import show_item_discount_in_item_tables


def execute():
	show_item_discount_in_item_tables()
