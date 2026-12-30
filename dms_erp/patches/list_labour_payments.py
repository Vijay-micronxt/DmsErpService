"""A labour record kept only its latest Payment Entry. Give each record that has one a first line in the
new payment list, so the list is not empty on records paid before it existed.

Earlier part-payments cannot be recovered: only the latest entry number was ever saved. Where the
record holds more than that entry, the line is for that entry's own amount and the rest is not listed."""

import frappe


def execute():
	frappe.reload_doc("finance", "doctype", "labour_payment")
	frappe.reload_doc("finance", "doctype", "labour_attendance_and_payment")
	for name in frappe.get_all("Labour Attendance And Payment", filters={"payment_entry": ["is", "set"]}, pluck="name"):
		if frappe.db.exists("Labour Payment", {"parent": name}):
			continue
		doc = frappe.get_doc("Labour Attendance And Payment", name)
		amount = frappe.db.get_value("Payment Entry", doc.payment_entry, "paid_amount") or doc.amount_paid
		doc.append(
			"payments",
			{
				"paid_at": doc.paid_at,
				"amount": amount,
				"payment_mode": doc.payment_mode,
				"payment_reference": doc.payment_reference,
				"payment_entry": doc.payment_entry,
				"paid_by": doc.paid_by,
			},
		)
		doc.flags.ignore_validate = True
		doc.save(ignore_permissions=True)
