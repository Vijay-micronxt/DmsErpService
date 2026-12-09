"""Excel sheets for filling in master data in bulk: Series, item attributes and bays.

Records migrated from Tally are missing attributes by the thousand, which nobody will type one screen
at a time. Each sheet downloads with the current data in it, is filled in outside, and is uploaded
twice: first to check it, then to apply it.

Three rules keep an upload from doing damage:

- A blank cell leaves the value as it is. A sheet with a column half filled in must not wipe the rest.
- All or nothing. If any row has a problem, no row is applied; the problems are listed by row.
- Checking is applying and then rolling back, so a check cannot pass something the real run refuses.

Items are only updated, never created (a new item needs a price proposal, see catalog.api), and their
attributes are written directly: running ERPNext's full item validation would refuse thousands of
migrated items for unrelated gaps (a missing HSN code) that this sheet is not about.
"""

import base64
from io import BytesIO

import frappe
from frappe import _
from frappe.utils import cstr, sbool
from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

from dms_erp.catalog.api import CATALOG_WRITE_ROLES
from dms_erp.catalog.series_api import SERIES_WRITE_ROLES
from dms_erp.pricing.setup import PRICE_LISTS
from dms_erp.warehouse import bay_api

MAX_SHEET_BYTES = 10 * 1024 * 1024
MAX_ROWS = 10000
MAX_PROBLEMS = 200

TEXT, NUMBER, WHOLE = "text", "number", "whole number"


def _col(header, field, kind=TEXT, help_text="", link=None, readonly=False):
	return {"header": header, "field": field, "kind": kind, "help": help_text, "link": link, "readonly": readonly}


_ATTRIBUTES = [
	("Colour", "color"),
	("Base Colour", "base_colour"),
	("Colour Attribute 1", "colour_attribute_1"),
	("Colour Attribute 2", "colour_attribute_2"),
	("Design Attribute 1", "design_attribute_1"),
	("Design Attribute 2", "design_attribute_2"),
]

SERIES_COLUMNS = [
	_col("Series Name", "series_name", help_text="Required. A name not yet in the ERP creates a new series."),
	_col("Supplier", "supplier", help_text="Supplier id exactly as in the ERP.", link="Supplier"),
	_col("Size", "size", help_text="For example 600x1200mm"),
	_col("Thickness", "thickness"),
	_col("Finish", "finish", help_text="For example Matt or Glossy"),
	_col("Sub Finish", "sub_finish"),
	*[_col(header, field) for header, field in _ATTRIBUTES],
	_col("Pieces per Box", "pieces_per_box", NUMBER),
	_col("Sqft per Box", "sqft_per_box", NUMBER),
	_col("Weight per Box (kg)", "weight_per_box_kg", NUMBER),
	_col("Bulk Qty Threshold", "bulk_qty_threshold", WHOLE),
	_col("Retail Qty Threshold", "retail_qty_threshold", WHOLE),
	_col("Reorder Frequency", "reorder_frequency", help_text="One of the choices on the Series form."),
	*[_col(f"Rate: {price_list}", f"rate:{price_list}", NUMBER, f"Rate per box on the {price_list} price list.") for price_list in PRICE_LISTS],
]

ITEM_COLUMNS = [
	_col("Item Code", "name", help_text="Required. The item must already exist."),
	_col("Item Name", "item_name", help_text="For reference only; changes are ignored.", readonly=True),
	_col("Series", "custom_series_ref", help_text="Series name exactly as in the ERP.", link="Product Series"),
	_col("Size", "custom_size"),
	_col("Finish", "custom_finish"),
	*[_col(header, f"custom_{field}") for header, field in _ATTRIBUTES],
	_col("Pieces per Box", "custom_pieces_per_box", NUMBER),
	_col("Sqft per Box", "custom_sqft_per_box", NUMBER),
	_col("Weight per Box (kg)", "custom_weight_per_box_kg", NUMBER),
	_col("Height (mm)", "custom_height_mm", NUMBER),
	_col("Width (mm)", "custom_width_mm", NUMBER),
	_col("Box Thickness (mm)", "custom_box_thickness_mm", NUMBER),
	_col("Default Supplier", "custom_default_supplier", help_text="Supplier id exactly as in the ERP.", link="Supplier"),
]

