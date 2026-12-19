"""Creating in the ERP the Tally masters it lacks: accounts, stock items, customers, suppliers and godowns.

A voucher that names a master the ERP does not have is not placed, so a dealer or an item added in Tally after the
migration held up every bill that used it until somebody typed it in. Staff can now tick which kinds the pull may
create (Tally Sync Settings), and the agent sends the missing ones before the vouchers of the same run.

Rules that keep this safe on a client's books:

- When in doubt it does not create. A name that differs from an existing one only in spacing or punctuation, a party
  with the GSTIN of another, a godown whose parent is not there: each is left for a person, because a second copy of a
  dealer or an item splits its balance or its stock and is far harder to undo than a voucher that waits.
- Everything it was sent and did not create is written to the Tally Sync Log with the reason, one row per record,
  which a later success replaces. Nothing is left out quietly.
- It only ADDS. A record that already exists (by name, or an item by its Tally id) is counted and left exactly as it is.
- Shaped like the migrated masters: customers and suppliers are filed under a group named after their Tally group,
  stock is kept in Box and batch-tracked.
- One record that ERPNext refuses is reported with its reason and does not stop the others.
- What ERPNext will not accept on a party (a GSTIN or PIN code that fails its check) is left off and said so, rather
  than holding back a dealer whose bills are waiting.

Accounts are held to a stricter rule still, because an account under the wrong group moves figures in the profit and
loss and the balance sheet: one is made only under a group account with the same name as the ledger's own Tally group.
No group higher up is tried and none is invented; anything else is logged for the accountant.
"""

import json
import re

import frappe
from frappe import _
from frappe.utils import cint

from dms_erp.sales.tally_sync import SYNC_ROLES
from dms_erp.warehouse import tally_vouchers as V

MAX_RECORDS = 500
KINDS = ("accounts", "items", "customers", "suppliers", "godowns")
# Tally's kind of ledger -> the Account type the import needs to read a voucher that uses it.
ACCOUNT_TYPES = {"bank": "Bank", "cash": "Cash", "tax": "Tax", "roundoff": "Round Off"}
DOCTYPE_OF_KIND = {
	"accounts": "Account",
	"items": "Item",
	"itemGroups": "Item Group",
	"customers": "Customer",
	"customerGroups": "Customer Group",
	"suppliers": "Supplier",
	"supplierGroups": "Supplier Group",
	"godowns": "Warehouse",
}
# What the Tally Sync Log shows as the "voucher type" of a row about a master.
LOG_TYPE = "Master"


def _clean(value) -> str:
	return V._clean(value)


def _loose(name) -> str:
	"""A name with everything but its letters and digits taken out, to spot "Pvt. Ltd." against "Pvt Ltd"."""
	return re.sub(r"[\W_]", "", _clean(name).casefold())


def _rows(value) -> list[dict]:
	if isinstance(value, str):
		value = json.loads(value)
	value = value or []
	if not isinstance(value, list):
		frappe.throw(_("Expected a list."), frappe.ValidationError)
	if len(value) > MAX_RECORDS:
		frappe.throw(_("Too many records in one request ({0}, max {1}).").format(len(value), MAX_RECORDS), frappe.ValidationError)
	return value


class _Result:
	def __init__(self):
		self.created: dict[str, list] = {}
		self.notes: list[dict] = []
		self.skipped: list[dict] = []
		self.already = 0
		self._known: dict = {}

	def known(self, key: str, load):
		"""A lookup read once per request."""
		if key not in self._known:
			self._known[key] = load()
		return self._known[key]

	def add(self, kind: str, name: str):
		self.created.setdefault(kind, []).append(name)

	def note(self, kind: str, name: str, text: str):
		self.notes.append({"kind": kind, "name": name, "note": text})

	def as_dict(self) -> dict:
		return {"created": self.created, "notes": self.notes, "skipped": self.skipped, "already": self.already}


