"""Builds the Transporter master from the migrated `Tally Vehicle` records.

Run by hand, never as a patch: Tally Vehicle is a custom doctype that only a Tally-migrated site has,
and what it holds needs a look before it becomes a master. Without arguments it only reports:

	bench --site <site> execute dms_erp.purchase.tally_vehicle_import.run
	bench --site <site> execute dms_erp.purchase.tally_vehicle_import.run --kwargs "{'dry_run': 0}"

Safe to run again: a vehicle number already on any transporter is left alone.

Tally Vehicle is one row per trip paperwork rather than one per lorry, so it has repeats ("-2",
"-3"), bill numbers and people's names in place of registration numbers, and many spellings of one
transporter. A vehicle is taken only from a row with a real registration number, a transporter from any
row naming it, and group_transporters says which spellings are one firm.

Tally holds no vehicle capacity. The one filled in here is the heaviest load the lorry is on record as
carrying, and only from FULL_LOAD_TONNES up: a lorry that has only been seen with small loads would
otherwise get a small capacity and raise false overload warnings. The rest stay blank.
"""

import re
from collections import Counter, defaultdict
from difflib import SequenceMatcher

import frappe
from frappe.utils import cstr, getdate

from dms_erp.phone_utils import clean_indian_mobile

PLATE = re.compile(r"[A-Z]{2}\d{1,2}[A-Z]{0,3}\d{4}")
PLATE_IN_TEXT = re.compile(r"[A-Z]{2}[\s-]?\d{1,2}[\s-]?[A-Z]{0,3}[\s-]?\d{4}")
BLANK = {"", "NA", "N A", "N/A", "NIL", "-", "0"}
FULL_LOAD_TONNES = 28
# Above this a "weight" is a typing slip or several lorries on one bill.
MAX_LOAD_KG = 45000
COMPANY_WORDS = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "CO", "P"}
# A PAN on fewer rows than this, under the name of a busier one, is taken as mistyped.
SLIP_ROWS = 5


def _text(value) -> str:
	value = " ".join(cstr(value).split())
	return "" if value.upper() in BLANK else value


def _key(value) -> str:
	return re.sub(r"[^A-Z0-9]", "", _text(value).upper())


def plate_of(value) -> str | None:
	"""The registration number without spaces or dashes, or None when the text is not one. A trailing
	"-2" is Tally's way of entering the same lorry again. Pure."""
	value = re.sub(r"\s*-\s*\d{1,2}$", "", _text(value).upper())
	value = re.sub(r"[^A-Z0-9]", "", value)
	return value if PLATE.fullmatch(value) else None


def _vehicles_by_plate(rows: list) -> dict:
	by_plate = defaultdict(list)
	for row in rows:
		plate = plate_of(row.vehicle_no) or plate_of(row.vehicle_name)
		if plate:
			by_plate[plate].append(row)
	# Newest paperwork first; undated rows after the dated ones.
	for entries in by_plate.values():
		entries.sort(key=lambda r: (r.lr_date is not None, r.lr_date or getdate("1900-01-01"), r.name), reverse=True)
	return by_plate


def _canonical(name) -> str:
	"""A transporter's name without the parts people type differently. Pure."""
	words = re.findall(r"[A-Z0-9]+", _text(name).upper())
	return "".join(w for w in words if w not in COMPANY_WORDS).rstrip("S")


def _gstin(row) -> str:
	gstin = _key(row.transporter_gstin)
	return gstin if len(gstin) == 15 else ""


def group_transporters(rows: list) -> None:
	"""Sets `transporter_key` on every row naming a transporter. Pure apart from that.

	The PAN inside the GSTIN identifies the firm, whichever state it registered in. A PAN seen on only a
	few rows, or a row with no GSTIN, is far more likely a typing slip than another firm, so it joins the
	bigger group of the same name. Two well-used PANs under one name stay two transporters."""
	named = [r for r in rows if _text(r.transporter)]
	groups = defaultdict(list)
	for row in named:
		gstin = _gstin(row)
		groups[gstin[2:12] if gstin else f"NAME:{_canonical(row.transporter)}"].append(row)

	kept = []  # (key, canonical names)
	for key, members in sorted(groups.items(), key=lambda g: (g[0].startswith("NAME:"), -len(g[1]), g[0])):
		names = {_canonical(r.transporter) for r in members}
		match = None
		if key.startswith("NAME:") or len(members) < SLIP_ROWS:
			match = next(
				(k for k, known in kept if any(SequenceMatcher(None, a, b).ratio() >= 0.88 for a in names for b in known)),
				None,
			)
		if not match:
			kept.append((key, names))
		for row in members:
			row.transporter_key = match or key


