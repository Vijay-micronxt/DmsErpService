"""Statuses that only the staff app's actions may set, now also held on ERP Desk.

A Desk save goes straight to the document, so a form edit could mark an unloading charge Paid with no
Payment Entry behind it, a sample Issued with no stock moved, or a price Approved with no Item Price
made. Each of those actions does real work (posts an entry, moves stock, publishes a price), so the
document refuses the hand edit and the Desk form offers a button that runs the same server method the
staff app calls. Those methods set `doc.flags.dms_action` for their own save.

Patches, installs and imports are left alone: they repair data and have no button to press.
"""

import frappe
from frappe import _
from frappe.utils import flt


def _exempt(doc) -> bool:
	return bool(doc.flags.get("dms_action") or frappe.flags.in_patch or frappe.flags.in_install or frappe.flags.in_import)


def _before(doc):
	return None if doc.is_new() else doc.get_doc_before_save()


def block_hand_edit(doc, field: str, values: tuple, hint: str) -> None:
	"""Refuses a form edit that sets `field` to one of `values`, unless it already had that value."""
	if _exempt(doc) or doc.get(field) not in values:
		return
	before = _before(doc)
	if before and before.get(field) == doc.get(field):
		return
	frappe.throw(
		_("{0} can't be set to {1} by editing the form. {2}").format(_(doc.meta.get_label(field)), _(doc.get(field)), hint),
		frappe.ValidationError,
	)


def block_hand_change(doc, field: str, hint: str) -> None:
	"""Refuses a form edit that changes a number the actions keep (e.g. the amount paid so far)."""
	if _exempt(doc):
		return
	before = _before(doc)
	if flt(doc.get(field)) == flt(before.get(field) if before else 0):
		return
	frappe.throw(_("{0} can't be changed by editing the form. {1}").format(_(doc.meta.get_label(field)), hint), frappe.ValidationError)
