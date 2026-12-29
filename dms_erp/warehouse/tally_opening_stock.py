"""Load Tally's batch-wise opening stock into draft Stock Reconciliations (run once, from bench).

Why a loader and not a plain Data Import: the CSV carries Tally's own batch labels and godown
names, and the ERP Batch is NOT always named by the label ("<label> - <item>" when another item
already used it -- see tally_vouchers.resolve_batch). Importing the label as it is would fail or,
worse, land on another item's batch. Every line goes through the same resolvers the voucher pull
uses, so a batch or bay is found the way the pull would find it.

Nothing is invented: a line whose item, batch or warehouse the ERP does not have is written to a
`*_not_loaded.csv` next to the input and left out, never created. Only POSITIVE quantities are
loaded -- a Stock Reconciliation cannot hold a negative balance, and Tally's negative batch lines
are a data question for the client, not something to paper over here.

Drafts only (docstatus 0), in chunks: one document with 8,000 rows is slow to save and unreadable
to check. Submit them after looking at the difference amount and a few rows.

	bench --site <site> execute dms_erp.warehouse.tally_opening_stock.load_opening_stock \
		--kwargs '{"path": "/path/opening_stock_30sep_positive.csv"}'
"""

import csv
import os

import frappe
from frappe.utils import cint, flt

from dms_erp.warehouse.tally_vouchers import resolve_batch, resolve_warehouse

CHUNK = 400


def load_opening_stock(path: str, posting_date: str = "2026-09-30", posting_time: str = "23:59:00", dry_run: int = 1):
	"""`dry_run` (the default) only writes the not-loaded report and prints the counts; pass 0 to
	create the draft reconciliations."""
	company = frappe.defaults.get_global_default("company") or frappe.db.get_value("Company", {}, "name")
	cache: dict = {}
	loaded, skipped = [], []
	with open(path, newline="", encoding="utf-8-sig") as f:
		for row in csv.DictReader(f):
			item, label, godown, qty = row["item_code"], row["tally_batch"].strip(), row["tally_godown"].strip(), flt(row["qty"])
			reason = None
			if qty <= 0:
				reason = "quantity is not positive"
			elif not frappe.db.exists("Item", item):
				reason = "item not in the ERP"
			elif not label:
				reason = "Tally line has no batch"
			else:
				warehouse = resolve_warehouse(godown, company, cache)
				batch = resolve_batch(label, item)
				if not warehouse:
					reason = "godown not in the ERP"
				elif not batch:
					reason = "batch not in the ERP for this item"
			if reason:
				skipped.append({**row, "reason": reason})
			else:
				loaded.append({"item_code": item, "warehouse": warehouse, "batch_no": batch, "qty": qty})

	report = os.path.splitext(path)[0] + "_not_loaded.csv"
	with open(report, "w", newline="", encoding="utf-8-sig") as f:
		w = csv.DictWriter(f, fieldnames=["item_code", "tally_batch", "tally_godown", "qty", "reason"])
		w.writeheader()
		w.writerows(skipped)
	print(f"{len(loaded)} lines ready, {len(skipped)} not loadable (see {report})")
	if cint(dry_run):
		print("Dry run: nothing created. Run again with dry_run=0.")
		return

	names = []
	for start in range(0, len(loaded), CHUNK):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Reconciliation",
				"naming_series": "MAT-RECO-.YYYY.-",
				"company": company,
				"purpose": "Stock Reconciliation",
				"set_posting_time": 1,
				"posting_date": posting_date,
				"posting_time": posting_time,
				"items": [
					# A blank valuation rate keeps the item's current rate; the flag only stops a stock
					# line with no rate at all from being refused.
					{**line, "allow_zero_valuation_rate": 1, "use_serial_batch_fields": 1}
					for line in loaded[start : start + CHUNK]
				],
			}
		)
		doc.insert(ignore_permissions=True)
		names.append(doc.name)
		frappe.db.commit()
	print("Draft Stock Reconciliations:", ", ".join(names))
	return names
