"""Labour Attendance & Payment (BRD C.9.2) — labourers tracked directly, beyond
consignment-linked Unloading Charge (unloading_api.py): each labourer, days/shifts
present, work done, amount due and amount paid, with payment mode/reference. A
running attendance+dues record per labourer over a period, not per-truck like
Unloading Charge.

`amount_due` is computed, never hand-entered: daily_rate × the count of Present
days in the attendance table, recomputed every time a day is added. Each
attendance day can optionally link back to the Unloading Charge voucher it was
consignment-related work for (BRD's own "links to the unloading vouchers where the
work was consignment-related").

GL posting on `record_payment` is optional and config-gated, same pattern as
claims_api.py and unloading_api.py. `record_payment` can be called more than once
(partial payments accumulate into `amount_paid`). Every call adds a line to the
`payments` table (amount, date, mode, reference, who, and the Payment Entry it posted),
so each part-payment's entry stays listed; `payment_entry` still holds the latest one,
for callers that read a single value. A line is added even while posting is switched off
(its Payment Entry is then blank), so the amounts paid are on the record either way.
"""

import frappe
from frappe import _
from frappe.utils import getdate, today

from dms_erp.finance import accounting
from dms_erp.pagination import clamp

LABOUR_WRITE_ROLES = {"DMS Warehouse", "DMS Management", "System Manager"}
# Paying labour is Finance's job; recording attendance stays with the warehouse.
LABOUR_PAY_ROLES = LABOUR_WRITE_ROLES | {"DMS Finance"}
PAYMENT_MODES = ["Cash", "Bank Transfer", "UPI", "Cheque"]
SHIFTS = ["Day", "Night"]


def _assert_can_pay_labour():
	if not set(frappe.get_roles(frappe.session.user)) & LABOUR_PAY_ROLES:
		frappe.throw(_("Only Warehouse, Finance or Management can record a labour payment."), frappe.PermissionError)


def _assert_can_manage_labour():
	if not set(frappe.get_roles(frappe.session.user)) & LABOUR_WRITE_ROLES:
		frappe.throw(_("Only Warehouse or Management can manage labour attendance and payment."), frappe.PermissionError)


def _serialize(doc) -> dict:
	return {
		"id": doc.name,
		"labourerName": doc.labourer_name,
		"createdAt": doc.creation,
		"contractor": doc.contractor,
		"dailyRate": doc.daily_rate,
		"periodStart": doc.period_start,
		"periodEnd": doc.period_end,
		"status": doc.status,
		"attendance": [
			{
				"date": row.date,
				# Rows recorded before shifts existed were ordinary day work.
				"shift": row.shift or SHIFTS[0],
				"present": bool(row.present),
				"workDone": row.work_done,
				"linkedUnloadingVoucher": row.linked_unloading_voucher,
			}
			for row in sorted(doc.attendance, key=lambda r: r.idx)
		],
		"amountDue": doc.amount_due,
		"amountPaid": doc.amount_paid,
		"paymentMode": doc.payment_mode,
		"paymentReference": doc.payment_reference,
		"paidBy": doc.paid_by,
		"paidAt": doc.paid_at,
		"paymentEntry": doc.payment_entry,
		"payments": [
			{
				"paidAt": row.paid_at,
				"amount": row.amount,
				"paymentMode": row.payment_mode,
				"paymentReference": row.payment_reference,
				"paymentEntry": row.payment_entry,
				"paidBy": row.paid_by,
			}
			for row in sorted(doc.payments, key=lambda r: r.idx)
		],
		"remarks": doc.remarks,
	}


def _recompute_amount_due(doc):
	present_days = sum(1 for row in doc.attendance if row.present)
	doc.amount_due = present_days * doc.daily_rate


def _recompute_status(doc):
	if doc.amount_paid <= 0:
		doc.status = "Pending"
	elif doc.amount_paid < doc.amount_due:
		doc.status = "Partially Paid"
	else:
		doc.status = "Paid"


def _record_filters(status: str | None) -> dict:
	return {"status": status} if status else {}


def list_all_labour_records(status: str | None = None) -> list[dict]:
	"""Unpaginated — for internal callers (reports) that need the full result set,
	not a page of it. list_labour_records (the whitelisted endpoint) is the
	paginated one."""
	filters = _record_filters(status)
	names = frappe.get_all("Labour Attendance And Payment", filters=filters, pluck="name", order_by="creation desc")
	return [_serialize(frappe.get_doc("Labour Attendance And Payment", name)) for name in names]