def _each(result: _Result, kind: str, records: list[dict], make) -> None:
	for record in records:
		name = _clean(record.get("name"))
		savepoint = f"tm_{len(result.skipped) + len(result.notes) + result.already}_{frappe.generate_hash(length=6)}"
		frappe.db.savepoint(savepoint)
		created_before = {k: len(v) for k, v in result.created.items()}
		try:
			if not name:
				raise V.TallyVoucherError(_("A record has no name."))
			make(result, record, name)
		except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
			# Not this record's fault: somebody else holds the lock. Every next record would wait just as long, and after a
			# deadlock the database has already undone the whole request, so stop and let the next run do it.
			raise
		except Exception as e:  # noqa: BLE001 -- one bad master must not stop the rest; it is reported
			frappe.db.rollback(save_point=savepoint)
			for k in list(result.created):
				del result.created[k][created_before.get(k, 0) :]
			frappe.clear_messages()
			result.skipped.append({"kind": kind, "name": name, "reason": V._plain(frappe.safe_decode(str(e)))[:300]})


@frappe.whitelist(methods=["POST"])
def receive_tally_masters(items=None, customers=None, suppliers=None, godowns=None, company: str | None = None, unreadable=None, accounts=None):
	"""accounts: [{"name", "group", "kind"}]; items: [{"name", "group", "guid", "unit", "hsn"}]; customers / suppliers: [{"name", "group", "address": [line],
	"state", "pincode", "country", "gstin"}]; godowns: [{"name", "parent", "has_children"}]; unreadable: [{"kind", "name"}]
	for names the ERP lacks whose details Tally did not return, so they are logged too.
	Returns what was created, what was left out of a record, and what could not be created, with why."""
	V._assert_enabled()
	frappe.only_for(SYNC_ROLES)
	items, customers, suppliers, godowns = _rows(items), _rows(customers), _rows(suppliers), _rows(godowns)
	accounts = _rows(accounts)
	company = company or frappe.defaults.get_global_default("company")
	if not company:
		frappe.throw(_("No company to create accounts and warehouses for."), frappe.ValidationError)
	result = _Result()
	for record in _rows(unreadable):
		result.skipped.append({"kind": record.get("kind"), "name": _clean(record.get("name")), "reason": _("Tally did not return its details; run the pull again.")})
	_each(result, "accounts", accounts, lambda r, rec, name: _make_account(r, rec, name, company))
	_each(result, "items", items, _make_item)
	_each(result, "customers", customers, lambda r, rec, name: _make_party(r, rec, name, "Customer"))
	_each(result, "suppliers", suppliers, lambda r, rec, name: _make_party(r, rec, name, "Supplier"))
	# parents before their children: Tally lists them in any order
	by_name = {_clean(g.get("name")): g for g in godowns}

	def depth(record):
		seen, parent = set(), _clean(record.get("parent"))
		while parent in by_name and parent not in seen:
			seen.add(parent)
			parent = _clean(by_name[parent].get("parent"))
		return len(seen)

	_each(result, "godowns", sorted(godowns, key=depth), lambda r, rec, name: _make_godown(r, rec, name, company))
	_write_log(result)
	return result.as_dict()


def _write_log(result: _Result) -> None:
	from dms_erp.warehouse import tally_settings

	def row(status, kind, name, message):
		tally_settings.write_log(tally_settings.IMPORT, status, DOCTYPE_OF_KIND.get(kind), name[:140], LOG_TYPE, name[:140], None, message)

	notes: dict[tuple, list] = {}
	for note in result.notes:
		notes.setdefault((note["kind"], note["name"]), []).append(note["note"])
	for kind, names in result.created.items():
		for name in names:
			row("Success", kind, name, " ".join(["Created from Tally.", *notes.get((kind, name), [])]))
	for x in result.skipped:
		row("Not placed", x["kind"], x["name"], _("Not created: {0}").format(x["reason"]))


# ---------------------------------------------------------------- accounts