# An item counts as incomplete when any of these is empty.
ITEM_REQUIRED_FOR_COMPLETE = ["custom_series_ref", "custom_size", "custom_finish", "custom_color", "custom_pieces_per_box", "custom_sqft_per_box", "custom_weight_per_box_kg"]

BAY_COLUMNS = [
	_col("Bay Code", "code", help_text="Required. A code not yet in the ERP creates a new bay."),
	_col("Type", "type", help_text="main, buffer, damage, insurance_claim or blocked. Needed for a new bay."),
	_col("Parent Warehouse", "warehouse", help_text="A warehouse group. Needed for a new bay.", link="Warehouse"),
	_col("Zone", "zone"),
	_col("Row", "row"),
	_col("Length (mm)", "lengthMm", NUMBER),
	_col("Width (mm)", "widthMm", NUMBER),
	_col("Height (mm)", "heightMm", NUMBER),
	_col("Gap Between Slots (mm)", "slotGapMm", NUMBER),
	_col("Back Margin (boxes)", "backMarginBoxes", WHOLE),
	_col("Front Margin (boxes)", "frontMarginBoxes", WHOLE),
	_col("Top Clearance (mm)", "topClearanceMm", NUMBER),
	_col("Suitable Categories", "suitableCategories", help_text="Item groups, separated by commas."),
	_col("Status", "status", help_text="Bay status. Leave blank for a new bay to start active."),
	_col("Capacity (boxes)", "capacity", help_text="Worked out from the sizes; changes are ignored.", readonly=True),
]

_BAY_FIELDS = {
	"type": "custom_bay_type",
	"warehouse": "parent_warehouse",
	"zone": "custom_zone",
	"row": "custom_row",
	"status": "custom_bay_status",
	"suitableCategories": "custom_suitable_categories",
	"capacity": "custom_capacity_boxes",
	**{key: fieldname for key, (fieldname, _label) in bay_api.GEOMETRY_FIELDS.items()},
}

SHEETS = {
	"series": {"title": "Series Master", "columns": SERIES_COLUMNS, "roles": SERIES_WRITE_ROLES},
	"items": {"title": "Item Attributes", "columns": ITEM_COLUMNS, "roles": CATALOG_WRITE_ROLES},
	"bays": {"title": "Bay Master", "columns": BAY_COLUMNS, "roles": bay_api.BAY_WRITE_ROLES},
}


def _sheet(kind: str) -> dict:
	if kind not in SHEETS:
		frappe.throw(_("Unknown sheet: {0}").format(kind), frappe.ValidationError)
	config = SHEETS[kind]
	if not set(frappe.get_roles(frappe.session.user)) & config["roles"]:
		frappe.throw(_("You don't have permission to bulk edit the {0}.").format(config["title"]), frappe.PermissionError)
	return config


# --- current data -----------------------------------------------------------------------------


def _series_rows(names: list[str] | None = None) -> dict[str, dict]:
	filters = {"name": ["in", names]} if names is not None else {}
	fields = [c["field"] for c in SERIES_COLUMNS if not c["field"].startswith("rate:")]
	rows = {r.name: dict(r) for r in frappe.get_all("Product Series", filters=filters, fields=["name", *fields], order_by="name asc", limit_page_length=0)}
	if rows:
		for rate in frappe.get_all(
			"Series Price List Rate", filters={"parenttype": "Product Series", "parent": ["in", list(rows)]}, fields=["parent", "price_list", "rate"], limit_page_length=0
		):
			rows[rate.parent][f"rate:{rate.price_list}"] = rate.rate
	return rows


def _item_rows(names: list[str] | None = None, missing_only: bool = False) -> dict[str, dict]:
	filters = {"disabled": 0} if names is None else {"name": ["in", names]}
	fields = [c["field"] for c in ITEM_COLUMNS]
	rows = {}
	for row in frappe.get_all("Item", filters=filters, fields=fields, order_by="name asc", limit_page_length=0):
		if missing_only and all(row.get(f) for f in ITEM_REQUIRED_FOR_COMPLETE):
			continue
		rows[row.name] = dict(row)
	return rows


