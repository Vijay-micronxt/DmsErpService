"""Which bays take a tile is now decided by floor against stand (tiles under the interlock size go to floor bays, a
size a stand row lists goes to stand bays), not by naming series letters, so the two rules the client was seeded
with ("tiles under 3 ft" and "lots of 50 boxes or fewer", both C and D only) are retired. Only a row that still has
exactly the seeded values is removed: a rule the client edited, or added themselves, is theirs and stays."""

import frappe

from dms_erp.warehouse.bay_config import RETIRED_SERIES_RULES


def execute():
	for name, tiles_under, lot_up_to, series in RETIRED_SERIES_RULES:
		row = frappe.db.get_value(
			"Bay Configuration", {"config_name": name, "applies_to": "series rule"}, ["name", "tiles_under_mm", "lot_up_to_boxes", "series"], as_dict=True
		)
		if row and (row.tiles_under_mm or None) == tiles_under and (row.lot_up_to_boxes or None) == lot_up_to and (row.series or "").strip() == series:
			frappe.delete_doc("Bay Configuration", row.name, force=True, ignore_permissions=True)