def _make_account(result: _Result, record: dict, name: str, company: str):
	found = V._account(name, company)
	leaf = V._posting_account(name, company)
	if leaf:
		result.already += 1
		return
	abbr = frappe.get_cached_value("Company", company, "abbr")
	group = _clean(record.get("group"))

	def group_account(label):
		return frappe.db.get_value("Account", {"company": company, "account_name": label, "is_group": 1}) or (
			frappe.db.exists("Account", {"name": f"{label} - {abbr}", "company": company, "is_group": 1})
		)

	if found:
		# A group of the ledger's own name and nothing to post to: the migration booked to a "(Ledger)" leaf inside it.
		parent, account_name = found, f"{name} (Ledger)"
	else:
		account_name = name
		parent = group_account(group) if group and group.lower() != "primary" else None
		if not parent:
			raise V.TallyVoucherError(
				_("Its Tally group {0} is not a group in the chart of accounts; create the account by hand under the right group.").format(group or "(none)")
			)
		names = result.known("accounts", lambda: {_loose(n): n for n in frappe.get_all("Account", filters={"company": company}, pluck="account_name")})
		if _loose(name) in names:
			raise V.TallyVoucherError(_("It differs only in spacing or punctuation from the account {0}; check which is right.").format(names[_loose(name)]))
	if frappe.db.get_value("Account", parent, "account_type") in ("Receivable", "Payable"):
		raise V.TallyVoucherError(_("Its group holds dealer or supplier balances; a ledger there is a party, not an account."))
	doc = frappe.get_doc({"doctype": "Account", "account_name": account_name, "parent_account": parent, "company": company, "is_group": 0})
	kind = ACCOUNT_TYPES.get(_clean(record.get("kind")))
	if kind:
		doc.account_type = kind
	doc.insert(ignore_permissions=True)
	result.add("accounts", name)
	result.known("accounts", dict)[_loose(name)] = account_name
	result.note("accounts", name, _("Under {0}. Check the group and account type.").format(parent))


# ---------------------------------------------------------------- items


def _group(result: _Result, doctype: str, kind: str, label: str, name_field: str, parent_field: str, root: str) -> str:
	"""The group a master is filed under, made as a leaf under the root when the ERP lacks it."""
	label = _clean(label)
	if not label or label.lower() == "primary":
		return root
	under = root
	if frappe.db.exists(doctype, label):
		if doctype == "Item Group" or not frappe.db.get_value(doctype, label, "is_group"):
			return label
		# A dealer cannot be filed under a group that holds other groups. The migration filed those who sit directly
		# in such a Tally group under a "(Direct)" group beneath it ("Sundry Debtors (Direct)"), so do the same.
		under, label = label, f"{label} (Direct)"
		if frappe.db.exists(doctype, label):
			return label
	frappe.get_doc({"doctype": doctype, name_field: label, parent_field: under, "is_group": 0}).insert(ignore_permissions=True)
	result.add(kind, label)
	return label