def _bay_rows(codes: list[str] | None = None) -> dict[str, dict]:
	filters = {"custom_bay_code": ["in", codes] if codes is not None else ["is", "set"], "is_group": 0}
	rows = {}
	for row in frappe.get_all("Warehouse", filters=filters, fields=["name", "custom_bay_code", *_BAY_FIELDS.values()], order_by="custom_bay_code asc", limit_page_length=0):
		rows[row.custom_bay_code] = {"code": row.custom_bay_code, **{key: row.get(fieldname) for key, fieldname in _BAY_FIELDS.items()}}
	return rows


def _current(kind: str, keys: list[str] | None = None, missing_only: bool = False) -> dict[str, dict]:
	if kind == "series":
		return _series_rows(keys)
	if kind == "items":
		return _item_rows(keys, missing_only)
	return _bay_rows(keys)


# --- download ---------------------------------------------------------------------------------


def build_workbook(columns: list[dict], rows: list[dict], title: str) -> bytes:
	book = Workbook()
	sheet = book.active
	sheet.title = title[:31]
	sheet.append([c["header"] for c in columns])
	for cell in sheet[1]:
		cell.font = Font(bold=True)
		cell.fill = PatternFill("solid", fgColor="DDEBF7")
		cell.alignment = Alignment(wrap_text=True, vertical="top")
	sheet.freeze_panes = "B2"
	for row_index, row in enumerate(rows, start=2):
		for column_index, column in enumerate(columns, start=1):
			value = row.get(column["field"])
			if value in (None, "") or (column["kind"] != TEXT and not value and column["field"].startswith("rate:")):
				continue
			if column["kind"] == TEXT:
				cell = sheet.cell(row_index, column_index, ILLEGAL_CHARACTERS_RE.sub("", cstr(value)))
				cell.data_type = "s"  # a name starting with "=" is text, not a formula
			else:
				sheet.cell(row_index, column_index, value or None)  # 0 is how an unfilled number reads
	for index, column in enumerate(columns, start=1):
		sheet.column_dimensions[sheet.cell(1, index).column_letter].width = 34 if index == 1 else 18

	guide = book.create_sheet("How to fill")
	for line in [
		["A blank cell leaves the value in the ERP as it is."],
		["Upload checks every row first. If any row has a problem, nothing is applied."],
		[],
		["Column", "Type", "What to enter"],
		*[[c["header"], c["kind"], c["help"]] for c in columns],
	]:
		guide.append(line)
	guide.column_dimensions["A"].width = 28
	guide.column_dimensions["B"].width = 14
	guide.column_dimensions["C"].width = 80
	out = BytesIO()
	book.save(out)
	return out.getvalue()


@frappe.whitelist(methods=["GET"])
def download_sheet(kind: str, missing_only: bool = False) -> dict:
	"""The sheet with the current records in it. `missing_only` (items) keeps just the items with a
	main attribute still empty."""
	config = _sheet(kind)
	rows = list(_current(kind, missing_only=sbool(missing_only)).values())
	content = build_workbook(config["columns"], rows, config["title"])
	return {
		"fileName": f"{config['title'].replace(' ', '_')}.xlsx",
		"content": base64.b64encode(content).decode("ascii"),
		"rows": len(rows),
	}


# --- upload -----------------------------------------------------------------------------------


