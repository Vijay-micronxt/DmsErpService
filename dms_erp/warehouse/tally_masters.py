"""Before the Tally voucher import is switched on: which of Tally's masters the ERP does not have.

The import places a voucher only when every master it names already exists in the ERP, found by the
same rules the import uses (customer / supplier by name, an Account by "<ledger> - <abbr>" or its
account name with a "(Ledger)" leaf where the chart has a group of that name, an Item by code, a
Warehouse by its name or "<name> (Main)"). A voucher that names a missing one is not made and is
reported, so a missing master is not a crash but it is a voucher that waits. This lists them all up
front, together with the settings the import relies on, so they are fixed before the first run and not
discovered one voucher at a time.

Read-only, and works with the import still switched off. Batches are not checked: asking Tally for
every batch stalls it (see the agent's README), and a missing batch is reported per voucher anyway.
"""

import json
from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import getdate, nowdate

from dms_erp.sales.tally_sync import SYNC_ROLES
from dms_erp.warehouse import tally_vouchers as V

MAX_NAMES = 20000
LIST_CAP = 5000

# The Account type a ledger of each kind must have for the import to read it right: a bank or cash account
# is how a receipt tells money from an expense, a Tax account is how a tax ledger tells itself from an
# item line on a note with no stock, Round Off likewise.
ACCOUNT_TYPE_FOR_KIND = {"bank": "Bank", "cash": "Cash", "tax": "Tax", "roundoff": "Round Off"}


def _key(name) -> str:
	"""A master's name as the database compares it: the import finds "Employees Professional Tax" for Tally's
	"EMPLOYEES PROFESSIONAL TAX" because its lookups ignore case, so this check must too, or it would report
	as missing what the import would find."""
	return V._clean(name).casefold()


def _load(value) -> list:
	if isinstance(value, str):
		value = json.loads(value)
	value = value or []
	if not isinstance(value, list):
		frappe.throw(_("Expected a list."), frappe.ValidationError)
	if len(value) > MAX_NAMES:
		frappe.throw(_("Too many names in one request ({0}, max {1}).").format(len(value), MAX_NAMES), frappe.ValidationError)
	return value


@frappe.whitelist(methods=["POST"])
def check_tally_masters(ledgers=None, stock_items=None, godowns=None, company: str | None = None, stock_item_guids=None):
	"""ledgers: [{"name", "kind"}] with kind one of customer, supplier, bank, cash, tax, roundoff, account;
	stock_items: [name]; stock_item_guids: {name: Tally id}, so an item renamed in Tally is not reported; godowns: [name]. Returns what is missing or wrongly typed, and the setup the
	import relies on."""
	frappe.only_for(SYNC_ROLES)
	ledgers, stock_items, godowns = _load(ledgers), _load(stock_items), _load(godowns)
	company = company or frappe.defaults.get_global_default("company")
	if not company or not frappe.db.exists("Company", company):
		frappe.throw(_("Company not found: {0}").format(company or "(none)"), frappe.ValidationError)
	abbr = frappe.get_cached_value("Company", company, "abbr")

	missing: dict[str, list] = defaultdict(list)
	wrong: dict[str, list] = defaultdict(list)
	counts: dict[str, dict] = {}

	def tally_up(kind, names, absent):
		counts[kind] = {"inTally": len(names), "missing": len(absent)}
		missing[kind] = sorted(absent)

	# customers and suppliers: by the ledger's name (the migration named them after it)
	for kind, doctype, field in (("customer", "Customer", "customer_name"), ("supplier", "Supplier", "supplier_name")):
		known = {_key(n) for n in frappe.get_all(doctype, pluck="name")} | {_key(n) for n in frappe.get_all(doctype, pluck=field)}
		names = [x["name"] for x in ledgers if x["kind"] == kind]
		tally_up(kind + "s", names, {n for n in names if _key(n) not in known})

	# accounts: every other ledger, resolved as the import does (a group of the same name -> its "(Ledger)" leaf)
	rows = frappe.get_all("Account", filters={"company": company}, fields=["name", "account_name", "account_type", "is_group"])
	by_name = {_key(a.name): a for a in rows}
	by_account_name = {_key(a.account_name): a for a in rows}

	def account(ledger):
		ledger = V._clean(ledger)
		return by_name.get(_key(f"{ledger} - {abbr}")) or by_name.get(_key(ledger)) or by_account_name.get(_key(ledger))

	absent_accounts, group_no_leaf = set(), set()
	account_kinds = [x for x in ledgers if x["kind"] not in ("customer", "supplier")]
	for x in account_kinds:
		found = account(x["name"])
		if found and found.is_group:
			leaf = account(f"{V._clean(x['name'])} (Ledger)")
			if not leaf or leaf.is_group:
				group_no_leaf.add(x["name"])
				continue
			found = leaf
		if not found:
			absent_accounts.add(x["name"])
			continue
		wanted = ACCOUNT_TYPE_FOR_KIND.get(x["kind"])
		if wanted and found.account_type != wanted:
			wrong[f"{x['kind']} ledger whose account is not of type {wanted}"].append(f"{x['name']} ({found.name}: {found.account_type or 'no type'})")
	tally_up("accounts", [x["name"] for x in account_kinds], absent_accounts | group_no_leaf)
	if group_no_leaf:
		wrong["ledger whose name is a GROUP account here, with no \"(Ledger)\" leaf to post to"] = sorted(group_no_leaf)

	# stock items and godowns
	items = {V.item_key(n) for n in frappe.get_all("Item", pluck="name")}
	if isinstance(stock_item_guids, str):
		stock_item_guids = json.loads(stock_item_guids)
	guids = stock_item_guids or {}
	renamed = V.items_by_guid(guids.values())
	tally_up("stockItems", stock_items, {n for n in stock_items if V.item_key(n) not in items and guids.get(n) not in renamed})
	cache: dict = {}
	tally_up("godowns", godowns, {g for g in godowns if not V.resolve_warehouse(V._clean(g), company, cache)})

	return {
		"company": {"name": company, "abbr": abbr},
		"setup": _setup(company),
		"counts": counts,
		"missing": {k: v[:LIST_CAP] for k, v in missing.items()},
		"missingTotal": {k: len(v) for k, v in missing.items()},
		"wrong": {k: sorted(v)[:LIST_CAP] for k, v in wrong.items()},
	}