def _make_item(result: _Result, record: dict, name: str):
	guid = _clean(record.get("guid"))
	names = result.known("items", lambda: frappe.get_all("Item", pluck="name"))
	same = result.known("item_keys", lambda: {V.item_key(n) for n in names})
	if frappe.db.exists("Item", name) or (guid and V.items_by_guid([guid])) or V.item_key(name) in same:
		result.already += 1
		return
	loose = result.known("item_loose", lambda: {_loose(n): n for n in names})
	if _loose(name) in loose:
		raise V.TallyVoucherError(_("It differs only in spacing or punctuation from the item {0}; check which is right.").format(loose[_loose(name)]))
	# Tally writes a unit as "Box of 4 peices"; "Pack" is a Box here, as the migration kept it
	match = re.fullmatch(r"(\S+)(?:\s+of\s+(\d+)\s+(\S+))?", _clean(record.get("unit")))
	unit, per, piece = (match.group(1), cint(match.group(2)), match.group(3)) if match and match.group(2) else (match.group(1) if match else "", 0, "")
	no_unit = not unit or unit.lower() == "not"
	unit = "Box" if no_unit else unit
	stock_uom = "Box" if unit.lower() in ("box", "pack") else unit
	if not frappe.db.exists("UOM", stock_uom):
		raise V.TallyVoucherError(_("Unit not in the ERP: {0}").format(stock_uom))
	code = _clean(record.get("hsn"))
	hsn = V._ensure_hsn(code) if re.fullmatch(r"\d{6}|\d{8}", code) else None
	doc = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": name,
			"item_name": name,
			"item_group": _group(result, "Item Group", "itemGroups", record.get("group"), "item_group_name", "parent_item_group", "All Item Groups"),
			"stock_uom": stock_uom,
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 0,
			"is_purchase_item": 1,
			"is_sales_item": 1 if hsn else 0,
			"gst_hsn_code": hsn,
			"description": name,
		}
	)
	if not per:
		# the pieces in a box are in the name of a tile more often than in its unit: "... 09 Pcs"
		found = re.search(r"(\d+)\s*(?:pcs?|pc)\.?\s*$", name, re.IGNORECASE)
		per, piece = (cint(found.group(1)), "peices") if found else (0, "")
	if per > 1 and piece and frappe.db.exists("UOM", piece):
		doc.append("uoms", {"uom": stock_uom, "conversion_factor": 1})
		doc.append("uoms", {"uom": piece, "conversion_factor": 1 / per})
	if unit.lower() == "pack" and frappe.db.exists("UOM", "Pack"):
		doc.append("uoms", {"uom": "Pack", "conversion_factor": 1})
	for field, value in (("tally_guid", guid or None), ("custom_pieces_per_box", per or None), ("tally_pieces_per_box", per or None)):
		if value and doc.meta.has_field(field):
			doc.set(field, value)
	doc.insert(ignore_permissions=True)
	result.add("items", name)
	result.known("item_loose", dict)[_loose(name)] = name
	if no_unit:
		result.note("items", name, _("No unit in Tally, so it is kept in Box; check it."))
	if not hsn:
		result.note("items", name, _("No valid HSN in Tally, so it can be bought but not sold until the HSN is added."))


# ---------------------------------------------------------------- customers and suppliers


def _gstin_problem(gstin: str) -> str:
	"""Why this is not a GSTIN, or "". ERPNext stores whatever text a party is inserted with (India Compliance checks
	it on the form), so a typing mistake in Tally would sit on the dealer and later stop an e-invoice."""
	if not gstin:
		return ""
	try:
		from india_compliance.gst_india.utils import validate_gstin
	except ImportError:
		return ""  # no GST app on this site: there is nothing to check it against
	try:
		validate_gstin(gstin)
	except frappe.ValidationError as e:
		frappe.clear_messages()
		return V._plain(str(e))[:150]
	return ""


def _make_party(result: _Result, record: dict, name: str, doctype: str):
	kind = "customers" if doctype == "Customer" else "suppliers"
	title = "customer_name" if doctype == "Customer" else "supplier_name"
	if frappe.db.exists(doctype, name) or frappe.db.exists(doctype, {title: name}):
		result.already += 1
		return

	def existing():
		return {_loose(n): r.name for r in frappe.get_all(doctype, fields=["name", title]) for n in (r.name, r.get(title)) if _loose(n)}

	lookalike = result.known(doctype, existing).get(_loose(name))
	if lookalike:
		raise V.TallyVoucherError(_("It differs only in spacing or punctuation from the {0} {1}; check which is right.").format(doctype, lookalike))
	gstin = _clean(record.get("gstin")).upper()
	if gstin and frappe.get_meta(doctype).has_field("gstin"):
		holder = frappe.db.get_value(doctype, {"gstin": gstin}, "name")
		if holder:
			raise V.TallyVoucherError(
				_("It has the same GSTIN as the {0} {1}. If they are one business, rename it in Tally or in the ERP; if not, create it by hand.").format(doctype, holder)
			)
	group_doctype = f"{doctype} Group"
	root = f"All {doctype} Groups"
	group = _group(
		result, group_doctype, f"{doctype.lower()}Groups", record.get("group"), f"{doctype.lower()}_group_name", f"parent_{doctype.lower()}_group", root
	)
	if doctype == "Customer" and group == root:  # Tally gave no group at all
		raise V.TallyVoucherError(_("No customer group to file it under."))
	values = {"doctype": doctype, title: name, f"{doctype.lower()}_group": group, f"{doctype.lower()}_type": "Company"}
	if doctype == "Customer":
		values["territory"] = "All Territories"
	party = frappe.get_doc(values)
	problem = _gstin_problem(gstin)
	if problem:
		result.note(kind, name, _("GSTIN {0} was not accepted and is left off: {1}").format(gstin, problem))
		gstin = ""
	if gstin and party.meta.has_field("gstin"):
		party.gstin = gstin
		party.tax_id = gstin
	try:
		party.insert(ignore_permissions=True)
	except frappe.ValidationError as e:
		if not gstin:
			raise
		frappe.clear_messages()
		result.note(kind, name, _("GSTIN {0} was not accepted and is left off: {1}").format(gstin, V._plain(str(e))[:150]))
		gstin = ""
		party = frappe.get_doc(values)
		party.insert(ignore_permissions=True)
	result.add(kind, party.name)
	result.known(doctype, dict)[_loose(name)] = party.name
	_make_address(result, kind, record, doctype, party.name, gstin)


