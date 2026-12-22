"""DMS -> Tally sync agent. Runs on the PC where TallyPrime runs (or anywhere on the
same network), because the cloud ERP cannot reach Tally and Tally cannot push.

Loop: ask the ERP for submitted Sales Invoices ticked "Sync to Tally"
(dms_erp.sales.tally_sync.get_pending_invoices -- the ERP has already turned each
one into a Tally Sales voucher), skip any whose voucher number Tally already has
(so a retry after a lost reply can never create a duplicate), create the rest
through Tally's XML port, and report each outcome back to the ERP.

Standard library only, so the Tally PC needs nothing but Python 3.10+.

    python agent.py --config config.ini          # keep running, doing what Tally Sync Settings in the ERP say
    python agent.py --config config.ini --once   # look at the settings once, do what they call for, exit
    python agent.py --config config.ini --vouchers [--dry-run]   # import the configured window of Tally vouchers, once
    python agent.py --config config.ini --schedule               # ... and again at the times in [schedule]
    python agent.py --config config.ini --check-masters          # before the first import: what Tally has that the ERP lacks
"""

import argparse
import configparser
import csv
import datetime
import html
import json
import logging
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

log = logging.getLogger("tally_sync_agent")


class Config:
	def __init__(self, path):
		cp = configparser.ConfigParser(interpolation=None)
		if not cp.read(path, encoding="utf-8"):
			sys.exit(f"Config file not found: {path}")
		self.erp_url = cp["erp"]["url"].rstrip("/")
		self.api_key = cp["erp"]["api_key"]
		self.api_secret = cp["erp"]["api_secret"]
		self.tally_url = cp["tally"]["url"].rstrip("/")
		# Exactly as Tally shows it, spaces included (e.g. "Pacific Inc  -  (From 1-Apr-2025)").
		self.company = cp["tally"]["company"]
		# Unlicensed (Educational mode) TallyPrime only accepts the 1st, 2nd and 31st of a
		# month -- for testing against one, move each voucher to the 1st of its month.
		# Never set this against a licensed Tally.
		self.educational_mode = cp.getboolean("tally", "educational_mode", fallback=False)
		self.interval = int(cp.get("agent", "interval_seconds", fallback="60"))
		self.batch_size = int(cp.get("agent", "batch_size", fallback="20"))
		# [vouchers]: which Tally vouchers to import and from when; [schedule]: when the agent runs by itself.
		self.voucher_days_back = int(cp.get("vouchers", "from_days_back")) if cp.get("vouchers", "from_days_back", fallback="").strip() else None
		self.voucher_from_date = _yyyymmdd(cp.get("vouchers", "from_date", fallback="")) if cp.get("vouchers", "from_date", fallback="").strip() else None
		self.voucher_types = _canon_types(cp.get("vouchers", "types", fallback=""))
		# Vouchers read from Tally per request. Tally spends about the same time on a request however few
		# it returns (it scans the whole year to find them), so reading in batches is much faster.
		self.read_batch = max(1, int(cp.get("vouchers", "read_batch", fallback="25")))
		self.schedule = parse_schedule({k: v for k, v in (cp.items("schedule") if cp.has_section("schedule") else [])})


# ------------------------------------------------------------------------- ERP


# A 403 "Function ... is not whitelisted" is what Frappe answers when a server worker did not take the
# request as the sync user (one gunicorn worker still on old code, or starting up). The call never ran,
# so asking again is safe and usually lands on a healthy worker. A genuinely bad key answers 401 and a
# wrong role answers 403 with a different message; both still surface once the tries are used up.
ERP_RETRIES = 3
ERP_RETRY_WAIT = 3


def erp_call(cfg, method, http="GET", data=None):
	for attempt in range(1, ERP_RETRIES + 1):
		try:
			return _erp_call_once(cfg, method, http, data)
		except urllib.error.HTTPError as e:
			if e.code != 403 or attempt == ERP_RETRIES:
				raise
			log.warning("ERP answered 403 for %s (try %s of %s); asking again in %ss", method, attempt, ERP_RETRIES, ERP_RETRY_WAIT)
			time.sleep(ERP_RETRY_WAIT)


def auth_hint(code):
	"""Say what a 401/403 from the ERP usually means. The old text blamed the key for both, which sent us
	the wrong way when the real cause was a stale server worker."""
	if code == 401:
		return " -- the ERP did not accept the API key/secret in config.ini (check them for typos or spaces)"
	if code == 403:
		return " -- the ERP did not take this as the sync user. It may be a server worker that is out of date (restart the ERP) or a wrong/blank key in config.ini"
	return ""


def _erp_call_once(cfg, method, http="GET", data=None):
	url = f"{cfg.erp_url}/api/method/{method}"
	body = None
	if http == "GET" and data:
		url += "?" + urllib.parse.urlencode(data)
	elif data is not None:
		body = urllib.parse.urlencode(data).encode()
	req = urllib.request.Request(url, data=body, method=http)
	req.add_header("Authorization", f"token {cfg.api_key}:{cfg.api_secret}")
	req.add_header("Accept", "application/json")
	with urllib.request.urlopen(req, timeout=60) as r:
		return json.loads(r.read().decode("utf-8")).get("message")


# ----------------------------------------------------------------------- Tally


def tally_post(cfg, xml):
	req = urllib.request.Request(cfg.tally_url, data=xml.encode("utf-8"), method="POST")
	req.add_header("Content-Type", "text/xml; charset=utf-8")
	with urllib.request.urlopen(req, timeout=120) as r:
		raw = r.read()
	# Tally answers in UTF-16 or UTF-8 depending on version/settings.
	if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
		return raw.decode("utf-16")
	try:
		return raw.decode("utf-8")
	except UnicodeDecodeError:
		# An item like "Decor" with an accented e arrives as a single Windows-1252 byte; decoding it as
		# UTF-8 with "replace" turned it into a "?" and the item could not be found in the ERP.
		return raw.decode("cp1252", errors="replace")


def tally_find_voucher(cfg, voucher_type, reference):
	"""(voucher number, MASTERID) of the voucher carrying this ERP invoice number as its
	Reference, else None. Matched on Reference, not voucher number: Pacific's Sales
	voucher type numbers itself (PI/NNNNN/26-27) and ignores the number we send."""
	formula = f'$Reference = "{reference}"'
	xml = (
		"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>Collection</TYPE>"
		"<ID>DmsFindVoucher</ID></HEADER><BODY><DESC><STATICVARIABLES>"
		"<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
		f"<SVCURRENTCOMPANY>{escape(cfg.company)}</SVCURRENTCOMPANY>"
		"</STATICVARIABLES><TDL><TDLMESSAGE>"
		# vouchers of this type only (Tally walks just that type's list -- about half the
		# time of filtering every voucher in the company)
		'<COLLECTION NAME="DmsFindVoucher"><TYPE>Vouchers : VoucherType</TYPE>'
		f"<CHILDOF>{escape(voucher_type)}</CHILDOF><BELONGSTO>Yes</BELONGSTO>"
		"<FETCH>VoucherNumber, MasterId</FETCH>"
		"<FILTER>DmsVoucherMatch</FILTER></COLLECTION>"
		f'<SYSTEM TYPE="Formulae" NAME="DmsVoucherMatch">{escape(formula)}</SYSTEM>'
		"</TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
	)
	out = tally_post(cfg, xml)
	m = re.search(r"<VOUCHER [^>]*>(.*?)</VOUCHER>", out, re.DOTALL)
	if not m:
		return None
	number = re.search(r"<VOUCHERNUMBER[^>]*>(.*?)</VOUCHERNUMBER>", m.group(1), re.DOTALL)
	master = re.search(r"<MASTERID[^>]*>\s*(\d+)\s*</MASTERID>", m.group(1))
	return (html.unescape(number.group(1).strip()) if number else ""), (master.group(1) if master else "")


def tally_create_voucher(cfg, voucher_xml):
	"""(ok, error_text). Tally reports per-request counters plus LINEERROR text."""
	xml = (
		"<ENVELOPE><HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER><BODY><IMPORTDATA>"
		"<REQUESTDESC><REPORTNAME>Vouchers</REPORTNAME><STATICVARIABLES>"
		f"<SVCURRENTCOMPANY>{escape(cfg.company)}</SVCURRENTCOMPANY>"
		"</STATICVARIABLES></REQUESTDESC><REQUESTDATA>"
		f'<TALLYMESSAGE xmlns:UDF="TallyUDF">{voucher_xml}</TALLYMESSAGE>'
		"</REQUESTDATA></IMPORTDATA></BODY></ENVELOPE>"
	)
	out = tally_post(cfg, xml)

	def count(tag):
		m = re.search(rf"<{tag}>\s*(-?\d+)\s*</{tag}>", out)
		return int(m.group(1)) if m else 0

	errors = [html.unescape(e).strip() for e in re.findall(r"<LINEERROR>(.*?)</LINEERROR>", out, re.DOTALL)]
	if count("CREATED") >= 1 and not count("ERRORS") and not count("EXCEPTIONS"):
		return True, None
	return False, "; ".join(errors) or f"Tally did not create the voucher: {out.strip()[:500]}"


# ------------------------------------------------------------------------ loop


