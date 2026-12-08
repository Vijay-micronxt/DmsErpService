"""Inward Truck and Bay Allocation used to hold one item each. Their item, batch and order move into
rows so records made before the change still show what they carried. The old columns stay in the
tables untouched, and running this again changes nothing."""

import frappe


def execute():
	if frappe.db.has_column("Inward Truck", "item"):
		for truck in frappe.db.sql(
			"""select t.name, t.item, t.boxes, t.batch_no, t.purchase_order, t.purchase_order_item
			from `tabInward Truck` t
			where ifnull(t.item, '') != ''
				and not exists (select 1 from `tabInward Truck Item` i where i.parent = t.name)""",
			as_dict=True,
		):
			frappe.get_doc(
				{
					"doctype": "Inward Truck Item",
					"parent": truck.name,
					"parenttype": "Inward Truck",
					"parentfield": "items",
					"idx": 1,
					**{key: truck[key] for key in ("item", "boxes", "batch_no", "purchase_order", "purchase_order_item")},
				}
			).db_insert()

	if frappe.db.has_column("Bay Allocation", "item"):
		frappe.db.sql(
			"""update `tabBay Allocation Line` l
			inner join `tabBay Allocation` a on a.name = l.parent
			left join `tabInward Truck Item` i on i.parent = a.inward_truck and i.item = a.item
			set l.item = a.item, l.batch_no = a.batch_no, l.purchase_order = a.purchase_order,
				l.purchase_order_item = i.purchase_order_item,
				l.shortage_qty = if(l.idx = 1, a.shortage_qty, 0),
				l.damaged_qty = if(l.idx = 1, a.damaged_qty, 0)
			where ifnull(l.item, '') = '' and ifnull(a.item, '') != ''"""
		)