@frappe.whitelist(methods=["POST"])
def missing_item_groups(groups=None):
	"""Which of these Item Groups the ERP does not have, so the agent's item export lists only those to create."""
	frappe.only_for(SYNC_ROLES)
	return sorted(g for g in _load(groups) if g and not frappe.db.exists("Item Group", g))


def _setup(company: str) -> list[dict]:
	"""What the import relies on that is not a Tally master: [{"check", "ok", "detail"}]."""
	rows = []

	def add(check, ok, detail=""):
		rows.append({"check": check, "ok": bool(ok), "detail": detail})

	from dms_erp.warehouse import tally_settings

	on = V.TALLY_VOUCHERS_ENABLED or tally_settings.import_enabled()
	add("Import switched on (Tally Sync Settings)", on, "" if on else "off: tick \"Pull vouchers from Tally\" in Tally Sync Settings (and remove a 0 for dms_erp_tally_vouchers_enabled in site_config.json)")
	for doctype in V.GUID_DOCTYPES:
		has = frappe.get_meta(doctype).has_field("tally_guid")
		add(f"{doctype} has the Tally id field (tally_guid)", has, "" if has else "missing: the migration creates it; without it a voucher cannot be recognised as already imported")
	for field, label in (("default_receivable_account", "receivable"), ("default_payable_account", "payable")):
		value = frappe.get_cached_value("Company", company, field)
		add(f"Company has a default {label} account", value, value or "set it in the Company")
	add("Price List \"Standard Selling\" exists (used on imported sales)", frappe.db.exists("Price List", "Standard Selling"))
	add("UOM \"peices\" exists (pieces per box, for quantities like 3 Box 4 peices)", frappe.db.exists("UOM", "peices"))
	today = getdate(nowdate())
	year = frappe.db.sql("select name from `tabFiscal Year` where %s between year_start_date and year_end_date and disabled = 0", today)
	add("A Fiscal Year covers today", year, year[0][0] if year else "create it, or imports dated in it fail at submit")
	add("Item TALLY-LEDGER-LINE (made on first use if absent)", True, "exists" if frappe.db.exists("Item", V.LEDGER_LINE_ITEM) else "will be created when first needed")
	return rows