def _first_of_month(voucher_xml, date):
	first = date[:6] + "01"
	return (
		voucher_xml.replace(f"<DATE>{date}</DATE>", f"<DATE>{first}</DATE>")
		.replace(f"<EFFECTIVEDATE>{date}</EFFECTIVEDATE>", f"<EFFECTIVEDATE>{first}</EFFECTIVEDATE>")
		.replace("</NARRATION>", f" (real date {date[6:]}-{date[4:6]}-{date[:4]}, moved for Educational-mode Tally)</NARRATION>")
	)


def sync_once(cfg, progress=None):
	"""One pass over what the ERP has queued for Tally. Returns {"sent": n, "failed": n, "waiting": bool}
	(waiting: Tally was not reachable, so the rest stay Pending for the next pass)."""
	done = {"sent": 0, "failed": 0, "waiting": False}
	# Everything queued for Tally, Delivery Notes first (an invoice built from one names it).
	pending = erp_call(
		cfg, "dms_erp.warehouse.tally_push.get_pending_documents", http="POST", data={"limit": cfg.batch_size}
	) or []
	say = progress or (lambda *a, **k: None)
	for inv in pending:
		name = inv["name"]
		say(f"Sending {inv['doctype']} {name} to Tally...")
		voucher_xml = inv["voucher_xml"]
		if cfg.educational_mode:
			voucher_xml = _first_of_month(voucher_xml, inv["date"])
		try:
			existing = tally_find_voucher(cfg, inv["voucher_type"], inv["reference"])
			if existing:
				ok, err = True, None
				log.info("%s already in Tally as %s -- marking synced", name, existing[0])
			else:
				ok, err = tally_create_voucher(cfg, voucher_xml)
				existing = tally_find_voucher(cfg, inv["voucher_type"], inv["reference"]) if ok else None
				log.info(
					"%s -> Tally: %s%s", name, f"created {existing[0]}" if ok and existing else "created" if ok else "FAILED", f" ({err})" if err else ""
				)
		except (urllib.error.URLError, OSError) as e:
			# Tally closed / company not open: leave it Pending, try again next pass.
			log.warning("Tally not reachable for %s: %s -- will retry", name, e)
			done["waiting"] = True
			return done
		done["sent" if ok else "failed"] += 1
		say(f"  {name}: created in Tally as {(existing or ('',))[0] or 'a new voucher'}" if ok else f"  {name}: FAILED -- {err}")
		erp_call(
			cfg,
			"dms_erp.warehouse.tally_push.report_result",
			http="POST",
			data={"doctype": inv["doctype"], "name": name, "ok": 1 if ok else 0, "tally_voucher_no": (existing or ("", ""))[0], "error": err or ""},
		)
	if pending:
		log.info("pass done: %d document(s)", len(pending))
	return done


def _tag(block, *names):
	for name in names:
		m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block, re.DOTALL)
		if m and m.group(1).strip():
			return html.unescape(m.group(1).strip())
	return ""


def _tally_export(cfg, kind, rid, static="", tdl=""):
	return tally_post(
		cfg,
		f"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST><TYPE>{kind}</TYPE><ID>{rid}</ID></HEADER>"
		"<BODY><DESC><STATICVARIABLES><SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>"
		f"<SVCURRENTCOMPANY>{escape(cfg.company)}</SVCURRENTCOMPANY>{static}</STATICVARIABLES>{tdl}</DESC></BODY></ENVELOPE>",
	)


VOUCHER_TYPES = (
	"Sales",
	"Delivery Note",
	"Purchase",
	"Purchase (New)",
	"Purchase Transit",
	"Stock Journal",
	"Bank Receipt",
	"Cash Receipt",
	"Bank Payment",
	"Cash Payment",
	"Payment",
	"Contra",
	"Journal",
	"Proforma Invoice",
	"Credit Note",
	"Credit Note ( Purchase)",  # Tally spells it with the space
	"Debit Note",
	"Debit Note (Sales)",
)


def _pull_rank(voucher_type: str) -> int:
	"""Where a voucher type comes in a pull, so that what a voucher needs is in the ERP before it arrives: purchases
	(they make the batches and any missing items), then stock journals (bay moves and re-makes of that stock), then
	what goes out, then returns of it, then the money that settles it. Within one type it stays oldest first.

	Sorting by date alone sent a sale ahead of a later-dated purchase that creates its batch, and it came back "Batch
	not in the ERP" though the purchase was in the same pull."""
	if voucher_type.startswith("Purchase Order") or voucher_type == "Proforma Invoice":
		return 0
	for rank, types in enumerate(
		(
			("Purchase", "Purchase (New)", "Purchase Transit"),
			("Stock Journal",),
			("Delivery Note",),
			("Sales",),
			("Credit Note", "Credit Note ( Purchase)", "Debit Note", "Debit Note (Sales)"),
			("Bank Receipt", "Cash Receipt", "Bank Payment", "Cash Payment", "Payment", "Contra"),
			("Journal",),
		),
		start=1,
	):
		if voucher_type in types:
			return rank
	return 99


def _control_free(text):
	"""Tally sends "&#4; Not Applicable" for an empty tracking slot; keep "Not Applicable"."""
	return re.sub(r"[\x00-\x1f]", "", text or "").strip()


def _voucher_collection(cfg, fetch, where=""):
	filters = "<FILTERS>Pick</FILTERS>" if where else ""
	formula = f'<SYSTEM TYPE="Formulae" NAME="Pick">{where}</SYSTEM>' if where else ""
	return _tally_export(
		cfg,
		"Collection",
		"VchRead",
		tdl=(
			'<TDL><TDLMESSAGE><COLLECTION NAME="VchRead" ISMODIFY="No"><TYPE>Voucher</TYPE>'
			f"{filters}<FETCH>{fetch}</FETCH></COLLECTION>{formula}</TDLMESSAGE></TDL>"
		),
	)


def _yyyymmdd(text):
	"""A date as 2026-08-15, 15-08-2026 or 20260815 -> "20260815"; exits with a clear message if it is none of them."""
	t = text.strip()
	for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y%m%d"):
		try:
			return datetime.datetime.strptime(t, fmt).strftime("%Y%m%d")
		except ValueError:
			pass
	sys.exit(f"config.ini: '{text}' is not a date (use YYYY-MM-DD).")


def _canon_types(text):
	"""The voucher types in config as Tally spells them (it spells one "Credit Note ( Purchase)", with a
	stray space), or None for all of them. An unknown type stops the agent rather than being ignored."""
	names = [t.strip() for t in text.split(",") if t.strip()]
	if not names:
		return None
	squash = lambda x: re.sub(r"\s+", "", x).lower()
	out = []
	for name in names:
		match = next((t for t in VOUCHER_TYPES if squash(t) == squash(name)), None)
		if not match:
			sys.exit(f"config.ini [vouchers] types: '{name}' is not one of: {', '.join(VOUCHER_TYPES)}")
		out.append(match)
	return out


def since_formula(since):
	"""Tally formula: the voucher is dated `since` (YYYYMMDD) or later. Found by testing against Tally:
	the from/to dates sent with a request are ignored (it answers for the whole financial year), and a
	two-sided formula or arithmetic on the date is refused, but this one-sided comparison of year, then
	month, then day is applied and was exact for every start date tried. Tally still checks every
	voucher (about as long as asking for them all), so what it saves is the reply, not the scan."""
	y, m, d = int(since[:4]), int(since[4:6]), int(since[6:8])
	Y, M, D = "$$YearOfDate:$Date", "$$MonthOfDate:$Date", "$$DayOfDate:$Date"
	return f"({Y} > {y}) OR ({Y} = {y} AND {M} > {m}) OR ({Y} = {y} AND {M} = {m} AND {D} >= {d})"


def resolve_since(cfg, today=None):
	"""The first day of the window: config's fixed from_date, else today minus from_days_back, else None (the whole year)."""
	if cfg.voucher_from_date:
		return cfg.voucher_from_date
	if cfg.voucher_days_back is not None:
		return ((today or datetime.date.today()) - datetime.timedelta(days=cfg.voucher_days_back)).strftime("%Y%m%d")
	return None


def tally_voucher_index(cfg, since=None):
	"""[{guid, type, number, date, cancelled, optional}] for the company's vouchers dated `since` or later
	(the whole current financial year when none) -- ids and headings only, the cheap way to find what is
	new (about 13 s for 12,000 vouchers). Never asks for the lines of many vouchers at once: that stalls Tally."""
	xml = _voucher_collection(cfg, "DATE,VOUCHERTYPENAME,VOUCHERNUMBER,GUID,ALTERID,ISCANCELLED,ISOPTIONAL", where=since_formula(since) if since else "")
	out = []
	for block in re.findall(r"<VOUCHER .*?</VOUCHER>", xml, re.DOTALL):
		guid = _tag(block, "GUID")
		if guid:
			out.append(
				{
					"guid": guid,
					"type": _tag(block, "VOUCHERTYPENAME"),
					"number": _tag(block, "VOUCHERNUMBER"),
					"date": re.sub(r"\D", "", _tag(block, "DATE")),
					"cancelled": _tag(block, "ISCANCELLED") == "Yes",
					"optional": _tag(block, "ISOPTIONAL") == "Yes",
				}
			)
	return out