def read_workbook(content: bytes, columns: list[dict]) -> tuple[list[tuple[int, dict]], list[dict]]:
	"""[(Excel row number, {field: typed value})] for the filled cells, and the problems found while
	reading. Only the first sheet is read."""
	try:
		sheet = load_workbook(BytesIO(content), read_only=True, data_only=True).worksheets[0]
		lines = sheet.iter_rows(values_only=True)
		header = [cstr(v).strip() for v in next(lines, [])]
	except Exception:  # noqa: BLE001 -- whatever openpyxl raises, the answer to the user is the same
		frappe.throw(_("That file could not be read. Upload the .xlsx sheet downloaded from here."), frappe.ValidationError)
	by_header = {c["header"].lower(): c for c in columns}
	key = columns[0]
	if key["header"].lower() not in [h.lower() for h in header]:
		frappe.throw(_("The sheet has no \"{0}\" column.").format(key["header"]), frappe.ValidationError)
	problems = [{"row": 1, "message": _("Unknown column \"{0}\".").format(h)} for h in header if h and h.lower() not in by_header]
	rows, seen = [], set()
	for number, values in enumerate(lines, start=2):
		record = {}
		for name, value in zip(header, values):
			column = by_header.get(name.lower())
			if not column or column["readonly"] or value is None or cstr(value).strip() == "":
				continue
			if column["kind"] == TEXT:
				# Excel turns a typed code like 1001 into the number 1001.0.
				if isinstance(value, float) and value.is_integer():
					value = int(value)
				record[column["field"]] = cstr(value).strip()
				continue
			try:
				number_value = float(cstr(value).replace(",", "").strip())
				if number_value < 0 or (column["kind"] == WHOLE and not number_value.is_integer()):
					raise ValueError
			except ValueError:
				problems.append({"row": number, "message": _("{0}: \"{1}\" is not a valid {2}.").format(column["header"], value, column["kind"])})
				continue
			record[column["field"]] = int(number_value) if column["kind"] == WHOLE else number_value
		if not record:
			continue
		identity = record.get(key["field"])
		if not identity:
			problems.append({"row": number, "message": _("{0} is empty.").format(key["header"])})
		elif identity.lower() in seen:
			problems.append({"row": number, "message": _("{0} {1} is listed twice.").format(key["header"], identity)})
		else:
			seen.add(identity.lower())
			rows.append((number, record))
		if len(rows) > MAX_ROWS:
			frappe.throw(_("A sheet can hold at most {0} rows. Split it and upload in parts.").format(MAX_ROWS), frappe.ValidationError)
	return rows, problems


def _same(old, new) -> bool:
	if isinstance(new, (int, float)):
		return abs(float(old or 0) - new) < 1e-9
	return cstr(old).strip() == new


def _categories(text: str) -> list[str]:
	return [part.strip() for part in cstr(text).split(",") if part.strip()]


def _check_links(columns: list[dict], changes: dict):
	for column in columns:
		value = changes.get(column["field"])
		if column["link"] and value and not frappe.db.exists(column["link"], value):
			frappe.throw(_("{0}: \"{1}\" is not in the ERP.").format(column["header"], value), frappe.ValidationError)


def _apply_series(name: str, old: dict | None, changes: dict):
	rates = {field.split(":", 1)[1]: value for field, value in changes.items() if field.startswith("rate:")}
	values = {field: value for field, value in changes.items() if not field.startswith("rate:")}
	if old:
		doc = frappe.get_doc("Product Series", name)
		doc.update(values)
	else:
		doc = frappe.get_doc({"doctype": "Product Series", **values})
	for price_list, rate in rates.items():
		row = next((r for r in doc.get("price_list_rates") or [] if r.price_list == price_list), None)
		if row:
			row.rate = rate
		else:
			doc.append("price_list_rates", {"price_list": price_list, "rate": rate})
	doc.save(ignore_permissions=True) if old else doc.insert(ignore_permissions=True)


def _apply_item(name: str, old: dict | None, changes: dict):
	if not old:
		frappe.throw(_("Item {0} is not in the ERP.").format(name), frappe.ValidationError)
	values = {field: value for field, value in changes.items() if field != "name"}
	series = values.get("custom_series_ref")
	if series:
		# The label always mirrors the linked series (catalog.api does the same).
		values["custom_series"] = frappe.db.get_value("Product Series", series, "series_name")
	frappe.db.set_value("Item", old["name"], values)


