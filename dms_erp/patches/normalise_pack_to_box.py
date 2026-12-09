"""BRD C.1.3 / F.3.2: Box is the one stock UOM, with pieces as a conversion. The Tally import left
"3MM-Tile Spacers (100/Pkt)" in a unit of its own ("Pack"), so every screen printed "5 Pack" and
totals read "76 Box + 3 Pack".

ERPNext refuses to change an item's stock UOM once it has stock entries, so this relabels the
rows by hand. That is safe only because Pack and Box both have a factor of 1 against the stock UOM:
no quantity changes, only the unit name stored beside it.
"""

import frappe

TARGET = "Box"
SOURCE = "Pack"


def execute():
	if not frappe.db.exists("UOM", TARGET):
		return
	items = frappe.get_all("Item", filters={"stock_uom": SOURCE}, pluck="name")
	for item in items:
		_relabel(item)
	frappe.clear_cache()


def _relabel(item: str):
	# Only tables that carry both the item and a unit column; found from the schema so a table added
	# later by ERPNext is not silently missed.
	columns = frappe.db.sql(
		"""
		select table_name, column_name from information_schema.columns
		where table_schema = database() and column_name in ('stock_uom', 'uom')
		""",
		as_dict=True,
	)
	by_table: dict[str, list[str]] = {}
	for row in columns:
		by_table.setdefault(row.table_name, []).append(row.column_name)
	for table, unit_columns in by_table.items():
		item_column = "item" if table == "tabBatch" else "item_code"
		if not frappe.db.has_column(table[3:], item_column):
			continue
		for column in unit_columns:
			frappe.db.sql(
				f"update `{table}` set `{column}` = %s where `{item_column}` = %s and `{column}` = %s",
				(TARGET, item, SOURCE),
			)

	for row in frappe.get_all("UOM Conversion Detail", filters={"parent": item, "uom": SOURCE}, pluck="name"):
		frappe.db.delete("UOM Conversion Detail", row)
	if not frappe.db.exists("UOM Conversion Detail", {"parent": item, "uom": TARGET}):
		frappe.get_doc(
			{
				"doctype": "UOM Conversion Detail",
				"parent": item,
				"parenttype": "Item",
				"parentfield": "uoms",
				"uom": TARGET,
				"conversion_factor": 1,
				"idx": 1,
			}
		).db_insert()
	frappe.db.set_value("Item", item, "stock_uom", TARGET, update_modified=False)