# Pacific's transport details are custom fields in their Tally, so Tally names them by number
# ("UDF:_UDF_788538166" is the transporter). These ids belong to THIS company's Tally: another
# Tally company has other numbers, so they are read from here, not hard-wired into the ERP.
TRANSPORT_UDFS = {
	"transporter": "788538166",
	"lr_no": "788531187",
	"lr_date": "754976756",
	"driver_name": "788538167",
	"driver_phone": "788538168",
	"driver_licence": "788538174",
	"vehicle_owner": "788531216",
	"vehicle_owner_pan": "788531217",
	"transporter_pan": "788538175",
	"transporter_gstin": "788538177",
	"vehicle_permit": "788538176",
}


def _exact(block, *names):
	"""The text of the first non-empty <NAME ...>text</NAME>, matching that tag name only. _tag() allows
	anything after the name, so _tag("REFERENCE") also matched <REFERENCEDATE> and ran on through the
	XML -- harmless with a short field list, wrong once a voucher is fetched in full."""
	for name in names:
		m = re.search(rf"<{re.escape(name)}(?:\s[^>]*)?>(.*?)</{re.escape(name)}>", block, re.DOTALL)
		if m and m.group(1).strip():
			return html.unescape(m.group(1).strip())
	return ""


# Pacific's custom fields for who entered / approved a voucher and every alteration of it, and the
# custom item fields. Like TRANSPORT_UDFS the numbers belong to THIS company's Tally; the names are the
# ones the migration stored them under in the ERP's `tally_udf` fields.
AUDIT_UDFS = {
	"entered_by": "788564185",
	"entered_on": "788564186",
	"approved_by": "788564183",
	"approved_on": "788564184",
	"classification": "788531255",
	"prev_log": "671096245",
}
LOG_GROUP_UDF = "805313969"  # one group per alteration: log no, user, reason, date
LOG_UDFS = {"log_no": "671096242", "user": "788536755", "reason": "788536756", "altered_on": "788536758"}
LINE_UDFS = {
	# Tally keeps a line's total and each batch's own share under different ids: the line (all batches) ...
	"PIITEMSQMTR": "671097642",
	"PIITEMWEIGHT": "671097653",
	"PIITEMUPDATED": "754983739",
	"PIITEMTYPE": "788538153",
	# ... and the batch allocation (equal to the line's on a single-batch line)
	"PIITEMBTACHSQMTR": "671097650",
	"PIITEMQTYVAL": "671097651",
	"PIITEMBATCHWEIGHT": "671097661",
	"PIBATCHITEMTYPE": "788538161",
	"PIVCHRESERVEDSTATUS": "788538164",
}


def _udf(text, uid):
	return _exact(text, f"UDF:_UDF_{uid}")


def _voucher_top(block):
	"""The voucher with its stock and ledger lines taken out: what is left is the voucher's own fields."""
	return re.sub(r"<(ALLINVENTORYENTRIES|LEDGERENTRIES|ALLLEDGERENTRIES)\.LIST>.*?</\1\.LIST>", "", block, flags=re.DOTALL)


def _audit(block):
	"""Who entered and approved the voucher and when, every alteration with its reason, and the custom
	values under the names the ERP keeps them by. Blank ones are left out."""
	groups = re.findall(rf"<UDF:_UDF_{LOG_GROUP_UDF}\.LIST[^>]*>.*?</UDF:_UDF_{LOG_GROUP_UDF}\.LIST>", block, re.DOTALL)
	logs = [{k: _udf(g, uid) for k, uid in LOG_UDFS.items()} for g in groups]
	top = _voucher_top(block)
	top = re.sub(rf"<UDF:_UDF_{LOG_GROUP_UDF}\.LIST[^>]*>.*?</UDF:_UDF_{LOG_GROUP_UDF}\.LIST>", "", top, flags=re.DOTALL)
	a = {k: _udf(top, uid) for k, uid in AUDIT_UDFS.items()}
	udf = {}
	if logs:
		last = logs[-1]
		udf["BESALTERATIONHISTORYLOGS"] = f"{last['log_no']} | {last['user']} | {last['altered_on']}"
	for name, value in (
		("BESALTERATIONHISTORYPREVLOG", a["prev_log"]),
		("PINCSALESVCHCUSTOMERCLASSIFICATIONS", a["classification"]),
		("BESPLVCHENTEREDBY", a["entered_by"]),
		("BESPLVCHENTEREDDATETIME", a["entered_on"]),
		("BESPLVCHAPPROVEDBY", a["approved_by"]),
		("BESPLVCHAPPROVEDON", a["approved_on"]),
	):
		if value:
			udf[name] = value
	return {
		"entered_by": a["entered_by"],
		"entered_on": a["entered_on"],
		"approved_by": a["approved_by"],
		"approved_on": a["approved_on"],
		"classification": a["classification"],
		"alterations": logs,
		"udf": udf,
	}


def _transport(block):
	"""The invoice's e-invoice and transport details: IRN and its acknowledgement, e-way bill, vehicle,
	who entered it, and Pacific's own transporter / LR / driver fields. Blank ones are left out."""
	eway = re.search(r"<EWAYBILLDETAILS\.LIST>.*?</EWAYBILLDETAILS\.LIST>", block, re.DOTALL)
	found = {
		"vehicle": _exact(block, "VEHICLENUMBER") or _exact(block, "BASICSHIPVESSELNO"),
		"eway_bill": _exact(eway.group(0), "BILLNUMBER") if eway else "",
		"irn": _exact(block, "IRN"),
		"irn_ack_no": _exact(block, "IRNACKNO"),
		"irn_ack_date": _exact(block, "IRNACKDATE"),
		"entered_by": _exact(block, "ENTEREDBY"),
	}
	for key, udf in TRANSPORT_UDFS.items():
		found[key] = _exact(block, f"UDF:_UDF_{udf}")
	return {k: v for k, v in found.items() if v}


def _ledger_lines(block):
	"""[{ledger, amount, party, bills, instrument, instrument_date}] for a voucher. An invoice keeps its
	ledgers under LEDGERENTRIES.LIST; a receipt, payment or contra under ALLLEDGERENTRIES.LIST -- the
	second is used when present, so a voucher is never counted twice. `bills` are the invoices a receipt or
	payment settles ("Agst Ref"); `instrument` is the cheque / transfer reference printed on the bank line."""
	lines = re.findall(r"<ALLLEDGERENTRIES\.LIST>.*?</ALLLEDGERENTRIES\.LIST>", block, re.DOTALL) or re.findall(
		r"<LEDGERENTRIES\.LIST>.*?</LEDGERENTRIES\.LIST>", block, re.DOTALL
	)
	out = []
	for line in lines:
		bills = [
			{"name": _exact(b, "NAME"), "type": _exact(b, "BILLTYPE"), "amount": _exact(b, "AMOUNT")}
			for b in re.findall(r"<BILLALLOCATIONS\.LIST>.*?</BILLALLOCATIONS\.LIST>", line, re.DOTALL)
			if _exact(b, "NAME")
		]
		bank = re.search(r"<BANKALLOCATIONS\.LIST>.*?</BANKALLOCATIONS\.LIST>", line, re.DOTALL)
		out.append(
			{
				"ledger": _exact(line, "LEDGERNAME"),
				"amount": _exact(line, "AMOUNT"),
				"party": _exact(line, "ISPARTYLEDGER") == "Yes",
				"bills": bills,
				"instrument": _exact(bank.group(0), "INSTRUMENTNUMBER") if bank else "",
				"instrument_date": re.sub(r"\D", "", _exact(bank.group(0), "INSTRUMENTDATE")) if bank else "",
				"unique_ref": _exact(bank.group(0), "UNIQUEREFERENCENUMBER") if bank else "",
			}
		)
	return out


# "*" is every plain field (and Pacific's custom ones) but NOT the stock and ledger lines: those are
# sub-collections Tally only returns when asked for by name.
FULL_FETCH = "*,ALLINVENTORYENTRIES.*,LEDGERENTRIES.*,ALLLEDGERENTRIES.*"


def tally_voucher_details(cfg, guids):
	"""{guid: voucher in full} for several vouchers in ONE request. Tally scans the whole year to find a
	voucher by id (about 8 s on 12,000), whether it is asked for one or for five, so five in a request took
	9 s against 12 s for one alone; ask for a few dozen at a time, not thousands (that stalls it)."""
	out = {}
	if not guids:
		return out
	xml = _voucher_collection(cfg, FULL_FETCH, where=" OR ".join(f'$GUID = "{g}"' for g in guids))
	for block in re.findall(r"<VOUCHER .*?</VOUCHER>", xml, re.DOTALL):
		d = _voucher_from_block(block)
		if d["guid"]:
			out[d["guid"]] = d
	return out


def tally_voucher_detail(cfg, guid):
	"""One voucher in full, or None."""
	return tally_voucher_details(cfg, [guid]).get(guid)