def _apply_bay(code: str, old: dict | None, changes: dict):
	values = {field: value for field, value in changes.items() if field != "code"}
	if "suitableCategories" in values:
		values["suitableCategories"] = _categories(values["suitableCategories"])
	if values.get("warehouse") and not frappe.db.get_value("Warehouse", values["warehouse"], "is_group"):
		frappe.throw(_("Parent Warehouse: \"{0}\" is not a warehouse group.").format(values["warehouse"]), frappe.ValidationError)
	if old:
		bay_api.update_bay(code, values)
		return
	missing = [c["header"] for c in BAY_COLUMNS if c["field"] in ("type", "warehouse", *bay_api.GEOMETRY_FIELDS) and c["field"] not in values]
	if missing:
		frappe.throw(_("A new bay needs: {0}.").format(", ".join(missing)), frappe.ValidationError)
	bay_api.create_bay(
		code=code,
		bay_type=values["type"],
		parent_warehouse=values["warehouse"],
		zone=values.get("zone") or "",
		row=values.get("row") or "",
		length_mm=values["lengthMm"],
		width_mm=values["widthMm"],
		height_mm=values["heightMm"],
		slot_gap_mm=values["slotGapMm"],
		back_margin_boxes=values["backMarginBoxes"],
		front_margin_boxes=values["frontMarginBoxes"],
		top_clearance_mm=values["topClearanceMm"],
		suitable_categories=values.get("suitableCategories"),
		status=values.get("status") or "active",
	)


_APPLY = {"series": _apply_series, "items": _apply_item, "bays": _apply_bay}


def import_rows(kind: str, content: bytes, check_only: bool) -> dict:
	"""Reads a sheet and applies it, or (check_only, or any problem) applies and rolls back."""
	config = SHEETS[kind]
	columns = config["columns"]
	key = columns[0]["field"]
	rows, problems = read_workbook(content, columns)
	existing = _current(kind, [record[key] for _number, record in rows]) if rows else {}
	# The database matches names without regard to case; so does the comparison here.
	existing = {cstr(name).lower(): row for name, row in existing.items()}
	created = updated = unchanged = 0
	touched = []
	frappe.db.savepoint("dms_bulk_sheet")
	for number, record in rows:
		identity = record[key]
		old = existing.get(identity.lower())
		if old:
			changes = {}
			for field, value in record.items():
				if field == key:
					continue
				before = old.get(field)
				if field == "suitableCategories":
					if _categories(before) != _categories(value):
						changes[field] = value
				elif not _same(before, value):
					changes[field] = value
			if not changes:
				unchanged += 1
				continue
		else:
			changes = record
		frappe.db.savepoint("dms_bulk_row")
		try:
			_check_links(columns, changes)
			_APPLY[kind](old[key] if old else identity, old, changes)
		except Exception as error:  # noqa: BLE001 -- every row's problem is reported, not just the first
			frappe.db.rollback(save_point="dms_bulk_row")
			frappe.clear_messages()
			problems.append({"row": number, "message": frappe.utils.strip_html(cstr(error)) or error.__class__.__name__})
			continue
		touched.append(old[key] if old else identity)
		if old:
			updated += 1
		else:
			created += 1
	applied = not check_only and not problems
	if not applied:
		frappe.db.rollback(save_point="dms_bulk_sheet")
		# Anything cached while the rows were applied now disagrees with the database.
		doctype = {"series": "Product Series", "items": "Item", "bays": "Warehouse"}[kind]
		for name in touched:
			frappe.clear_document_cache(doctype, name)
	return {
		"applied": applied,
		"rows": len(rows),
		"created": created,
		"updated": updated,
		"unchanged": unchanged,
		"problemCount": len(problems),
		"problems": sorted(problems, key=lambda p: p["row"])[:MAX_PROBLEMS],
	}


@frappe.whitelist(methods=["POST"])
def upload_sheet(kind: str, check_only: bool = True) -> dict:
	"""Multipart, form field "file". Checks only unless `check_only` is false."""
	_sheet(kind)
	if "file" not in frappe.request.files:
		frappe.throw(_("No file uploaded."), frappe.ValidationError)
	content = frappe.request.files["file"].stream.read(MAX_SHEET_BYTES + 1)
	if len(content) > MAX_SHEET_BYTES:
		frappe.throw(_("The file is larger than 10 MB. Split it and upload in parts."), frappe.ValidationError)
	return import_rows(kind, content, sbool(check_only))