def _make_address(result: _Result, kind: str, record: dict, doctype: str, party: str, gstin: str):
	lines = [_clean(x) for x in record.get("address") or [] if _clean(x)]
	if not lines:
		return
	state, pincode = _clean(record.get("state")), _clean(record.get("pincode"))
	values = {
		"doctype": "Address",
		"address_title": party,
		"address_type": "Billing",
		"address_line1": lines[0][:240],
		"address_line2": ", ".join(lines[1:])[:240],
		# Tally has no city field and ERPNext requires one; the state is the honest stand-in
		"city": (state or lines[-1])[:140],
		"state": state,
		"pincode": pincode,
		"country": _clean(record.get("country")) or "India",
		"links": [{"link_doctype": doctype, "link_name": party}],
	}
	if gstin:
		values["gstin"] = gstin
	# drop what India Compliance refuses, most likely first, and keep the address
	for left_off in ((), ("pincode",), ("pincode", "gstin", "state")):
		attempt = {k: v for k, v in values.items() if k not in left_off}
		try:
			frappe.get_doc(attempt).insert(ignore_permissions=True)
		except frappe.ValidationError as e:
			frappe.clear_messages()
			reason = V._plain(str(e))[:150]
			continue
		if left_off:
			result.note(kind, party, _("Address saved without {0}: {1}").format(", ".join(left_off), reason))
		return
	result.note(kind, party, _("Address not saved: {0}").format(reason))


# ---------------------------------------------------------------- godowns


def _make_godown(result: _Result, record: dict, name: str, company: str):
	if V.resolve_warehouse(name, company, {}):
		result.already += 1
		return
	root = frappe.db.get_value("Warehouse", {"company": company, "is_group": 1, "parent_warehouse": ["is", "not set"]})

	def group_named(label):
		return frappe.db.get_value("Warehouse", {"company": company, "warehouse_name": label, "is_group": 1})

	def make(label, parent, is_group):
		doc = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": label, "company": company, "parent_warehouse": parent, "is_group": is_group})
		doc.insert(ignore_permissions=True)
		result.add("godowns", doc.name)
		return doc.name

	above = _clean(record.get("parent"))
	parent = root
	if above and above.lower() != "primary":
		parent = group_named(above)
		if not parent:
			raise V.TallyVoucherError(_("Its parent godown {0} is not in the ERP as a warehouse that can hold others.").format(above))
	own_group = group_named(name)
	if not own_group:

		def warehouse_names():
			rows = frappe.get_all("Warehouse", filters={"company": company}, pluck="warehouse_name")
			return {_loose(n.removesuffix(" (Main)")): n for n in rows}

		lookalike = result.known("godowns", warehouse_names).get(_loose(name))
		if lookalike and lookalike.removesuffix(" (Main)") != name:
			raise V.TallyVoucherError(_("It differs only in spacing or punctuation from the warehouse {0}; check which is right.").format(lookalike))
	if own_group:
		make(f"{name} (Main)", own_group, 0)  # it holds others, so its own stock sits in a leaf beside them
	elif cint(record.get("has_children")):
		make(f"{name} (Main)", make(name, parent, 1), 0)
	else:
		make(name, parent, 0)