def _voucher_from_block(block):
	"""One voucher in full: its stock lines [{item, godown, batch, quantity, amount, tracking}], one
	per batch allocation, its tax ledgers, transport and audit details."""
	rows = []
	for line in re.findall(r"<ALLINVENTORYENTRIES\.LIST>.*?</ALLINVENTORYENTRIES\.LIST>", block, re.DOTALL):
		item = _exact(line, "STOCKITEMNAME")
		if not item:
			continue  # a ledger-only line
		allocations = re.findall(r"<BATCHALLOCATIONS\.LIST>.*?</BATCHALLOCATIONS\.LIST>", line, re.DOTALL) or [line]
		line_top = re.sub(r"<BATCHALLOCATIONS\.LIST>.*?</BATCHALLOCATIONS\.LIST>", "", line, flags=re.DOTALL)
		for alloc in allocations:
			udf = {name: v for name, uid in LINE_UDFS.items() if (v := _udf(alloc, uid) or _udf(line_top, uid))}
			rows.append(
				{
					"udf": udf,
					"rate": _exact(line_top, "RATE"),
					"discount": _exact(line_top, "DISCOUNT"),
					"item": item,
					# Which way the line moves stock. Only a Stock Journal needs it: it has both.
					"inward": _exact(line_top, "ISDEEMEDPOSITIVE") == "Yes",
					"godown": _exact(alloc, "GODOWNNAME"),
					"batch": _exact(alloc, "BATCHNAME"),
					"quantity": _exact(alloc, "ACTUALQTY", "BILLEDQTY"),
					"amount": _exact(alloc, "AMOUNT"),
					"tracking": _control_free(_exact(alloc, "TRACKINGNUMBER")),
					# The sales / purchase ledger this line is booked to (inside the item line, not the batch).
					"account": _exact(line, "LEDGERNAME"),
					"hsn": _exact(line, "GSTHSNNAME"),
					# A Purchase Order line's due date, as Tally writes it ("1-Aug-26"); blank on anything else.
					"due": _exact(alloc, "ORDERDUEDATE") or _exact(line, "ORDERDUEDATE"),
				}
			)
	return {
		"guid": _exact(block, "GUID"),
		"type": _exact(block, "VOUCHERTYPENAME"),
		"number": _exact(block, "VOUCHERNUMBER"),
		"date": re.sub(r"\D", "", _exact(block, "DATE")),
		"party": _exact(block, "PARTYLEDGERNAME"),
		"party_gstin": _exact(block, "PARTYGSTIN"),
		# Taxes, round-off, freight (invoices) or the money and the party (receipts, payments, contra):
		# every ledger line, with Tally's sign (negative = debit).
		"ledgers": _ledger_lines(block),
		"transport": _transport(block),
		"audit": _audit(block),
		"reference_date": re.sub(r"\D", "", _exact(_voucher_top(block), "REFERENCEDATE")),
		"reference": _exact(block, "REFERENCE"),
		"narration": _exact(block, "NARRATION"),
		"cancelled": _exact(block, "ISCANCELLED") == "Yes",
		"optional": _exact(block, "ISOPTIONAL") == "Yes",
		"rows": rows,
	}


def tally_items(cfg):
	"""{stock item name: (its stock group, its Tally id)}. The id is what stays when somebody renames an item in
	Tally, so the ERP matches a line by it before the name; the group is where a new item bought from a supplier
	is filed, as the migration did. One small read of the item list (no vouchers)."""
	xml = _tally_export(
		cfg,
		"Collection",
		"ItemIds",
		tdl='<TDL><TDLMESSAGE><COLLECTION NAME="ItemIds" ISMODIFY="No"><TYPE>StockItem</TYPE><FETCH>NAME,PARENT,GUID</FETCH></COLLECTION></TDLMESSAGE></TDL>',
	)
	items = {}
	for block in re.findall(r"<STOCKITEM\b.*?</STOCKITEM>", xml, re.DOTALL):
		m = re.search(r'NAME="([^"]*)"', block)
		name = html.unescape(m.group(1)).strip() if m else _tag(block, "NAME").strip()
		if name:
			items[name] = (_control_free(_tag(block, "PARENT")), _tag(block, "GUID").strip())
	return items


ITEM_COLUMNS = [
	"item_code", "item_name", "item_group", "stock_uom", "is_stock_item", "has_batch_no", "create_new_batch", "is_purchase_item",
	"is_sales_item", "gst_hsn_code", "tally_hsn_code", "tally_gst_rate", "tally_guid", "tally_pieces_per_box", "custom_pieces_per_box",
	"description", "uoms.uom", "uoms.conversion_factor",
]


def tally_item_details(cfg):
	"""[{name, group, guid, unit, hsn, igst}] for every Tally stock item: what a new ERP Item needs and the
	ERP cannot be told by a voucher. One read of the item list (no vouchers, no batches). The latest HSN and
	IGST rate are used, since Tally keeps the earlier ones with their dates."""
	xml = _tally_export(
		cfg,
		"Collection",
		"ItemDetails",
		tdl='<TDL><TDLMESSAGE><COLLECTION NAME="ItemDetails" ISMODIFY="No"><TYPE>StockItem</TYPE><FETCH>NAME,PARENT,GUID,BASEUNITS,HSNDETAILS.LIST,GSTDETAILS.LIST,STATEWISEDETAILS.LIST,RATEDETAILS.LIST</FETCH></COLLECTION></TDLMESSAGE></TDL>',
	)
	out = []
	for block in re.findall(r"<STOCKITEM\b.*?</STOCKITEM>", xml, re.DOTALL):
		m = re.search(r'NAME="([^"]*)"', block)
		name = html.unescape(m.group(1)).strip() if m else _tag(block, "NAME").strip()
		if not name:
			continue
		hsn = [h.strip() for h in re.findall(r"<HSNCODE[^>]*>([^<]*)<", block) if h.strip()]
		igst = [
			g.strip()
			for r in re.findall(r"<RATEDETAILS\.LIST>.*?</RATEDETAILS\.LIST>", block, re.DOTALL)
			if "IGST" in r and "SGST" not in r
			for g in re.findall(r"<GSTRATE[^>]*>([^<]*)<", r)
			if g.strip()
		]
		out.append(
			{
				"name": name,
				"group": _control_free(_tag(block, "PARENT")),
				"guid": _tag(block, "GUID").strip(),
				"unit": html.unescape(_control_free(_tag(block, "BASEUNITS"))).strip(),
				"hsn": html.unescape(hsn[-1]) if hsn else "",
				"igst": igst[-1] if igst else "",
			}
		)
	return out


def new_item_rows(details, missing):
	"""CSV rows (as dicts, in ITEM_COLUMNS) to create the Tally items in `missing` in the ERP, shaped like the migrated
	ones: stock in Box (a Tally "Pack of 100 peices" is one Box here, see the item's own unit table), batch-tracked, the
	piece unit as a second unit when the Tally unit says how many pieces make one, and sellable only with a 6- or
	8-digit HSN (India Compliance refuses a sale without one). A unit other than Box / Pack is the item's own stock unit.
	An item with two units has its second on a row of its own, as Data Import expects a child table."""
	wanted = {n.casefold() for n in missing}
	rows = []
	for d in details:
		if d["name"].casefold() not in wanted:
			continue
		m = re.fullmatch(r"(\S+)(?:\s+of\s+(\d+)\s+(\S+))?", d["unit"] or "")
		unit, per, piece = (m.group(1), int(m.group(2)), m.group(3)) if m and m.group(2) else (m.group(1) if m else "", 0, "")
		if not unit or unit.lower() == "not":
			unit = "Box"
		stock_uom = "Box" if unit.lower() in ("box", "pack") else unit
		units = []
		if per > 1 and piece:
			units.append((piece, round(1 / per, 6)))
		if unit.lower() == "pack":
			units.append(("Pack", 1))
		valid_hsn = bool(re.fullmatch(r"\d{6}|\d{8}", d["hsn"]))
		group = d["group"] if d["group"] and d["group"].lower() != "primary" else "All Item Groups"
		row = {
			"item_code": d["name"], "item_name": d["name"], "item_group": group, "stock_uom": stock_uom,
			"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 0, "is_purchase_item": 1, "is_sales_item": 1 if valid_hsn else 0,
			"gst_hsn_code": d["hsn"] if valid_hsn else "", "tally_hsn_code": d["hsn"], "tally_gst_rate": d["igst"], "tally_guid": d["guid"],
			"tally_pieces_per_box": per or "", "custom_pieces_per_box": per or "", "description": d["name"],
		}
		first = units[0] if units else ("", "")
		rows.append({**row, "uoms.uom": first[0], "uoms.conversion_factor": first[1]})
		for u, f in units[1:]:
			rows.append({"uoms.uom": u, "uoms.conversion_factor": f})
	return rows


def export_items(cfg, out_dir="."):
	"""Write the CSVs that create in the ERP the Tally stock items it lacks (Data Import > Item > Insert New Records) and
	the Item Groups they need that it lacks. Read-only: it only reads Tally and asks the ERP what it already has."""
	import os

	details = tally_item_details(cfg)
	guids = {d["name"]: d["guid"] for d in details if d["guid"]}
	res = erp_call(
		cfg,
		"dms_erp.warehouse.tally_masters.check_tally_masters",
		http="POST",
		data={"stock_items": json.dumps([d["name"] for d in details]), "stock_item_guids": json.dumps(guids), "ledgers": "[]", "godowns": "[]"},
	)
	missing = set((res.get("missing") or {}).get("stockItems") or [])
	rows = new_item_rows(details, missing)
	items = [r for r in rows if r.get("item_code")]
	groups = sorted({r["item_group"] for r in items} - {"All Item Groups"})
	try:
		absent = erp_call(cfg, "dms_erp.warehouse.tally_masters.missing_item_groups", http="POST", data={"groups": json.dumps(groups)}) or []
	except urllib.error.HTTPError:
		absent, note = groups, " (the ERP could not say which exist, so all are listed; skip the ones it already has)"
	else:
		note = ""
	os.makedirs(out_dir, exist_ok=True)
	items_path, groups_path = os.path.join(out_dir, "new_items_from_tally.csv"), os.path.join(out_dir, "new_item_groups_from_tally.csv")
	with open(items_path, "w", newline="", encoding="utf-8") as f:
		w = csv.DictWriter(f, fieldnames=ITEM_COLUMNS)
		w.writeheader()
		w.writerows(rows)
	with open(groups_path, "w", newline="", encoding="utf-8") as f:
		w = csv.writer(f)
		w.writerow(["item_group_name", "parent_item_group", "is_group"])
		w.writerows([g, "All Item Groups", 0] for g in absent)
	no_hsn = sum(1 for r in items if not r["gst_hsn_code"])
	units = {}
	for r in items:
		units[r["stock_uom"]] = units.get(r["stock_uom"], 0) + 1
	print(f"\nTally has {len(details)} stock items; the ERP lacks {len(items)}.")
	print(f"  {items_path}  ({len(items)} items; {no_hsn} without a 6/8-digit HSN are made purchase-only)")
	print(f"  {groups_path}  ({len(absent)} item groups to create first){note}")
	print("  stock units used:", ", ".join(f"{u} {n}" for u, n in sorted(units.items(), key=lambda x: -x[1])))
	return True