def _transporter_names(rows: list) -> dict:
	"""One display name per transporter: its commonest spelling, preferring one not typed in capitals."""
	spellings = defaultdict(Counter)
	for row in rows:
		if _text(row.transporter):
			spellings[row.transporter_key][_text(row.transporter)] += 1
	names, taken = {}, set()
	for key, counts in sorted(spellings.items(), key=lambda kv: (-sum(kv[1].values()), kv[0])):
		name = max(counts, key=lambda n: (not n.isupper(), counts[n]))
		unique, number = name, 1
		while _key(unique) in taken:
			number += 1
			unique = f"{name} ({number})"
		taken.add(_key(unique))
		names[key] = unique
	return names


def _gstin_of_groups(rows: list) -> dict:
	"""The commonest GSTIN of each transporter."""
	counts = defaultdict(Counter)
	for row in rows:
		if _text(row.transporter) and _gstin(row):
			counts[row.transporter_key][_gstin(row)] += 1
	return {key: c.most_common(1)[0][0] for key, c in counts.items()}


def _heaviest_loads(plates: set) -> dict:
	"""{plate: kg}, from the freight journals. The lorry is found either in the journal's own text or
	through the purchase invoice of the supplier bill each freight line names."""
	loads = defaultdict(float)

	def seen(plate, kg):
		if 0 < kg <= MAX_LOAD_KG:
			loads[plate] = max(loads[plate], kg)

	if frappe.db.has_column("Journal Entry", "tally_voucher_type"):
		for journal in frappe.get_all(
			"Journal Entry",
			filters={"tally_voucher_type": "GOODS CONSIGNMENT NOTE", "docstatus": 1},
			fields=["user_remark", "tally_vehicle_no"],
		):
			text = cstr(journal.user_remark).upper()
			found = {plate_of(journal.tally_vehicle_no)} | {plate_of(m) for m in PLATE_IN_TEXT.findall(text)}
			found &= plates
			weight = re.search(r"WEIGHT\s*:?\s*([\d,]+(?:\.\d+)?)\s*KG", text)
			if len(found) == 1 and weight:
				seen(found.pop(), float(weight.group(1).replace(",", "")))

	if frappe.db.exists("DocType", "Tally Freight Line") and frappe.db.has_column("Purchase Invoice", "tally_vehicle_no"):
		bills = defaultdict(set)
		for invoice in frappe.get_all(
			"Purchase Invoice", filters={"docstatus": ["<", 2]}, fields=["supplier", "bill_no", "tally_vehicle_no"]
		):
			plate = plate_of(invoice.tally_vehicle_no)
			if plate in plates and invoice.bill_no:
				bills[_key(invoice.bill_no)].add((_key(invoice.supplier)[:6], plate))
		trips = defaultdict(float)
		for line in frappe.get_all(
			"Tally Freight Line", fields=["parent", "transporter_party", "voucher_no", "actual_weight"]
		):
			# `transporter_party` on a freight line is the goods supplier, despite its name.
			hits = {p for s, p in bills.get(_key(line.voucher_no), ()) if s == _key(line.transporter_party)[:6]}
			if len(hits) == 1 and 0 < line.actual_weight <= MAX_LOAD_KG:
				trips[(line.parent, hits.pop())] += line.actual_weight
		for (_journal, plate), kg in trips.items():
			seen(plate, kg)
	return loads


def _first(entries, field):
	return next((_text(r.get(field)) for r in entries if _text(r.get(field))), None)


def _vehicle_row(plate: str, entries: list, load_kg: float) -> dict:
	phones = (clean_indian_mobile(r.driver_phone) for r in entries)
	tonnes = round(load_kg / 1000, 1)
	return {
		"vehicle_number": plate,
		"vehicle_type": "Truck",
		"mode": "Road",
		"capacity_tonnes": tonnes if tonnes >= FULL_LOAD_TONNES else 0,
		"owner_name": _first(entries, "owner_name"),
		"driver_name": _first(entries, "driver_name"),
		"driver_mobile": next((p for p in phones if p), None),
	}


def _link_supplier(doc, gstin: str):
	"""Links the one supplier registered under the transporter's GSTIN, ticking Is Transporter on it
	as the link requires. The names have to resemble each other too: Tally has rows carrying a goods
	supplier's GSTIN against a transporter."""
	if doc.supplier or len(gstin) != 15:
		return
	matches = frappe.get_all("Supplier", filters={"gstin": gstin, "disabled": 0}, pluck="name")
	if len(matches) != 1 or SequenceMatcher(None, _canonical(doc.transporter_name), _canonical(matches[0])).ratio() < 0.8:
		return
	values = {"is_transporter": 1}
	meta = frappe.get_meta("Supplier")
	if meta.has_field("gst_transporter_id") and not frappe.db.get_value("Supplier", matches[0], "gst_transporter_id"):
		values["gst_transporter_id"] = gstin
	frappe.db.set_value("Supplier", matches[0], values)
	doc.supplier = matches[0]


