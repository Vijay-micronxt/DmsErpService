"""One batch, everything known about it in one place -- for the staff app's Stock View and the
Desk's Batch form.

Batch details used to be scattered: the number on a Stock View row, the weight on a sticker, the
manufacturing date only on ERPNext's own Batch form, and which orders had claimed it nowhere at
all. Reading all of that for one (item, batch) takes several unrelated lookups, so it is done once
here and both screens render the same answer instead of each assembling its own.

Read-only, and deliberately not gated on Batch's own doctype permission: staff who may look at
Stock View (including Sales, who quote from it) need this too, and the role gate below is the same
set that can already see lots through stock_api.list_stock.
"""

import frappe
from frappe import _
from frappe.utils import flt

from dms_erp.warehouse import utils

VIEW_ROLES = {"DMS Warehouse", "DMS Purchase", "DMS Management", "DMS Sales", "System Manager"}
RECENT_DELIVERIES = 10


def _assert_can_view():
	if not set(frappe.get_roles(frappe.session.user)) & VIEW_ROLES:
		frappe.throw(_("You do not have access to batch details."), frappe.PermissionError)


@frappe.whitelist(methods=["GET"])
def get_batch_details(item: str, batch: str):
	_assert_can_view()
	if not frappe.db.exists("Batch", batch):
		frappe.throw(_("Batch {0} does not exist.").format(batch), frappe.DoesNotExistError)
	doc = frappe.db.get_value(
		"Batch",
		batch,
		["item", "manufacturing_date", "expiry_date", "supplier", "custom_batch_weight_kg"],
		as_dict=True,
	)
	# A batch belongs to one item; refusing a mismatch beats quietly showing another item's stock.
	if doc.item != item:
		frappe.throw(_("Batch {0} is not a batch of {1}.").format(batch, item), frappe.ValidationError)

	lots = [lot for lot in utils.list_stock_lots(item=item) if lot["batchNumber"] == batch]
	bays = {
		w.name: w
		for w in frappe.get_all(
			"Warehouse",
			filters={"name": ["in", [lot["bayId"] for lot in lots]]} if lots else {"name": ""},
			fields=["name", "custom_bay_code", "custom_bay_type"],
		)
	}
	where = [
		{
			"bayId": lot["bayId"],
			"bayCode": bays[lot["bayId"]].custom_bay_code if lot["bayId"] in bays else lot["bayId"],
			"bayType": bays[lot["bayId"]].custom_bay_type if lot["bayId"] in bays else None,
			"boxes": lot["boxes"],
			"weightKg": lot["totalWeightKg"],
			"storedAt": lot["storedAt"],
			"damageType": lot["damageType"],
		}
		for lot in lots
	]

	# Not yet picked: the claims on this batch that stock alone does not show.
	pick_tasks = frappe.get_all(
		"Pick Task",
		filters={"item": item, "batch_no": batch, "status": ["!=", "Picked"]},
		fields=["name", "sales_order", "qty", "allocated_qty", "status"],
		order_by="creation asc",
	)

	deliveries = frappe.db.sql(
		"""select dn.name, dn.posting_date, dn.customer, dni.qty, dni.against_sales_order
		from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
		where dni.item_code = %s and dni.batch_no = %s and dn.docstatus = 1
		order by dn.posting_date desc, dn.creation desc limit %s""",
		(item, batch, RECENT_DELIVERIES),
		as_dict=True,
	)

	boxes = sum(row["boxes"] for row in where)
	# A batch saved without a weight reads 0 (the column cannot be empty), which means "not measured",
	# so it falls back to the Item's standard weight rather than showing a box that weighs nothing.
	own_weight = flt(doc.custom_batch_weight_kg) or None
	per_box = own_weight or flt(frappe.db.get_value("Item", item, "custom_weight_per_box_kg")) or None
	return {
		"itemCode": item,
		"itemName": lots[0]["itemName"] if lots else frappe.db.get_value("Item", item, "item_name"),
		"itemGroup": frappe.db.get_value("Item", item, "item_group"),
		"batchNumber": batch,
		"manufacturingDate": str(doc.manufacturing_date) if doc.manufacturing_date else None,
		"expiryDate": str(doc.expiry_date) if doc.expiry_date else None,
		"supplier": doc.supplier,
		"weightPerBoxKg": per_box,
		# Said plainly so nobody reads the Item's standard weight as this batch's measured one.
		"weightSource": "batch" if own_weight else ("item" if per_box else None),
		"piecesPerBox": lots[0]["piecesPerBox"] if lots else None,
		"totalBoxes": boxes,
		"totalWeightKg": round(flt(per_box) * boxes, 2) if per_box is not None else None,
		"where": where,
		"openPicks": [
			{
				"id": t.name,
				"orderNumber": t.sales_order,
				"qty": t.qty,
				"allocated": t.allocated_qty,
				"status": t.status,
			}
			for t in pick_tasks
		],
		"recentDeliveries": [
			{
				"deliveryNote": d.name,
				"date": str(d.posting_date),
				"dealer": d.customer,
				"qty": d.qty,
				"orderNumber": d.against_sales_order,
			}
			for d in deliveries
		],
	}