def window_text(since, until=None):
	"""The import window in words, for the log and the progress line."""
	if since and until:
		return f"dated {since} to {until}"
	if until:
		return f"dated up to {until}"
	return f"dated {since} or later" if since else "this year"


def send_vouchers(cfg, dry_run=False, since=None, limit=None, types=None, progress=None, until=None):
	say = progress or (lambda *a, **k: None)
	say(f"Reading the voucher list from Tally ({window_text(since, until) if (since or until) else 'from the start of the year'})...")
	index = tally_voucher_index(cfg, since)
	if until:
		# The end of the window is applied here, not asked of Tally: the list is already cut at `since`, and filtering the
		# rest locally keeps the one Tally query (heavy ones stall Tally) exactly as it was.
		index = [v for v in index if v["date"] <= until]
	by_type = {}
	for v in index:
		by_type[v["type"]] = by_type.get(v["type"], 0) + 1
	log.info(
		"Tally has %d voucher(s) %s: %s",
		len(index),
		window_text(since, until),
		", ".join(f"{t} {n}" for t, n in sorted(by_type.items(), key=lambda x: -x[1])[:8]),
	)
	kinds = tuple(types) if types else VOUCHER_TYPES
	of_kind = [v for v in index if v["type"] in kinds and (not since or v["date"] >= since)]
	# Tally already says in the headings which are cancelled or optional: they are never imported, so
	# they are not read in full (they are never in the ERP, so they would be read again on every run).
	wanted = [v for v in of_kind if not (v["cancelled"] or v["optional"])]
	log.info("%d of them are %s; %d cancelled or optional left alone", len(wanted), "/".join(kinds), len(of_kind) - len(wanted))
	left_alone = len(of_kind) - len(wanted)
	say(f"Tally has {len(index)} voucher(s) in the window: {len(wanted)} of the chosen types, {left_alone} cancelled or optional left alone.")
	if not wanted:
		return f"Nothing to pull: no voucher of the ticked types in the window ({left_alone} cancelled left alone)."
	guids = [v["guid"] for v in wanted]
	new = set()
	for start in range(0, len(guids), 3000):
		chunk = guids[start : start + 3000]
		new.update(erp_call(cfg, "dms_erp.warehouse.tally_vouchers.filter_new_tally_vouchers", http="POST", data={"guids": json.dumps(chunk)}) or [])
	fresh = sorted((v for v in wanted if v["guid"] in new), key=lambda v: (_pull_rank(v["type"]), v["date"], v["number"]))
	log.info("%d are not in the ERP yet", len(fresh))
	say(f"{len(fresh)} of them are not in the ERP yet.")
	if limit:
		fresh = fresh[:limit]
	if not fresh:
		return f"Nothing new: {len(wanted)} voucher(s) checked, all already in the ERP ({left_alone} cancelled left alone)."
	if dry_run:
		for v in fresh[:20]:
			log.info("  new: %s | %s | %s", v["date"], v["type"], v["number"])
		details = tally_voucher_details(cfg, [v["guid"] for v in fresh[:3]])
		for v in fresh[:3]:
			d = details.get(v["guid"])
			log.info("  %s %s: %d stock line(s), e.g. %s", v["type"], v["number"], len(d["rows"]) if d else 0, d["rows"][0] if d and d["rows"] else "-")
		log.info("dry run: nothing sent to the ERP")
		return f"Dry run: {len(fresh)} new voucher(s), nothing sent."
	made, unplaced, ignored, already = 0, [], {}, 0
	submitted, not_submitted = 0, []
	new_items, new_batches = [], []
	items = None  # read once, and only if a voucher has stock lines (a receipt or payment has none)
	done = 0
	for start in range(0, len(fresh), cfg.read_batch):
		chunk = fresh[start : start + cfg.read_batch]
		say(f"Reading vouchers {start + 1} to {start + len(chunk)} of {len(fresh)} from Tally...", done=start, total=len(fresh))
		details = tally_voucher_details(cfg, [v["guid"] for v in chunk])
		batch = []
		for v in chunk:
			d = details.get(v["guid"])
			if not d:
				log.warning("  %s %s was not returned by Tally this time; it will be tried again on the next run", v["type"], v["number"])
				continue
			for row in d["rows"]:
				if items is None:
					items = tally_items(cfg)
				row["item_group"], row["item_guid"] = items.get(row["item"].strip(), ("", ""))
			batch.append(d)
		done += len(chunk)
		if not batch:
			continue
		res = erp_call(cfg, "dms_erp.warehouse.tally_vouchers.receive_tally_vouchers", http="POST", data={"vouchers": json.dumps(batch)})
		made += len(res.get("created") or [])
		new_items += res.get("newItems") or []
		new_batches += res.get("newBatches") or []
		already += res.get("alreadyInErp") or 0
		submitted += res.get("submitted") or 0
		not_submitted += res.get("notSubmitted") or []
		unplaced += res.get("unplaced") or []
		for why, count in (res.get("ignored") or {}).items():
			ignored[why] = ignored.get(why, 0) + count
		log.info("  %d/%d vouchers read and sent", done, len(fresh))
		say(
			f"Sent {len(batch)}: {len(res.get('created') or [])} draft(s) made, {len(res.get('unplaced') or [])} could not be placed, "
			f"{res.get('alreadyInErp') or 0} already in the ERP."
			+ (f" {res.get('submitted') or 0} submitted automatically, {len(res.get('notSubmitted') or [])} left as drafts." if res.get("submitted") or res.get("notSubmitted") else ""),
			done=done,
			total=len(fresh),
		)
		for u in (res.get("unplaced") or [])[:10]:
			say(f"  not placed: {u['type']} {u['voucher']} -- {u['reason']}")
		for u in (res.get("notSubmitted") or [])[:10]:
			say(f"  left as a draft: {u['type']} {u['voucher']} ({u['name']}) -- {u['reason']}")
	log.info("draft documents made: %d (already in the ERP %d, not placed %d)", made, already, len(unplaced))
	if new_items or new_batches:
		log.info("  created for review: %d new item(s), %d new batch(es)", len(new_items), len(new_batches))
		for i in new_items[:20]:
			log.info("    new item: %s (group %s)", i["item"], i["group"])
	for why, count in ignored.items():
		log.info("  left alone x%s: %s", count, why)
	for u in unplaced[:20]:
		log.warning("  not placed: %s %s -- %s", u["type"], u["voucher"], u["reason"])
	for u in not_submitted[:20]:
		log.warning("  left as a draft: %s %s (%s) -- %s", u["type"], u["voucher"], u["name"], u["reason"])
	return (
		f"{made} draft(s) made from {len(fresh)} new voucher(s)"
		+ (f", {submitted} of them submitted automatically ({len(not_submitted)} left as drafts: see the log)" if submitted or not_submitted else "")
		+ f"; {len(unplaced)} could not be placed (see the log); "
		f"{len(wanted) - len(fresh)} already in the ERP; {left_alone} cancelled left alone."
	)


# ------------------------------------------------------------ masters check

# A ledger's kind decides how the ERP looks for it: a debtor / creditor is a Customer / Supplier, anything
# else is an Account (and a bank, cash, tax or round-off one must also be of that Account type).
ROOT_KIND = {
	"sundry debtors": "customer",
	"sundry creditors": "supplier",
	"bank accounts": "bank",
	"bank od a/c": "bank",
	"cash-in-hand": "cash",
	"duty & taxes": "tax",
	"duties & taxes": "tax",
}
RESERVED_LEDGERS = {"Profit & Loss A/c"}  # Tally's own, never on a voucher


def _tally_names(cfg, obj, tag):
	"""[(name, parent)] for every Tally master of one kind (Group, Ledger, StockItem, Godown): names and
	parents only, one small read, no vouchers and no batches (asking for those stalls Tally)."""
	xml = _tally_export(
		cfg,
		"Collection",
		f"Masters{obj}",
		tdl=f'<TDL><TDLMESSAGE><COLLECTION NAME="Masters{obj}" ISMODIFY="No"><TYPE>{obj}</TYPE><FETCH>NAME,PARENT</FETCH></COLLECTION></TDLMESSAGE></TDL>',
	)
	out = []
	for block in re.findall(rf"<{tag}\b.*?</{tag}>", xml, re.DOTALL):
		m = re.search(r'NAME="([^"]*)"', block)
		name = html.unescape(m.group(1)).strip() if m else _tag(block, "NAME").strip()
		if name:
			out.append((name, _control_free(_tag(block, "PARENT"))))
	return out