@frappe.whitelist(methods=["GET"])
def list_labour_records(status: str | None = None, search: str | None = None, limit: int = 20, offset: int = 0):
	limit, offset = clamp(limit, offset)
	filters = _record_filters(status)
	if search:
		filters["labourer_name"] = ["like", f"%{search}%"]
	total = frappe.db.count("Labour Attendance And Payment", filters=filters)
	names = frappe.get_all(
		"Labour Attendance And Payment",
		filters=filters,
		pluck="name",
		order_by="creation desc",
		limit_start=offset,
		limit_page_length=limit,
	)
	return {
		"items": [_serialize(frappe.get_doc("Labour Attendance And Payment", name)) for name in names],
		"total": total,
		"limit": limit,
		"offset": offset,
	}


@frappe.whitelist(methods=["GET"])
def get_labour_record(record: str):
	return _serialize(frappe.get_doc("Labour Attendance And Payment", record))


@frappe.whitelist(methods=["POST"])
def create_labour_record(
	labourer_name: str, daily_rate: float, contractor: str | None = None, period_start=None, period_end=None
):
	_assert_can_manage_labour()

	doc = frappe.get_doc(
		{
			"doctype": "Labour Attendance And Payment",
			"labourer_name": labourer_name,
			"contractor": contractor,
			"daily_rate": daily_rate,
			"period_start": period_start,
			"period_end": period_end,
			"status": "Pending",
			"amount_due": 0,
			"amount_paid": 0,
		}
	)
	doc.insert(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def add_attendance_day(
	record: str,
	date,
	present: bool = True,
	work_done: str | None = None,
	linked_unloading_voucher: str | None = None,
	shift: str | None = None,
):
	"""BRD C.9.2 "days/shifts present": one line per date and shift. Each present line is paid at the
	record's rate, so a labourer who works day and night is paid twice for that date."""
	_assert_can_manage_labour()
	shift = shift or SHIFTS[0]
	if shift not in SHIFTS:
		frappe.throw(_("Invalid shift: {0}").format(shift), frappe.ValidationError)

	doc = frappe.get_doc("Labour Attendance And Payment", record)
	# Each present line is paid, so the same shift entered twice was paid twice. Checked here rather
	# than in the doctype's validate, which would also block payments on a record that already holds
	# a repeated one.
	if any(getdate(row.date) == getdate(date) and (row.shift or SHIFTS[0]) == shift for row in doc.attendance):
		frappe.throw(
			_("{0} ({1} shift) is already recorded for this labourer.").format(frappe.format(getdate(date), "Date"), shift),
			frappe.DuplicateEntryError,
		)
	doc.append(
		"attendance",
		{
			"date": date,
			"shift": shift,
			"present": 1 if present else 0,
			"work_done": work_done,
			"linked_unloading_voucher": linked_unloading_voucher,
		},
	)
	_recompute_amount_due(doc)
	_recompute_status(doc)
	doc.save(ignore_permissions=True)
	return _serialize(doc)


@frappe.whitelist(methods=["POST"])
def record_payment(record: str, amount_paid: float, payment_mode: str, payment_reference: str | None = None):
	_assert_can_pay_labour()

	if payment_mode not in PAYMENT_MODES:
		frappe.throw(_("Invalid payment_mode: {0}").format(payment_mode), frappe.ValidationError)

	doc = frappe.get_doc("Labour Attendance And Payment", record)
	# Without this a labourer owed Rs 600 was paid Rs 1,000 and then Rs 600 again: the status simply read
	# "Paid" and the balance floored at zero, so the overpayment was invisible on screen. An advance is not
	# a case this screen has -- attendance is added first -- so anything past the balance is a typing slip.
	if not amount_paid or amount_paid <= 0:
		frappe.throw(_("Enter an amount greater than zero."), frappe.ValidationError)
	balance = (doc.amount_due or 0) - (doc.amount_paid or 0)
	if amount_paid > balance + 0.005:
		frappe.throw(
			_("Only {0} is still due to {1}. Add their attendance first if more work was done.").format(
				frappe.format(max(balance, 0), {"fieldtype": "Currency"}), doc.labourer_name
			),
			frappe.ValidationError,
		)
	doc.amount_paid = (doc.amount_paid or 0) + amount_paid
	doc.payment_mode = payment_mode
	doc.payment_reference = payment_reference
	doc.paid_by = frappe.session.user
	doc.paid_at = today()
	_recompute_status(doc)
	posted = None
	if doc.status in ("Partially Paid", "Paid"):
		posted = accounting.post_labour_payment(amount_paid, doc.name)
		doc.payment_entry = posted or doc.payment_entry
	doc.append(
		"payments",
		{
			"paid_at": today(),
			"amount": amount_paid,
			"payment_mode": payment_mode,
			"payment_reference": payment_reference,
			"payment_entry": posted,
			"paid_by": frappe.session.user,
		},
	)
	doc.flags.dms_action = True
	doc.save(ignore_permissions=True)
	return _serialize(doc)
