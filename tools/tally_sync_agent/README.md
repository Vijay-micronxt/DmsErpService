# Tally sync agent (ERP → Tally, Sales Invoices)

> **Status: disabled — still in development.** Not active on any site until it is fully completed and signed off: the Sales Invoice hooks are commented out in `hooks.py`, the Tally fields are not created on `bench migrate`, and the agent endpoints refuse (`tally_sync.TALLY_SYNC_ENABLED = False`). Nothing in any other flow runs Tally code. Don't install this on the Tally PC until then — the ERP will refuse it.

Runs on the PC where **TallyPrime** is open. Every `interval_seconds` it asks the DMS
ERP for submitted Sales Invoices ticked **Sync to Tally**, creates each one in Tally as
a Sales voucher, and writes the result back on the invoice (status, Tally voucher
number, or Tally's error message). Why it works this way — the cloud ERP can't reach
an office PC and Tally can't push — is in `dms_erp/sales/tally_sync.py`.

## One-time setup

1. **Python 3.10+** on the Tally PC (python.org installer, tick "Add to PATH").
2. **TallyPrime connectivity:** F1 (Help) → Settings → Connectivity →
   *TallyPrime acts as* **Both** (or Server), port **9000**. Restart TallyPrime and keep
   the company open.
3. **ERP API user:** in the ERP create a user with the **Accounts Manager** role,
   open it → *API Access* → **Generate Keys**, and copy the key and secret.
4. `copy config.example.ini config.ini` and fill in:
   - `[erp] url` — the site (e.g. `https://pacific-inc.storenxt.in`), `api_key`, `api_secret`
   - `[tally] url` — `http://localhost:9000` on the Tally PC itself
   - `[tally] company` — exactly as TallyPrime shows it, spaces included
     (`Pacific Inc  -  (From 1-Apr-2025)`)
   - leave `educational_mode = no` on a licensed Tally
5. Customers, items, godowns, batches and ledgers must already exist in Tally with the
   same names (true for everything the migration brought over). A missing one makes the
   invoice **Failed** with Tally's own message; fix it in Tally, then untick and re-tick
   *Sync to Tally* on the invoice to retry.

## Run

```
python agent.py --config config.ini          # keeps running (double-click run_agent.bat)
python agent.py --config config.ini --once   # one pass, then exit
```

`config.ini` holds an API secret: keep it on the Tally PC only (it is gitignored).

### Vouchers: Tally → ERP (draft Delivery Notes, Sales / Purchase Invoices, Payment Entries, Journal Entries)

```
python agent.py --config config.ini --vouchers --dry-run               # what is new, nothing sent
python agent.py --config config.ini --vouchers --since 20260822        # send, from this date
python agent.py --config config.ini --vouchers --limit 20              # a small trial
python agent.py --config config.ini --vouchers --types "Sales,Delivery Note"   # only these Tally voucher types
```

Carries on from the migration (history is in the ERP up to 21 Aug 2026, each document tagged with
its Tally voucher id): it lists the year's vouchers (ids and headings only, ~13 s), asks the ERP
which it does not hold, reads only those in full (~4 s each, with their tax lines, party and
sales/purchase ledger) and sends them to `dms_erp.warehouse.tally_vouchers.receive_tally_vouchers`,
which makes one **draft** document per voucher, shaped like the migrated ones. Off until the site
key `dms_erp_tally_vouchers_enabled` is set. A voucher type ticked "Submit automatically" (all by default) is submitted straight away; one the ERP refuses stays a draft for a person to check and submit.

| Tally voucher | ERP draft | Stock |
|---|---|---|
| Delivery Note | Delivery Note | goes out (where Tally moves it) |
| Sales raised against a delivery note (lines carry its tracking number) | Sales Invoice, update stock **off** | none -- the delivery note already did it |
| Sales, direct | Sales Invoice, update stock **on** | goes out |
| Purchase / Purchase (New) / Purchase Transit | Purchase Invoice, update stock **on** | comes in, into the godown on the line |
| Bank Receipt / Cash Receipt from a dealer | Payment Entry (Receive) | none |
| Bank Payment / Cash Payment / Payment to a supplier or transporter | Payment Entry (Pay) | none |
| Credit Note / Credit Note (Purchase) | Sales Invoice **return**; with stock lines update stock **on** (stock comes back in), **off** when the lines carry a delivery note's tracking number or it is ledger-only | back into the godown, where Tally moves it |
| Debit Note / Debit Note (Sales) | Purchase Invoice **return**; with stock lines update stock **on** (stock goes out), ledger-only: off | out of the godown on the line |
| Stock Journal | Stock Entry: a Material Transfer when the same items and batches go out and come in, otherwise a Material Issue (out) and a Material Receipt (in), submitted together or not at all | moves between godowns, or out and in. Needs an `agent.py` new enough to say which lines come in |
| Journal (a plain one: an adjustment between ledgers; **off until ticked** in Tally Sync Settings) | Journal Entry, voucher type "Journal Entry", the ledger lines as Tally booked them, no cheque; never a Payment Entry, even when it touches one bank line and one dealer | none |
| Any of those against another ledger (expense, advance, several parties, reverse direction) and every Contra | Journal Entry (Bank / Cash / Contra Entry) | none |

The e-invoice and transport details come across too, into the same Tally fields the migration filled: IRN and its acknowledgement, e-way bill number, vehicle number, transporter, LR number and date, who entered the voucher, and on a purchase the driver, vehicle owner, permit and transporter GSTIN/PAN. Pacific keeps these in custom fields of its Tally (`UDF:_UDF_<number>`); the numbers are in `TRANSPORT_UDFS` in `agent.py` and belong to this company, so another Tally company needs its own. A field the document type lacks, or that Tally left blank, is simply not set.

Rates are the line amount over its quantity and Tally's tax / round-off ledgers become fixed-amount
tax rows (as on a sale, reversed on a purchase), so each invoice's total ties to Tally's -- the
reply shows both. A **purchase** may bring an item or batch the ERP lacks: the item is created (its
Tally stock group as Item Group; made purchase-only until it has a 6- or 8-digit HSN, listed as
`needsHsn`) and so is the batch, both returned for review. Everything else unknown -- customer,
supplier, godown, account, or an item/batch on a **sale** -- is reported and the whole voucher is
not made. A cancelled voucher is left alone.

**Same as the migration, field by field.** An end-to-end test deleted 58 migrated documents of every type
this imports from a local copy, pulled them again from Tally through this agent, submitted them and compared
each with the original: stock entries and accounting entries identical on every one that could be submitted,
and every Tally field matching, including the audit trail the migration kept -- who entered and approved a
voucher and when, every alteration with its reason (`tally_alterations`), the customer classification, the
bill name, and per line the sq mtr, weight, item type, reservation status, rate and discount (Pacific's custom
fields, read by id from `AUDIT_UDFS` / `LINE_UDFS` in `agent.py`; another Tally company has other ids).
Details that follow from that test:

- A customer's / supplier's **own** receivable / payable account is used (the migration made alias parties with
  accounts of their own), not the company default.
- A bill's date is Tally's **reference date**; Tally's own round-off is the only rounding
  (`disable_rounded_total`), prices are final (`ignore_pricing_rule`), and India Compliance's "LR date = today"
  default is cleared.
- Within a day, **purchases are posted first, then credit notes, delivery notes, sales, debit notes**
  (01:00:00, a second apart): stock that comes in is on the books before stock that goes out of it, as in the
  migration; otherwise a same-day stock-out could land ahead of its stock-in and be refused.
- A **sale or purchase with no stock lines** (mobile maintenance, tile cutting, software add-ons) is the
  `TALLY-LEDGER-LINE` item, one line per ledger, update stock off.
- **Not repeatable by design**: document names (a new draft is `SINV-26-…`, the migration used the Tally
  number, which is kept in `tally_voucher_no`); the quantity text, shown "16 Box 3 Pcs" as asked; and what
  ERPNext works out itself (item weights, GST category, stock at the time, document status).
- Known limit: Tally lets a godown go negative, ERPNext does not, so a stock-out from a batch with no stock
  in that godown stays a draft and says so at submit (seen on debit note DN/0018).

**Credit and debit notes** (`_build_return` in `tally_vouchers.py`) are shaped like the 147 the migration
made this year (checked on 55 real vouchers, 48 built and compared field by field: items, quantities,
batches, godowns, accounts, tax rows, party, totals; all identical but a one-paisa rate on one line, and
every total ties to Tally's). Which document is decided by the voucher type the way the migration did it
-- a "Credit Note" of either kind is a Sales Invoice return, a "Debit Note" of either kind a Purchase
Invoice return -- not by who the party is. Quantity and amount are negative with a positive rate. A note
with no stock lines (rate difference, damages, shortage) has one `TALLY-LEDGER-LINE` line per ledger, with
only Tally's Tax and Round Off ledgers as tax rows; that item is made once if missing and flagged as a
sales and purchase item, because ERPNext refuses it otherwise. A ledger Tally lists both for the lines
and as an extra charge (a debit note's second "Damages Claim") keeps the extra as a charge. The return is
not linked to the invoice it reverses (the migration did not either); Tally's reference is in
`tally_reference`. A purchase voucher with no stock lines is reported ("no stock lines"), not made.

When submitting a return, ERPNext may refuse with "negative stock": a debit note takes goods out, and if
that batch is not in that godown any more, the draft stands and says so.

**Receipts, payments, contra** (`dms_erp/warehouse/tally_money.py`) are shaped exactly like the migrated
ones -- checked on 50 real vouchers (document type, party, amount, accounts, date all identical, and the
accounting entries identical once submitted). One bank/cash ledger against one dealer or supplier is a
Payment Entry, tied to the invoice(s) Tally says it settles when they are submitted in the ERP and still
owe (a supplier payment may settle a purchase invoice or a transporter's freight bill, which is a Journal
Entry); the bank line's cheque / transfer number and date become the reference (the voucher number when
there is none). A ledger with its own Account is an account, never a party (the migration made placeholder
customers named "Cash" and the bank names), and where the chart has a group of the same name the
"<name> (Ledger)" leaf is used. If a voucher's bills run against its direction or add up to more than was
paid (Tally netted an earlier receipt in it), nothing is allocated and the Remarks say so. An unknown
ledger stops that voucher and is named; no account is ever invented.

### Run it as a service; staff control it in the ERP (Tally Sync Settings)

```
python agent.py --config config.ini            # the normal way: keep running (same as --service)
python agent.py --config config.ini --once     # look at the settings once, do what they call for, exit
```

About once a minute (`[agent] interval_seconds`) the agent asks the ERP for **Tally Sync Settings** and does
what they say, so what moves, when and in which direction is changed in the ERP, not in a file on this PC.
`config.ini` keeps only the connection (ERP address and API key, Tally address and company); its `[vouchers]` and
`[schedule]` sections are used only when you run `--vouchers` or `--schedule` by hand.

| In the ERP (Tally Sync Settings) | Default | What it does |
|---|---|---|
| Pull vouchers from Tally into the ERP | **on** (the four Purchase Order types are listed but **off** until ticked: tick them, run once from the start of the year to catch up every PO, then untick) | Makes drafts, then submits them: **Submit automatically** is ticked for every voucher type by default (untick a type to keep its drafts for review). A ticked type is submitted right after its draft is made, in date order; if ERPNext refuses (for example negative stock) the draft is kept and the reason is in the log. Look back N days, which voucher types, and when (daily, weekly or every few minutes between hours). |
| Masters to create in the ERP | all **off** | Accounts, items (and item groups), customers, suppliers, godowns that Tally has and the ERP lacks are created before the vouchers of the run. Only adds; never changes. An account is made only under a group of the same name as its Tally group; the rest are logged. To list them without creating: `python agent.py --config config.ini --masters accounts,items,customers,suppliers,godowns --dry-run`. |
| Order of a pull | | Whatever is ticked, one run sends it in this order, oldest first within each: Purchase Orders, Purchases, Stock Journals, Delivery Notes, Sales, credit and debit notes, receipts / payments / contra, Journals. |
| Run (timetable for the pull) | **Only on Run now** | Nothing is pulled until "Run now" is pressed. Choose Daily, Weekly or Every few minutes to have it run by itself. A planned run that cannot start within 10 minutes of its time (Tally PC off, asleep or offline) is skipped, not run late; if Tally is closed the run fails once. Either way the next planned time does the work. |
| Send ERP documents to Tally | **off** | When on, every submitted document of the ticked types goes to Tally by itself, from "only documents dated from" (set to the day you switch it on, so history is never sent). Only types that are built can be ticked; the rest are listed as "Not built yet". |
| Run now / Sync now buttons | | The ERP cannot call Tally, so a button leaves a request the agent finds on its next look (within about a minute). |
| Tally last seen | | When the program on the Tally PC last checked in: "Tally is not connected" (red) when it has not for 5 minutes. |
| Two result sections + Tally Sync Log | | Every voucher / document: Success, Failed, Not placed or Skipped, with the reason, the ERP document and the Tally voucher. One row per voucher, updated on each try, so a voucher that cannot be placed does not bury the log; a later success replaces the failure. Successes and skips are cleared after 90 days, failures stay until fixed. |

**Items are matched by Tally's item id first, then by name.** The migration stored each stock item's id on the ERP
Item (`tally_guid`), and Tally keeps it through a rename, so an item renamed in Tally ("... 02 Pcs" to
"... 02 Pcs (PDC)") stays one item with one stock figure; the ERP keeps its own name. The agent sends the id with
every stock line, so both the server and `agent.py` must be new enough; with an old one, matching is by name. When the id matches nothing, the name is compared ignoring capitals and runs of spaces (a name two ERP items share is never guessed), and
the id is then saved on that Item for next time. An item
the ERP creates from a purchase keeps the id too. Sending ERP documents **to** Tally still uses the ERP's name, so a
renamed item fails there until the names are made the same.

**A different unit name.** A voucher quantity in a unit that is neither the item's stock unit nor its piece unit is
read only when that unit is listed on the Item (Inventory > Units of Measure), by the conversion entered there -- for
example `Pack` = 1 on an item Tally counts in packs and the ERP in boxes. Otherwise the voucher is "not placed".

**Already there? Then it is not made or sent again.** The same transaction must never exist twice, whichever
road it takes:

- *ERP to Tally:* before creating a voucher the agent looks in Tally for one with the ERP document's name as its
  Reference, and reports the existing one instead of making a second.
- *Tally to ERP:* a voucher is skipped when the ERP already has it: first by Tally's voucher id; then, for the same
  transaction arriving another way, by a strong match only:
  - a voucher **the ERP itself sent** (Tally's number for it is stored on the ERP document: same voucher type, party and
    month; or the voucher's Reference is an ERP document with a Tally sync state);
  - a document **typed in or imported from Excel with the Tally number**: same number, voucher type, party and financial
    year, and no Tally id of its own. Never the number alone: each voucher type has its own numbering, restarted every
    year, so Purchase 243 and Purchase Transit 243 are different vouchers;
  - a **purchase** with the same supplier and supplier bill number in the same financial year;
  - a **receipt or payment typed in both places** (same dealer or supplier, amount, date and cheque / transfer number, or
    the voucher number when it has none).

  A voucher that came from Tally keeps its own id, so two real receipts with the same details are not confused.
- A match is logged as Skipped ("Already in the ERP as Payment Entry ACC-PAY-...; not made again") and the Tally voucher
  id is remembered on that document, so the next run finds it by id.
- Not matched on purpose: invoices typed separately in both places with nothing in common but the amount. A guess would
  swallow a real second invoice; those need a person (the reply and the log show nothing for them, so keep to one place
  per document type where you can).

**What can be sent today (ERP to Tally):** Sales Invoice, Delivery Note, Credit Note (a Sales Invoice return), Payment
Entry, Purchase Invoice (a return goes as a Debit Note), Purchase Receipt, Journal Entry and Stock Entry (a transfer
between godowns). A type is ticked on the form; one that cannot be sent (should a future one be listed first) shows
"Not built yet" and cannot be ticked.

Each of the newer types (all in `warehouse/tally_push_docs.py`) goes to Tally as:

| ERP document | Tally voucher | Notes |
|---|---|---|
| Credit Note (Sales Invoice return) | Credit Note | stock back in, taxes, the dealer's bill settled *Agst Ref* against the original invoice |
| Payment Entry, Receive / Pay | Bank or Cash Receipt / Payment | the party line carries one *Agst Ref* bill per invoice paid; the rest goes on account as a new bill named after the entry; bank lines carry the reference no. and date |
| Payment Entry, Internal Transfer | Contra | |
| Purchase Invoice | Purchase (New) | stock lines with batch, the purchase ledger, input tax; the supplier's invoice number is the bill name and is in the narration. Without stock: an accounting voucher |
| Purchase Invoice return | Debit Note | settles the supplier's bill |
| Purchase Receipt | Receipt Note | each batch carries the receipt's name as its tracking number; a Purchase voucher raised against it names that number and moves no stock again |
| Journal Entry | Journal | a party line carries a bill |
| Stock Entry (Material Transfer) | Stock Journal | out of the source godown, into the target, batch by batch; receipts, issues and manufacturing are Skipped |

- The voucher's Reference is always the ERP document's name; that is how a voucher is found again and never sent twice
  (the supplier's invoice number therefore is not in Tally's Reference field).
- A payment, credit note or debit note that settles an invoice **waits** (stays Pending) until that invoice is in Tally;
  one against an invoice that never will be goes on account. Documents go in this order in a pass: Delivery Notes, Sales
  Invoices and Credit Notes, Purchase Receipts, Purchase Invoices, Stock Entries, Journal Entries, Payment Entries.
- Not sent, and marked Failed with the reason: a payment with deductions or taxes, in two currencies, or to a party that
  is not a customer or supplier; a purchase mixing stock and non-stock lines or booked to the holding account; a stock line
  with no batch. A line with no purchase ledger takes the item's, then its group's, then the company's default expense
  account, then the site key `dms_erp_tally_purchase_account`.
- Voucher type names can be changed with site keys: `dms_erp_tally_purchase_voucher_type`, `..._credit_note_voucher_type`,
  `..._debit_note_voucher_type`, `..._receipt_note_voucher_type`, `..._journal_voucher_type`, `..._stock_journal_voucher_type`.
- Pulling a voucher the ERP sent back is skipped for all of these (matched on the number Tally gave it, or the Reference).

Verified in Tally (Pacific Inc, local): 13 documents (an invoice, a receipt against it, three more receipts and
payments, a contra, a credit note, a purchase with a new batch, a debit note, a receipt note and the purchase billed from
it, a journal, a stock transfer) created with the right ledgers, signs, bills and stock; the stock matched the ERP batch
by batch (the purchase billed from the receipt did not count the stock twice); pulling them back made nothing new.

- **Delivery Note** goes to Tally as the same item voucher as a sale (items with godown and batch, the sales ledger,
  tax and party lines) but marked *not an invoice*, with a **tracking number** on every batch. Tally numbers the voucher
  itself, so the tracking number sent is the ERP note's name. Returns and notes that came from Tally are never sent.
  A line is booked to the item's default sales ledger (then its group's, then the company's): a note has no ledger of its
  own, and in Tally a Delivery Note posts no accounts, so this is informational (it matched Tally's own on 69 of 80 real
  notes; the rest were a ledger somebody picked by hand).
- **Stock leaves Tally at the Delivery Note**, and a Sales voucher raised against it carries the note's tracking number and
  moves nothing. So a Sales Invoice built from a Delivery Note that Tally has is sent **with that tracking number** (a note
  that came from Tally: its voucher number; a note this ERP sent: its ERP name). If that note is still Pending or Failed
  the invoice **waits** (stays Pending, with "Waiting for Delivery Note X to reach Tally first." on it): sent first, the sale
  would take the stock out a second time. A note that never went to Tally leaves the sale moving the stock itself, as before.
- Delivery Notes are always sent before invoices in a pass.

Verified in Tally ("Sync Test Co", a sandbox): the note moved the stock (-1 to -3 for 2 units), the Sales voucher with its
tracking number was created and the stock stayed at -3.

**Watching a run live.** Each direction has a "Live progress" box on the settings page. The agent reports every step
to the ERP as it works (reading the voucher list, how many are new, "reading vouchers 26 to 50 of 120", how many drafts
were made and which could not be placed and why; for sending: each document and how it went), and the page asks for the
latest every 2 seconds while a run is Requested or Running, with a progress bar and a time-stamped, scrolling log. States:
**Requested** (button pressed, waiting for the agent to pick it up, up to about a minute), **Running**, **Finished**. The
last run's log stays on the page. The ERP cannot reach the Tally PC, so this is the agent reporting in, not the ERP
watching; if the agent is stopped nothing moves. Reporting is best effort: a failure to report never stops the work. The
log keeps the latest 200 lines per direction.

Safety: with ERP to Tally off, the document hooks return at once; with it on they only mark a document Pending,
and a problem inside them is logged and never stops an invoice being saved. An explicit
`"dms_erp_tally_vouchers_enabled": 0` in the ERP's site_config.json still forces Tally to ERP off whatever the
settings say (the operator's kill switch). The Tally fields on a document type (the Sync to Tally tick, status,
voucher no., message) are created the first time that type is ticked, not on migrate: a site that never switches
sending on gets none of them.

Start it on the Tally PC with Windows Task Scheduler "At startup" (steps below), restart on failure.

### Before the first import: check the masters

```
python agent.py --config config.ini --check-masters [--out masters_report.csv]
```

Read-only, works with the import still switched off, takes a few seconds. It reads the names of Tally's
groups, ledgers, stock items and godowns (no vouchers, no batches -- asking Tally for every batch stalls it)
and asks the ERP, by the same matching rules the import uses and ignoring case as the ERP's database does,
for everything it lacks:

| Tally | Must exist in the ERP as | Also checked |
|---|---|---|
| Ledger under Sundry Debtors / Sundry Creditors (at any depth) | Customer / Supplier of the same name | |
| Any other ledger | Account "<name> - <abbr>" (or its account name). Where the chart has a *group* of that name, its "<name> (Ledger)" leaf. | Bank / cash / Duties & Taxes / Round Off ledgers must be Accounts of type Bank / Cash / Tax / Round Off |
| Stock item | Item with the same code | |
| Godown | Warehouse of that name (or "<name> (Main)") | |

It also lists the settings the import relies on (site key on, the `tally_guid` field on the six document types,
default receivable / payable accounts, the "Standard Selling" price list, the "peices" UOM, a Fiscal Year that
covers today). Every finding is printed and written to a CSV that opens in Excel; the exit code is 1 when
anything needs fixing, so it can gate a script. Fix the list, run it again until it says "Nothing to fix",
then start importing. Run it again whenever Tally gets new customers, suppliers or ledgers: a voucher that names
a master the ERP lacks is not made and waits as "not placed".

On Pacific's migrated data (1,123 ledgers, 4,337 stock items, 229 godowns) it reports nothing missing.

### Items the ERP lacks: `--export-items`

```
python agent.py --config config.ini --export-items --out items_out
```

Read-only. Reads every Tally stock item (group, unit, HSN, IGST rate, id), asks the ERP which it lacks (matching by Tally id
first, then name) and writes `new_items_from_tally.csv` and `new_item_groups_from_tally.csv` to the folder. Import the groups
first (Data Import > Item Group > Insert), then the items (Data Import > Item > Insert New Records) with
"Validate HSN/SAC Code" in GST Settings switched off for the import and on again after. Items are written like the migrated
ones: stock in Box, batch-tracked, a Tally "Pack of N peices" is one Box with a Pack unit row, and an item without a 6- or 8-digit
HSN is purchase-only until one is added. Needs a server with `missing_item_groups` (otherwise every group is listed).

### What window to import, and when (config.ini)

```
[vouchers]
from_days_back = 7          ; the window starts this many days before the run ...
; from_date = 2026-08-15    ; ... or on this date (wins if both are set)
types = Delivery Note, Sales, Purchase, Credit Note, Debit Note, Bank Receipt, Bank Payment, Cash Receipt, Cash Payment, Payment, Contra
                            ; blank = all of them; "Credit Note (Purchase)" is found despite Tally's stray space
read_batch = 25             ; vouchers read from Tally per request

[schedule]                  ; pick one style, or combine them
run_daily_at = 22:00        ; one or more times, comma separated
; run_weekly = Sun 23:00
; run_every_minutes = 30
; run_between = 07:00-22:00 ; only with run_every_minutes (may cross midnight)
```

`python agent.py --config config.ini --vouchers` imports the window once (`--since`, `--types` override the
config); `python agent.py --config config.ini --schedule` keeps running and does it at the times in
`[schedule]` (a failed run -- Tally closed, ERP unreachable -- is logged and the next one is made as
planned). Running overlapping days is safe: the ERP skips every voucher it already holds.

**On the Tally PC:** the PC and Tally (with the company open) must be on at the scheduled time. Easiest is
Windows Task Scheduler: Create Task > trigger "At startup" (or "At log on") > action "Start a program" =
`run_agent.bat` (or `python agent.py --config config.ini --schedule`), "Start in" = this folder > tick
"Run whether user is logged on or not" > on the Settings tab "If the task fails, restart every 5 minutes".
Pick run times when few people use Tally: every run makes Tally scan the whole year for about 10 seconds,
during which it answers nobody else.

**Backdated vouchers.** A window counts the voucher's own date, so a bill typed today but dated three weeks
ago is missed by a 7-day window. Keep `from_days_back` longer than your longest normal backdating, or add
a nightly run with a wide window (a second agent with its own config.ini, `from_days_back = 30`).

**The window from the settings.** When the service runs it follows Tally Sync Settings: "Read vouchers dated from" (today when
first switched on, so the history is not pulled by surprise) and optionally "dated up to" to stop short of today. An agent
that only knows a number of days is sent the same start as `daysBack`. The end is applied by the agent after Tally answers,
so the one Tally query is unchanged. A start date older than today makes every run read from it to today, a window that only
grows, so move it forward now and then.

**How it keeps Tally light** (measured on a year of 12,468 vouchers):

- *Date window.* Tally ignores the from / to dates sent with a request and answers for the whole financial
  year, and a two-sided date formula or arithmetic on the date is refused. A one-sided formula (year, then
  month, then day, "on or after") is applied exactly and is what `since_formula` sends; the end of the
  window is applied here. Tally still scans every voucher (8 to 13 s whatever the window), so the window
  shrinks the reply, not the scan. Day Book returns the same day whatever date is asked.
- *Batch reads.* Finding a voucher by id costs Tally one scan however many it is asked for, so 12 vouchers in
  one request took 9.8 s against 9.1 s *each* one by one. New vouchers are read `read_batch` at a time.
- *Cancelled and optional vouchers* are marked in the headings and are never read in full (they are never in
  the ERP, so they used to be re-read on every run).
- Never ask Tally for the lines of thousands of vouchers at once -- that stalls it.

## Local testing on a developer PC

- `[erp] url = http://localhost:8000` (the local bench).
- If something else already listens on `localhost:9000` (the local bench's socketio
  port does), point `[tally] url` at this PC's own network address instead
  (e.g. `http://172.31.224.1:9000`).
- An **unlicensed (Educational mode)** TallyPrime only accepts vouchers dated the 1st,
  2nd or 31st of a month — set `educational_mode = yes` there and the agent moves each
  voucher to the 1st of its month (the real date goes in the narration). Never use it
  against the real, licensed Tally.

**Proforma Invoice** (off until ticked) comes in as a draft Sales Order: no stock or ledger entry, and no item is created. A billed Proforma is not yet told apart from an open one.