def ledger_kind(name, parent, group_parent):
	"""customer / supplier / bank / cash / tax / roundoff / account. The ledger's group and then each group
	above it are looked at, and the first one that is Sundry Debtors, Sundry Creditors, Bank Accounts, Cash-in-
	Hand or Duties & Taxes decides (a debtor's group may be nested several deep). Those are not top-level
	groups in Tally -- Sundry Debtors sits under Current Assets -- so the walk must not go up to the top
	first; it stops at the first match, and ends at a group with no parent or one already seen."""
	group, seen = parent, set()
	kind = "account"
	while group and group not in seen:
		if group.strip().lower() in ROOT_KIND:
			kind = ROOT_KIND[group.strip().lower()]
			break
		seen.add(group)
		group = group_parent.get(group, "")
	if kind == "account" and "round off" in name.lower():
		kind = "roundoff"
	return kind


def tally_masters(cfg):
	groups = dict(_tally_names(cfg, "Group", "GROUP"))
	ledgers = [{"name": n, "kind": ledger_kind(n, p, groups)} for n, p in _tally_names(cfg, "Ledger", "LEDGER") if n not in RESERVED_LEDGERS]
	items = tally_items(cfg)
	return {
		"ledgers": ledgers,
		"stock_items": list(items),
		"stock_item_guids": {name: guid for name, (_, guid) in items.items() if guid},
		"godowns": [n for n, _ in _tally_names(cfg, "Godown", "GODOWN")],
	}


def check_masters(cfg, out_path=None):
	"""Which of Tally's customers, suppliers, ledgers, stock items and godowns the ERP does not have, which
	ledgers are of the wrong Account type, and the settings the import relies on. Prints a summary, writes
	every finding to a CSV (opens in Excel) and returns True when nothing needs fixing."""
	masters = tally_masters(cfg)
	by_kind = {}
	for x in masters["ledgers"]:
		by_kind[x["kind"]] = by_kind.get(x["kind"], 0) + 1
	log.info(
		"Tally has %d ledger(s) (%s), %d stock item(s), %d godown(s)",
		len(masters["ledgers"]),
		", ".join(f"{k} {n}" for k, n in sorted(by_kind.items(), key=lambda x: -x[1])),
		len(masters["stock_items"]),
		len(masters["godowns"]),
	)
	res = erp_call(
		cfg,
		"dms_erp.warehouse.tally_masters.check_tally_masters",
		http="POST",
		data={k: json.dumps(v) for k, v in masters.items()},
	)
	print(f"\nERP company: {res['company']['name']} (abbreviation {res['company']['abbr']})  --  Tally company in config: {cfg.company}")
	print("\nSETTINGS THE IMPORT RELIES ON")
	for row in res["setup"]:
		print(f"   {'OK     ' if row['ok'] else 'FIX    '} {row['check']}" + (f"  [{row['detail']}]" if row["detail"] and not row["ok"] else ""))
	labels = {"customers": "Customers (debtor ledgers)", "suppliers": "Suppliers (creditor ledgers)", "accounts": "Accounts (other ledgers)", "stockItems": "Items (stock items)", "godowns": "Warehouses (godowns)"}
	print("\nTALLY MASTERS THE ERP DOES NOT HAVE")
	rows = []
	for key, label in labels.items():
		c = res["counts"].get(key, {"inTally": 0, "missing": 0})
		print(f"   {label:32} in Tally {c['inTally']:6}   missing in the ERP {c['missing']:6}")
		for name in res["missing"].get(key, []):
			rows.append((label, name, "not in the ERP"))
	for key, names in res["missing"].items():
		for name in names[:10]:
			print(f"        - {key}: {name}")
		if len(names) > 10:
			print(f"        ... and {res['missingTotal'][key] - 10} more (all in the CSV)")
	if res["wrong"]:
		print("\nIN THE ERP BUT SET UP WRONG")
		for problem, names in res["wrong"].items():
			print(f"   {problem}: {len(names)}")
			for name in names[:10]:
				print(f"        - {name}")
			rows += [("Account", name, problem) for name in names]
	out_path = out_path or "masters_report.csv"
	with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
		w = csv.writer(f)
		w.writerow(["What", "Name", "Problem"])
		w.writerows(rows)
		for row in res["setup"]:
			if not row["ok"]:
				w.writerow(["Setting", row["check"], row["detail"]])
	problems = len(rows) + sum(1 for r in res["setup"] if not r["ok"])
	print(f"\n{'Nothing to fix.' if not problems else str(problems) + ' thing(s) to fix'} -- full list written to {out_path}")
	return not problems


# ------------------------------------------------------------ creating the missing masters

MASTER_KINDS = ("accounts", "items", "customers", "suppliers", "godowns")
MASTER_BATCH = 100
# An account is placed in a tree that ERPNext re-numbers on each insert, so far fewer go in one request: a request that
# outlives the agent's wait is reported as failed while the ERP is still creating them.
MASTER_BATCH_OF = {"accounts": 10, "godowns": 100}


def tally_party_details(cfg):
	"""{ledger name: its group, address lines, state, PIN code, country and GSTIN} for every Tally ledger: what a
	new Customer or Supplier needs. One read of the ledger list (no vouchers)."""
	xml = _tally_export(
		cfg,
		"Collection",
		"PartyDetails",
		tdl='<TDL><TDLMESSAGE><COLLECTION NAME="PartyDetails" ISMODIFY="No"><TYPE>Ledger</TYPE><FETCH>NAME,PARENT,ADDRESS.LIST,LEDSTATENAME,PINCODE,COUNTRYNAME,PARTYGSTIN,LEDMAILINGDETAILS.LIST,LEDGSTREGDETAILS.LIST</FETCH></COLLECTION></TDLMESSAGE></TDL>',
	)

	def clean(text):
		return html.unescape(_control_free(text)).strip()

	def last(tag, block):
		found = [clean(x) for x in re.findall(rf"<{tag}\b[^>]*>([^<]*)</{tag}>", block)]
		return next((x for x in reversed(found) if x and x.lower() != "not applicable"), "")

	out = {}
	for block in re.findall(r"<LEDGER\b.*?</LEDGER>", xml, re.DOTALL):
		m = re.search(r'NAME="([^"]*)"', block)
		name = html.unescape(m.group(1)).strip() if m else ""
		if not name:
			continue
		# the latest mailing details win; older Tally data only has the ledger's own address list
		lists = re.findall(r"<ADDRESS\.LIST\b[^>]*>(.*?)</ADDRESS\.LIST>", block, re.DOTALL)
		address = [clean(x) for x in re.findall(r"<ADDRESS\b[^>]*>([^<]*)</ADDRESS>", lists[-1])] if lists else []
		out[name] = {
			"name": name,
			"group": clean(_tag(block, "PARENT")),
			"address": [a for a in address if a],
			"state": last("LEDSTATENAME", block) or last("STATE", block),
			"pincode": last("PINCODE", block),
			"country": last("COUNTRYNAME", block) or last("COUNTRY", block),
			"gstin": last("GSTIN", block) or last("PARTYGSTIN", block),
		}
	return out