def _plan(everything: bool = False):
	"""What would be added: transporters (key -> vehicle rows), their names and GSTINs, and the counts
	of vehicles skipped. `everything` ignores what the site already has, for a sheet meant for another
	site that holds none of it yet."""
	rows = frappe.get_all("Tally Vehicle", fields=["*"])
	by_plate = _vehicles_by_plate(rows)
	group_transporters(rows)
	names = _transporter_names(rows)
	gstins = _gstin_of_groups(rows)
	loads = _heaviest_loads(set(by_plate))
	existing = set() if everything else {_key(v) for v in frappe.get_all("Transporter Vehicle", pluck="vehicle_number")}
	by_name = (
		{}
		if everything
		else {_key(t.transporter_name): t.name for t in frappe.get_all("Transporter", fields=["name", "transporter_name"])}
	)
	# A transporter known only from container or bill entries has no lorry to list, but is still one.
	fleets = defaultdict(list, {key: [] for key, name in names.items() if _key(name) not in by_name})
	already, no_transporter = 0, 0
	for plate, entries in sorted(by_plate.items()):
		if plate in existing:
			already += 1
			continue
		latest = next((r for r in entries if _text(r.transporter)), None)
		if not latest:
			no_transporter += 1
			continue
		fleets[latest.transporter_key].append(_vehicle_row(plate, entries, loads.get(plate, 0)))
	return fleets, names, gstins, by_name, already, no_transporter


def run(dry_run: int = 1) -> dict:
	if not frappe.db.exists("DocType", "Tally Vehicle"):
		return {"error": "This site has no Tally Vehicle records."}

	fleets, names, gstins, by_name, already, no_transporter = _plan()
	vehicles = [row for rows in fleets.values() for row in rows]
	summary = {
		"transporters": len(fleets),
		"transporters_without_vehicles": sum(1 for fleet in fleets.values() if not fleet),
		"vehicles": len(vehicles),
		"with_capacity": sum(1 for v in vehicles if v["capacity_tonnes"]),
		"already_there": already,
		"without_transporter": no_transporter,
	}
	if int(dry_run):
		return summary

	linked = 0
	for key, fleet in fleets.items():
		name = by_name.get(_key(names[key]))
		doc = frappe.get_doc("Transporter", name) if name else frappe.new_doc("Transporter")
		doc.transporter_name = doc.transporter_name or names[key]
		_link_supplier(doc, gstins.get(key, ""))
		linked += bool(doc.supplier)
		for row in fleet:
			doc.append("vehicles", row)
		doc.save(ignore_permissions=True)
	frappe.db.commit()
	summary["linked_to_supplier"] = linked
	return summary


VEHICLE_COLUMNS = ["vehicle_number", "vehicle_type", "mode", "capacity_tonnes", "owner_name", "driver_name", "driver_mobile"]


def export_sheet(path: str) -> dict:
	"""Writes every transporter and vehicle the Tally records give, in the layout ERP Desk's Data Import
	takes for Transporter (the vehicles are rows under their transporter), so a site that has the same
	Tally records but not yet the master can be given it by upload instead of by running run().

	Ignores what this site already has: the sheet is for a site that has none of it, and a vehicle
	already there is refused on upload anyway. Supplier is left blank: linking one also ticks Is
	Transporter on it, which an upload cannot do (run() does it)."""
	from frappe.core.doctype.data_import.exporter import Exporter
	from openpyxl import Workbook

	fleets, names, *_ = _plan(everything=True)
	header = Exporter(
		"Transporter",
		{"Transporter": ["name", "transporter_name", "contact"], "vehicles": VEHICLE_COLUMNS},
		export_data=False,
		file_type="Excel",
	).csv_array[0]
	book = Workbook()
	sheet = book.active
	sheet.title = "Transporter"
	sheet.append(header)
	vehicles = 0
	for key, fleet in sorted(fleets.items(), key=lambda item: names[item[0]].lower()):
		for n, vehicle in enumerate(fleet or [{}]):
			parent = ["", names[key], ""] if n == 0 else ["", "", ""]
			sheet.append(parent + [vehicle.get(column) or "" for column in VEHICLE_COLUMNS])
			vehicles += 1 if vehicle else 0
	book.save(path)
	return {"transporters": len(fleets), "vehicles": vehicles, "columns": header}
