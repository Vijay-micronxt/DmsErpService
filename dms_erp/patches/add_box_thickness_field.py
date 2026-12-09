"""Give existing sites the Item's Box Thickness field.

A bay's capacity has to be worked out from the item being stored: tile width decides the slots along the
bay, box thickness how many boxes stand across it. Tile width was already on the item; box thickness was
not, so every capacity was worked out for a 1 inch box. New sites get the field from setup_catalog; this
is for the sites that already ran it."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from dms_erp.catalog.setup import CUSTOM_FIELDS


def execute():
	field = next(f for f in CUSTOM_FIELDS["Item"] if f["fieldname"] == "custom_box_thickness_mm")
	create_custom_fields({"Item": [field]}, ignore_validate=True)
	frappe.clear_cache(doctype="Item")