def pull_masters(cfg, kinds, dry_run=False, progress=None):
	"""Create in the ERP the Tally masters of the chosen kinds that it lacks (see dms_erp.warehouse.tally_master_pull).
	Returns a line saying what happened."""
	say = progress or (lambda message, done=None, total=None: None)
	kinds = [k for k in MASTER_KINDS if k in (kinds or [])]
	if not kinds:
		return ""
	say(f"Checking which {', '.join(kinds)} the ERP lacks...")
	masters = tally_masters(cfg)
	res = erp_call(cfg, "dms_erp.warehouse.tally_masters.check_tally_masters", http="POST", data={k: json.dumps(v) for k, v in masters.items()})
	missing = res.get("missing") or {}
	want = {}
	if "accounts" in kinds:
		names = set(missing.get("accounts") or [])
		group_of = dict(_tally_names(cfg, "Ledger", "LEDGER")) if names else {}
		kind_of = {x["name"]: x["kind"] for x in masters["ledgers"]}
		want["accounts"] = [{"name": n, "group": group_of[n], "kind": kind_of.get(n, "account")} for n in missing.get("accounts") or [] if n in group_of]
	if "items" in kinds:
		names = set(missing.get("stockItems") or [])
		want["items"] = [d for d in tally_item_details(cfg) if d["name"] in names] if names else []
	parties = None
	for kind in ("customers", "suppliers"):
		if kind in kinds:
			names = missing.get(kind) or []
			if names and parties is None:
				parties = tally_party_details(cfg)
			want[kind] = [parties[n] for n in names if n in parties] if names else []
	if "godowns" in kinds:
		names = set(missing.get("godowns") or [])
		tree = _tally_names(cfg, "Godown", "GODOWN") if names else []
		parents = {p for _, p in tree}
		above = dict(tree)

		def depth(godown):
			seen = set()
			while godown in above and godown not in seen:
				seen.add(godown)
				godown = above[godown]
			return len(seen)

		# parents first, so that a list too long for one request still finds each parent already made
		want["godowns"] = [{"name": n, "parent": p, "has_children": n in parents} for n, p in sorted(tree, key=lambda x: depth(x[0])) if n in names]
	# a name the ERP lacks whose details Tally did not give back is reported, never dropped quietly
	asked = {"accounts": "accounts", "items": "stockItems", "customers": "customers", "suppliers": "suppliers", "godowns": "godowns"}
	unreadable = [{"kind": kind, "name": n} for kind in kinds for n in missing.get(asked[kind]) or [] if n not in {r["name"] for r in want.get(kind, [])}]
	found = ", ".join(f"{len(v)} {k}" for k, v in want.items())
	log.info("masters the ERP lacks: %s", found)
	say(f"Masters the ERP lacks: {found}.")
	if dry_run:
		for kind, records in want.items():
			for r in records[:10]:
				log.info("  new %s: %s", kind, r["name"])
		log.info("dry run: no master sent to the ERP")
		return f"Dry run: {found} would be created."
	created, skipped, notes = {}, [], []
	requests = [("unreadable", unreadable)] if unreadable else []
	for kind, records in want.items():
		size = MASTER_BATCH_OF.get(kind, MASTER_BATCH)
		requests += [(kind, records[start : start + size]) for start in range(0, len(records), size)]
	for kind, records in requests:
		out = erp_call(cfg, "dms_erp.warehouse.tally_master_pull.receive_tally_masters", http="POST", data={kind: json.dumps(records)})
		for k, names in (out.get("created") or {}).items():
			created[k] = created.get(k, 0) + len(names)
			for n in names:
				log.info("  created %s: %s", k, n)
		skipped += out.get("skipped") or []
		notes += out.get("notes") or []
	for x in skipped:
		log.warning("  master not created: %s %s -- %s", x["kind"], x["name"], x["reason"])
	for x in skipped[:30]:
		say(f"  master not created: {x['name']} -- {x['reason']}")
	for x in notes[:30]:
		log.info("  note: %s %s -- %s", x["kind"], x["name"], x["note"])
		say(f"  note: {x['name']} -- {x['note']}")
	made = ", ".join(f"{n} {k}" for k, n in created.items()) or "none"
	summary = f"Masters created: {made}" + (f"; {len(skipped)} not created (see the Tally Sync Log)" if skipped else "")
	log.info(summary)
	say(summary + ".")
	return summary


# ------------------------------------------------------------- the service

AGENT_VERSION = "dms tally agent 2026-12-19 proforma"
# A timetabled run that could not start within this long of its time is dropped, not run late (see service_tick).
MISSED_AFTER = datetime.timedelta(minutes=10)


def fetch_settings(cfg):
	"""What the ERP's Tally Sync Settings say to do now, or None (ERP unreachable, or an ERP without the
	settings yet). Asking is also how the agent tells the ERP it is alive."""
	try:
		return erp_call(cfg, "dms_erp.warehouse.tally_settings.get_agent_settings", http="POST", data={"agent_version": AGENT_VERSION})
	except urllib.error.HTTPError as e:
		hint = auth_hint(e.code) or " -- is the ERP up to date (Tally Sync Settings)?"
		log.error("ERP answered %s when asked for the Tally Sync Settings%s", e.code, hint)
	except (urllib.error.URLError, OSError) as e:
		log.warning("ERP not reachable: %s", e)
	return None


def report_progress(cfg, direction, message, done=None, total=None, start=False):
	"""Tell the ERP what the agent is doing this moment: the settings page shows it live. Best effort -- a failure
	to report must never stop the work it is reporting on."""
	try:
		data = {"direction": direction, "message": message, "start": 1 if start else 0}
		if done is not None:
			data["done"] = done
		if total is not None:
			data["total"] = total
		erp_call(cfg, "dms_erp.warehouse.tally_settings.report_progress", http="POST", data=data)
	except Exception as e:  # noqa: BLE001 -- by design, see the docstring
		log.debug("could not report progress: %s", e)


def report_run(cfg, direction, summary):
	try:
		erp_call(cfg, "dms_erp.warehouse.tally_settings.report_agent_run", http="POST", data={"direction": direction, "summary": summary})
	except (urllib.error.URLError, OSError) as e:
		log.warning("could not tell the ERP how the %s run went: %s", direction, e)


def service_tick(cfg, state, clock=datetime.datetime.now):
	"""One look at the ERP's settings and the work they call for. ERP -> Tally: when it is switched on,
	whatever the ERP has queued is sent (every look; a "Sync now" just makes sure a pass happens at once).
	Tally -> ERP: when its time comes (or "Run now" was pressed) the window of vouchers is pulled."""
	settings = fetch_settings(cfg)
	if settings is None:
		return
	# ---- ERP -> Tally
	if settings.get("pushEnabled") and settings.get("pushTypes"):
		try:
			started = []

			def say_push(message, done=None, total=None):
				report_progress(cfg, "push", message, done, total, start=not started)
				started.append(1)

			done = sync_once(cfg, say_push)
			if settings.get("pushRunRequestedOn") or done["sent"] or done["failed"]:
				report_run(cfg, "push", f"{done['sent']} sent to Tally, {done['failed']} failed" + (" (Tally not reachable; will retry)" if done["waiting"] else ""))
		except urllib.error.HTTPError as e:
			log.error("ERP returned %s while sending to Tally: %s", e.code, e.read()[:300])
		except (urllib.error.URLError, OSError) as e:
			log.warning("could not send to Tally: %s", e)
	elif settings.get("pushRunRequestedOn"):
		report_run(cfg, "push", "ERP to Tally is switched off, so nothing was sent.")
	# ---- Tally -> ERP
	imp = settings.get("import") or {}
	if not settings.get("importEnabled"):
		state["next_import"] = None
		if imp.get("runRequestedOn"):
			report_run(cfg, "import", "Tally to ERP is switched off, so nothing was pulled.")
		return
	schedule = parse_schedule(imp.get("schedule") or {})
	key = json.dumps(imp.get("schedule") or {}, sort_keys=True)
	if state.get("schedule_key") != key:  # first look, or staff changed the timetable
		state["schedule_key"], state["next_import"] = key, next_run(schedule, clock()) if schedule else None
		if schedule:
			log.info("Tally -> ERP: %s; next run at %s", describe_schedule(schedule), state["next_import"].strftime("%Y-%m-%d %H:%M"))
	# A planned time that passed while this PC was off, asleep or could not reach the ERP is not made up for: a pull
	# starting at some odd hour of the working day is one nobody asked for, and it slows Tally for whoever is in it.
	# The next planned time takes it (a pull picks up everything still missing, so nothing is lost by waiting).
	planned = state.get("next_import")
	if planned and clock() - planned > MISSED_AFTER:
		state["next_import"] = next_run(schedule, clock()) if schedule else None
		log.warning("the run planned for %s was missed; not run late, next one at %s", planned.strftime("%Y-%m-%d %H:%M"), state["next_import"])
	due = bool(imp.get("runRequestedOn")) or bool(state.get("next_import") and clock() >= state["next_import"])
	if not due:
		return
	# Staff can set a fixed window; without a from date it is "this many days back", as before.
	if imp.get("fromDate"):
		since = _yyyymmdd(imp["fromDate"])
	else:
		since = (datetime.date.today() - datetime.timedelta(days=max(0, int(imp.get("daysBack") or 0)))).strftime("%Y%m%d")
	until = _yyyymmdd(imp["toDate"]) if imp.get("toDate") else None
	window = {"until": until} if until else {}
	types = imp.get("types") or []
	masters = imp.get("masters") or []
	if not types and not masters:
		summary = "No voucher types are ticked, so nothing was pulled."
	else:
		log.info("Tally -> ERP run: vouchers %s", window_text(since, until))
		report_progress(cfg, "import", f"Run started on the Tally PC: vouchers {window_text(since, until)}.", start=True)
		try:
			say = lambda m, done=None, total=None: report_progress(cfg, "import", m, done, total)
			# masters first: a voucher that names a new dealer or item can then be placed in the same run
			done_masters = pull_masters(cfg, masters, progress=say) if masters else ""
			pulled = send_vouchers(cfg, False, since, None, types, progress=say, **window) if types else ""
			parts = [x for x in (done_masters, pulled) if x]
			summary = parts[0] if len(parts) == 1 else ". ".join(x.rstrip(".") for x in parts) + "."
		except urllib.error.HTTPError as e:
			summary = f"The ERP refused ({e.code}): {e.read()[:200].decode('utf-8', 'replace')}"
			log.error(summary)
		except (urllib.error.URLError, OSError) as e:
			summary = f"Could not reach Tally or the ERP: {e}"
			log.warning(summary)
		except Exception as e:  # by design: one bad run must not end the service
			summary = f"The run failed: {e}"
			log.exception("this run failed; the service carries on")
	report_run(cfg, "import", summary)
	state["next_import"] = next_run(schedule, clock()) if schedule else None


def run_service(cfg, sleep=time.sleep, clock=datetime.datetime.now, max_ticks=None):
	"""The normal way to run the agent: forever, looking at the ERP's settings every `interval_seconds`."""
	log.info("agent running for %s -> Tally %s (company %r); looking at the ERP's Tally Sync Settings every %ss", cfg.erp_url, cfg.tally_url, cfg.company, cfg.interval)
	state, ticks = {}, 0
	while max_ticks is None or ticks < max_ticks:
		try:
			service_tick(cfg, state, clock)
		except Exception:  # by design: the service must outlive any one failure
			log.exception("this look at the ERP failed; trying again next time")
		ticks += 1
		if max_ticks is None or ticks < max_ticks:
			sleep(cfg.interval)


