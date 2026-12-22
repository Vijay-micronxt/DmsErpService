import frappe

from dms_erp.catalog.tile_size import parse_size_mm


def execute():
	"""Give existing items the Tile Width and Height their Size already states. Written straight to the
	two columns: a full save would be refused by old items missing unrelated fields. Numbers already
	filled are left as they are."""
	rows = frappe.db.sql(
		"""select name, custom_size from `tabItem`
		where ifnull(custom_size, '') != '' and (ifnull(custom_width_mm, 0) = 0 or ifnull(custom_height_mm, 0) = 0)""",
		as_dict=True,
	)
	for row in rows:
		size = parse_size_mm(row.custom_size)
		if size:
			frappe.db.set_value(
				"Item", row.name, {"custom_width_mm": size[0], "custom_height_mm": size[1]}, update_modified=False
			)