# ---------------------------------------------------------------- the schedule

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _hhmm(text):
	m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text)
	if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
		sys.exit(f"config.ini [schedule]: '{text}' is not a time (use HH:MM, 24-hour).")
	return int(m.group(1)), int(m.group(2))


def parse_schedule(items):
	"""The [schedule] section as {"daily": [(h, m)], "weekly": [(weekday, h, m)], "every": minutes,
	"between": ((h, m), (h, m))}, or None when nothing is set. Styles may be combined."""
	items = {k.lower(): v.strip() for k, v in items.items() if v and v.strip()}
	sched = {}
	if items.get("run_daily_at"):
		sched["daily"] = [_hhmm(t) for t in items["run_daily_at"].split(",")]
	if items.get("run_weekly"):
		weekly = []
		for part in items["run_weekly"].split(","):
			day, _, at = part.strip().partition(" ")
			if day[:3].lower() not in WEEKDAYS:
				sys.exit(f"config.ini [schedule] run_weekly: '{day}' is not a weekday (Mon, Tue, ...).")
			weekly.append((WEEKDAYS.index(day[:3].lower()), *_hhmm(at)))
		sched["weekly"] = weekly
	if items.get("run_every_minutes"):
		sched["every"] = max(1, int(items["run_every_minutes"]))
		if items.get("run_between"):
			lo, _, hi = items["run_between"].partition("-")
			sched["between"] = (_hhmm(lo), _hhmm(hi))
	return sched or None


def _in_window(moment, window):
	(h1, m1), (h2, m2) = window
	t, lo, hi = moment.hour * 60 + moment.minute, h1 * 60 + m1, h2 * 60 + m2
	return lo <= t <= hi if lo <= hi else (t >= lo or t <= hi)


def next_run(sched, now):
	"""The first time after `now` the schedule says to run (the earliest of its styles)."""
	candidates = []
	for h, m in sched.get("daily", []):
		at = now.replace(hour=h, minute=m, second=0, microsecond=0)
		candidates.append(at if at > now else at + datetime.timedelta(days=1))
	for weekday, h, m in sched.get("weekly", []):
		at = (now + datetime.timedelta(days=(weekday - now.weekday()) % 7)).replace(hour=h, minute=m, second=0, microsecond=0)
		candidates.append(at if at > now else at + datetime.timedelta(days=7))
	if sched.get("every"):
		at = (now + datetime.timedelta(minutes=sched["every"])).replace(second=0, microsecond=0)
		window = sched.get("between")
		if window and not _in_window(at, window):
			# outside the hours: the next time the window opens
			(h, m) = window[0]
			opens = at.replace(hour=h, minute=m)
			at = opens if opens > at else opens + datetime.timedelta(days=1)
		candidates.append(at)
	return min(candidates)


def describe_schedule(sched):
	parts = []
	if sched.get("daily"):
		parts.append("daily at " + ", ".join(f"{h:02d}:{m:02d}" for h, m in sched["daily"]))
	if sched.get("weekly"):
		parts.append("weekly " + ", ".join(f"{WEEKDAYS[d].title()} {h:02d}:{m:02d}" for d, h, m in sched["weekly"]))
	if sched.get("every"):
		window = sched.get("between")
		parts.append(f"every {sched['every']} min" + (f" between {window[0][0]:02d}:{window[0][1]:02d} and {window[1][0]:02d}:{window[1][1]:02d}" if window else ""))
	return "; ".join(parts)


def run_scheduled(cfg, sleep=time.sleep, clock=datetime.datetime.now, max_runs=None):
	"""Keep running: wait for the next time in [schedule], import the window from [vouchers], repeat. A run
	that fails (Tally closed, ERP unreachable) is logged and the schedule carries on with the next one;
	each import is safe to repeat because the ERP skips every voucher it already holds."""
	if not cfg.schedule:
		sys.exit("config.ini has no [schedule] (run_daily_at, run_weekly or run_every_minutes).")
	log.info("importing Tally vouchers %s", describe_schedule(cfg.schedule))
	runs = 0
	while max_runs is None or runs < max_runs:
		when = next_run(cfg.schedule, clock())
		log.info("next run at %s", when.strftime("%Y-%m-%d %H:%M"))
		while clock() < when:
			sleep(min(30, max((when - clock()).total_seconds(), 0.1)))
		since = resolve_since(cfg)
		log.info("run: vouchers dated %s or later", since or "the start of the year")
		try:
			send_vouchers(cfg, False, since, None, cfg.voucher_types)
		except urllib.error.HTTPError as e:
			log.error("ERP returned %s: %s", e.code, e.read()[:300])
		except (urllib.error.URLError, OSError) as e:
			log.warning("could not reach the ERP or Tally: %s", e)
		except Exception:  # by design: one bad run must not end the schedule
			log.exception("this run failed; the schedule carries on")
		runs += 1


def main():
	ap = argparse.ArgumentParser(description="DMS -> Tally sales invoice sync agent")
	ap.add_argument("--config", default="config.ini")
	ap.add_argument("--service", action="store_true", help="the normal way to run: keep running, doing what the ERP's Tally Sync Settings say (this is also what running with no option does)")
	ap.add_argument("--once", action="store_true", help="with --service (or no option): look at the settings once, do what they call for, and exit")
	ap.add_argument("--dry-run", action="store_true", help="with --vouchers: show what is new, send nothing")
	ap.add_argument("--limit", type=int, help="with --vouchers: only the first N new vouchers (a quick trial)")
	ap.add_argument("--vouchers", action="store_true", help="read new Sales / Delivery Note / Purchase / receipt / payment / contra / credit and debit note vouchers from Tally and send them to the ERP as drafts (Delivery Note, Sales / Purchase Invoice and their returns, Payment Entry, Journal Entry), exit")
	ap.add_argument("--until", metavar="YYYYMMDD", help="with --vouchers: only vouchers dated this day or earlier (default: no end)")
	ap.add_argument("--since", metavar="YYYYMMDD", help="with --vouchers: only vouchers dated this day or later (default: config.ini [vouchers] from_date / from_days_back)")
	ap.add_argument("--masters", metavar="KIND[,KIND]", help="create in the ERP the Tally masters it lacks: accounts, items, customers, suppliers, godowns (add --dry-run to only list them), exit")
	ap.add_argument("--check-masters", action="store_true", help="list the Tally customers, suppliers, ledgers, stock items and godowns the ERP lacks, wrong account types and missing settings (read-only; run before the first --vouchers)")
	ap.add_argument("--out", metavar="FILE", help="with --check-masters: the CSV to write (default masters_report.csv)")
	ap.add_argument("--export-items", action="store_true", help="write CSVs that create in the ERP the Tally stock items (and their item groups) it lacks; read-only. --out is the folder (default: here)")
	ap.add_argument("--schedule", action="store_true", help="keep running and import vouchers at the times in config.ini [schedule]")
	ap.add_argument("--types", metavar="TYPE[,TYPE]", help="with --vouchers: only these Tally voucher types, e.g. 'Sales,Delivery Note' (default: all of them); a payment can only be allocated to an invoice that is already submitted, so importing invoices first, submitting them, then the receipts gives allocated receipts")
	args = ap.parse_args()
	logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
	cfg = Config(args.config)
	if args.export_items:
		try:
			export_items(cfg, args.out or ".")
		except urllib.error.HTTPError as e:
			sys.exit(f"ERP {cfg.erp_url} answered {e.code}: {e.read()[:300].decode('utf-8', 'replace')}")
		except (urllib.error.URLError, OSError) as e:
			sys.exit(f"Could not reach the ERP or Tally: {e}")
		return
	if args.masters:
		kinds = [k.strip().lower() for k in args.masters.split(",") if k.strip()]
		unknown = [k for k in kinds if k not in MASTER_KINDS]
		if unknown:
			sys.exit(f"--masters: {', '.join(unknown)} is not one of: {', '.join(MASTER_KINDS)}")
		pull_masters(cfg, kinds, args.dry_run)
		return
	if args.check_masters:
		try:
			sys.exit(0 if check_masters(cfg, args.out) else 1)
		except urllib.error.HTTPError as e:
			hint = auth_hint(e.code)
			sys.exit(f"ERP {cfg.erp_url} answered {e.code}{hint}: {e.read()[:300].decode('utf-8', 'replace')}")
		except (urllib.error.URLError, OSError) as e:
			sys.exit(f"Could not reach the ERP or Tally: {e}")
	if args.schedule:
		run_scheduled(cfg)
		return
	if args.vouchers:
		try:
			since = _yyyymmdd(args.since) if args.since else resolve_since(cfg)
			types = _canon_types(args.types) if args.types else cfg.voucher_types
			send_vouchers(cfg, args.dry_run, since, args.limit, types, until=_yyyymmdd(args.until) if args.until else None)
		except urllib.error.HTTPError as e:
			hint = auth_hint(e.code)
			sys.exit(f"ERP {cfg.erp_url} answered {e.code}{hint}: {e.read()[:300].decode('utf-8', 'replace')}")
		except (urllib.error.URLError, OSError) as e:
			sys.exit(f"Could not reach the ERP or Tally: {e}")
		return
	if args.once:
		service_tick(cfg, {})
		return
	run_service(cfg)


if __name__ == "__main__":
	main()
