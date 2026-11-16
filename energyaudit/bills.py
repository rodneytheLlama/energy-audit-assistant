"""KPLC bills: read Kenya Power and Lighting Company bill files, check them, store them, and write one consolidated CSV."""
# WHERE THIS FITS: this is a SECOND DELIVERY DOOR next to the smart-meter door (validate.py + ingest.py). Each meter in
# the building has its own KPLC account, so the facilities office collects one bill per account per month and drops the
# files here. This module reads them, checks them, files them in the 'bills' table, and writes ONE tidy CSV
# (instance/exports/bills_consolidated.csv) that holds every bill in a fixed set of columns.
# WHAT GOES IN: the raw bytes of a bill file (CSV or a statement exported to CSV), the database, the settings.
# WHAT COMES OUT: an ImportReport (the same receipt the smart-meter door gives) and the consolidated CSV on disk.
# WHY SO TOLERANT ABOUT HEADINGS: KPLC does not publish a CSV layout, and bills/statements are printed with labels such as
# "Account No", "Prev Reading", "Fuel Energy Cost". So columns are matched by MEANING (see _ALIASES), not by one exact
# spelling. If a real file uses a heading that is not recognised, the importer says which columns it ignored, and the
# fix is one line in _ALIASES.
# GUIDING RULE (same as validate.py): never silently fix anything. A bad row is rejected and written down.
from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .db import now_iso
from .ingest import ImportReport, _record, register_meter
from .settings import Settings
from .validate import Issue, _decode, _detect_delimiter

# ---- The fixed shape of the consolidated CSV ----
# These are the columns of bills_consolidated.csv, in order. Anything the supplier file does not carry is left empty.
CONSOLIDATED_COLUMNS = [
    "building", "meter_id", "meter_label", "kplc_account", "meter_no", "tariff", "bill_no", "bill_date", "due_date",
    "period_start", "period_end", "days", "read_type", "prev_reading", "curr_reading", "multiplier", "units_kwh", "kwh_per_day",
    "max_demand_kva", "energy_charge", "demand_charge", "fuel_cost_charge", "forex_adjustment", "inflation_adjustment",
    "erc_levy", "warma_levy", "rep_levy", "vat", "other_charges", "total_amount", "cost_per_kwh", "source_file",
]
# The money columns on a KPLC bill. Each is optional; the bill's total is what KPLC says is due.
CHARGE_FIELDS = ["energy_charge", "demand_charge", "fuel_cost_charge", "forex_adjustment", "inflation_adjustment",
                 "erc_levy", "warma_levy", "rep_levy", "vat", "other_charges", "total_amount"]
NUMBER_FIELDS = ["prev_reading", "curr_reading", "multiplier", "units_kwh", "max_demand_kva"] + CHARGE_FIELDS

# ---- Heading recognition ----
# canonical name -> headings that mean the same thing. A heading is first 'normalised' (lower case, only letters and digits),
# so "Prev. Reading", "PREV_READING" and "prev reading" are all 'prevreading'. Vague words ('current', 'rate') are left out
# on purpose: guessing wrong here would put a charge into a reading column.
_ALIASES: dict[str, list[str]] = {
    "account_no": ["account", "accountno", "accountnumber", "acctno", "acno", "accno", "customeraccount", "customeraccountno", "accountnum"],
    "meter_no": ["meter", "meterno", "meternumber", "meterserial", "meterserialno", "meterserialnumber", "meterid", "metreno", "msno"],
    "tariff": ["tariff", "tarif", "tariffcode", "tariffcategory", "supplycategory", "tariffclass"],
    "bill_no": ["billno", "billnumber", "invoiceno", "invoicenumber", "billref", "billreference", "statementno"],
    "bill_date": ["billdate", "dateofbill", "invoicedate", "statementdate", "issuedate", "dateissued"],
    "due_date": ["duedate", "paymentduedate", "paybefore", "datedue", "paymentdate"],
    "period_start": ["periodstart", "periodfrom", "billingperiodstart", "billingperiodfrom", "fromdate", "startdate", "billfrom", "periodbegin"],
    "period_end": ["periodend", "periodto", "billingperiodend", "billingperiodto", "todate", "enddate", "billto"],
    "billing_period": ["billingperiod", "period", "consumptionperiod", "billperiod"],
    "prev_read_date": ["previousreaddate", "prevreaddate", "previousreadingdate", "prevreadingdate", "lastreaddate", "lastreadingdate", "previousdate"],
    "curr_read_date": ["currentreaddate", "presentreaddate", "currentreadingdate", "presentreadingdate", "readdate", "readingdate", "currreaddate"],
    "read_type": ["readtype", "readingtype", "readstatus", "readingstatus", "readcode", "actualestimated", "estimated", "isestimated"],
    "prev_reading": ["previousreading", "prevreading", "prevread", "lastreading", "openingreading", "openreading", "oldreading", "previousmeterreading"],
    "curr_reading": ["currentreading", "presentreading", "currreading", "currread", "closingreading", "closereading", "newreading", "currentmeterreading"],
    "multiplier": ["multiplier", "mf", "multiplyingfactor", "meterconstant", "ctratio", "multiplicationfactor"],
    "units_kwh": ["units", "unitsconsumed", "consumption", "consumptionkwh", "kwh", "energykwh", "unitskwh", "kwhconsumed", "totalunits", "unitsused", "kwhunits"],
    "max_demand_kva": ["maxdemand", "maximumdemand", "maxdemandkva", "maximumdemandkva", "demandkva", "kva", "mdkva", "md", "maxdemandrecorded"],
    "energy_charge": ["energycharge", "consumptioncharge", "energycost", "consumptionamount", "consumptioncost", "unitscharge", "energyamount", "consumptionkes"],
    "demand_charge": ["demandcharge", "maxdemandcharge", "maximumdemandcharge", "kvacharge", "mdcharge"],
    "fuel_cost_charge": ["fuelcostcharge", "fuelenergycost", "fuelcost", "fcc", "fuelcostadjustment", "fuelcharge", "fuelenergycharge"],
    "forex_adjustment": ["forexadjustment", "forex", "ferfa", "forexcharge", "forexadj", "foreignexchangeadjustment", "forexratefluctuationadjustment"],
    "inflation_adjustment": ["inflationadjustment", "inflation", "inflationadj", "inflationcharge"],
    "erc_levy": ["erclevy", "epralevy", "erc", "epra", "ercepralevy", "regulatorylevy", "epraerclevy"],
    "warma_levy": ["warmalevy", "warma", "wralevy", "wra", "waterlevy", "warmawralevy"],
    "rep_levy": ["replevy", "rep", "ruralelectrificationlevy", "realevy", "ruralelectrification"],
    "vat": ["vat", "vatamount", "vat16", "valueaddedtax"],
    "other_charges": ["othercharges", "miscellaneous", "penalty", "reconnectionfee", "latepaymentpenalty", "otherchargesadjustments"],
    "total_amount": ["total", "totalamount", "amountdue", "totaldue", "currentcharges", "billamount", "totalbill", "totalcharges", "currentbill", "totalpayable"],
}
_HEADING_TO_FIELD = {h: field_ for field_, hs in _ALIASES.items() for h in hs}


# Lower-case and keep only letters and digits, so punctuation and spacing never stop a heading matching.
def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


# Which meaning does this heading have? Tried twice: as written, then with any bracketed unit removed, so that
# 'Units (kWh)', 'Max Demand (kVA)' and 'Energy Charge (KES)' match 'units', 'max demand' and 'energy charge'.
def heading_field(heading: str) -> str | None:
    return _HEADING_TO_FIELD.get(_norm(heading)) or _HEADING_TO_FIELD.get(_norm(re.sub(r"\(.*?\)", "", heading)))


# ---- Reading one cell ----
# Dates as written in Kenya (day first) plus ISO. If bills.dayfirst is turned off, month-first formats are tried instead.
_DAY_FIRST = ["%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%d/%m/%y", "%d-%b-%y", "%d-%m-%y"]
_MONTH_FIRST = ["%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%b %d %Y", "%B %d %Y"]
_ISO = ["%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"]


def parse_date(raw: str, dayfirst: bool = True) -> date:
    s = raw.strip().strip("'")
    if not s:
        raise ValueError("empty")
    s = re.split(r"[ T]\d{1,2}:\d{2}", s)[0].strip()          # drop a time of day: '30/09/2026 00:00' -> '30/09/2026'
    for f in _ISO + (_DAY_FIRST if dayfirst else _MONTH_FIRST):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            continue
    raise ValueError(f"'{raw}' is not a date I recognise")


# Numbers as they appear on bills: 'KES 12,345.60', 'Ksh. 1,200/=', '(250.00)' or '250.00 CR' for a credit, '-', 'nil'.
# Returns None for a blank cell (not given); raises ValueError for text that is not a number at all.
_CURRENCY = re.compile(r"(?i)\b(kshs?|kes|ksh)\b\.?|/=|=")


def parse_number(raw: str) -> float | None:
    s = (raw or "").strip()
    if s == "" or s.lower() in {"-", "--", "nil", "n/a", "na", "null"}:
        return None
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1]
    if re.search(r"(?i)\bcr\b\.?$", s):
        neg, s = True, re.sub(r"(?i)\bcr\b\.?$", "", s)
    if re.search(r"(?i)\bdr\b\.?$", s):
        s = re.sub(r"(?i)\bdr\b\.?$", "", s)
    s = _CURRENCY.sub("", s).replace(",", "").replace(" ", "").replace(" ", "").replace("−", "-")
    if s.startswith("-"):
        neg, s = True, s[1:]
    v = float(s)                                               # ValueError here means 'not a number'
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError("not finite")
    return -v if neg else v


# Account numbers are compared without spaces, dashes or case, so '1234 567-01' matches '1234567-01'. The value that is
# STORED keeps the text exactly as printed (leading zeros matter), only trimmed.
def account_key(acct: str) -> str:
    return re.sub(r"[\s\-]", "", acct or "").upper()


# ---- Collecting problems without drowning the user ----
# With 100 accounts, one bad habit (say, 100 estimated readings) must be ONE line with a count, not 100 lines. Up to three
# occurrences of a kind are shown separately; more than that are merged into one line that names the first and lists some others.
class _BillIssues:
    def __init__(self) -> None:
        self._by_kind: dict[str, dict] = {}
        self._fixed: list[Issue] = []

    def add(self, kind: str, severity: str, detail: str, acct: str | None = None, row: int | None = None, count: int = 1) -> None:
        self._by_kind.setdefault(kind, {"severity": severity, "items": []})["items"].append((detail, acct, row, count))

    def extend(self, issues: list[Issue]) -> None:
        self._fixed.extend(issues)

    def values(self) -> list[Issue]:
        out = list(self._fixed)
        for kind, e in self._by_kind.items():
            items = e["items"]
            if len(items) <= 3:
                out += [Issue(kind, e["severity"], d + (f" (row {r})" if r else ""), None, None, None, None, c) for d, _a, r, c in items]
            else:
                others = ", ".join(dict.fromkeys(a for _d, a, _r, _c in items[1:] if a))
                first = items[0]
                detail = f"{first[0]} (first on row {first[2]}). {len(items) - 1} more" + (f": {others[:140]}{'…' if len(others) > 140 else ''}" if others else "")
                out.append(Issue(kind, e["severity"], detail, None, None, None, None, sum(c for *_x, c in items)))
        return sorted(out, key=lambda i: ({"error": 0, "warning": 1, "info": 2}[i.severity], i.kind))


# ---- One bill, after reading and checking ----
@dataclass
class Bill:
    row: int
    account_no: str
    meter_no: str | None
    period_start: date
    period_end: date
    units_kwh: float
    tariff: str | None = None
    bill_no: str | None = None
    bill_date: date | None = None
    due_date: date | None = None
    read_type: str = "unknown"
    prev_reading: float | None = None
    curr_reading: float | None = None
    multiplier: float | None = None
    max_demand_kva: float | None = None
    charges: dict[str, float | None] = field(default_factory=dict)
    meter_id: str | None = None            # filled in when the account is matched to a registered meter

    @property
    def days(self) -> int:
        return (self.period_end - self.period_start).days + 1


@dataclass
class BillParse:
    bills: list[Bill] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    rows_total: int = 0
    rows_rejected: int = 0
    rows_duplicate: int = 0
    fatal: str | None = None
    columns_used: dict[str, str] = field(default_factory=dict)       # canonical name -> heading found in the file


# ---- Step 1: read the file and check each row (no database needed yet) ----
def parse_bill_csv(data: bytes, settings: Settings) -> BillParse:
    """Turn a KPLC bill file into checked Bill objects plus a list of everything that was wrong."""
    out = BillParse()
    iss = _BillIssues()
    text = _decode(data)
    if not text.strip():
        out.fatal = "The file is empty."
        return out
    delim = _detect_delimiter(text, settings["csv.delimiter"])
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    try:
        header = next(r for r in reader if any(c.strip() for c in r))
    except StopIteration:
        out.fatal = "The file has no header row."
        return out

    # Match each heading to a meaning. The first heading for a meaning wins; later repeats are ignored (and reported).
    col: dict[str, int] = {}
    ignored: list[str] = []
    for i, h in enumerate(header):
        f = heading_field(h)
        if f and f not in col:
            col[f] = i
            out.columns_used[f] = h.strip()
        elif h.strip():
            ignored.append(h.strip())
    if ignored:
        iss.add("ignored_columns", "info", "Columns not used: " + ", ".join(ignored[:12]) + ("…" if len(ignored) > 12 else ""), count=len(ignored))

    has_period = ("period_start" in col and "period_end" in col) or "billing_period" in col or ("prev_read_date" in col and "curr_read_date" in col)
    has_units = "units_kwh" in col or ("prev_reading" in col and "curr_reading" in col)
    missing = []
    if "account_no" not in col:
        missing.append("an account number column (e.g. 'Account No')")
    if not has_period:
        missing.append("the billing period (e.g. 'Period From' and 'Period To', or 'Previous Read Date' and 'Current Read Date')")
    if not has_units:
        missing.append("the units used (e.g. 'Units' or 'Consumption kWh', or 'Previous Reading' and 'Current Reading')")
    if missing:
        out.fatal = ("This does not look like a KPLC bill file. Missing: " + "; ".join(missing) +
                     f". Headings found: {', '.join(h.strip() for h in header if h.strip())[:300]}.")
        out.issues = iss.values()
        return out

    dayfirst = bool(settings["bills.dayfirst"])
    max_kw = float(settings["data.max_plausible_kw"])
    seen: dict[tuple, Bill] = {}

    def cell(row: list[str], name: str) -> str:
        i = col.get(name)
        return row[i].strip() if i is not None and i < len(row) else ""

    for rown, row in enumerate(reader, start=2):
        if not any(c.strip() for c in row):
            continue
        out.rows_total += 1
        acct = cell(row, "account_no").strip("'")
        if not acct:
            out.rows_rejected += 1
            iss.add("missing_account", "error", "Row has no account number.", row=rown)
            continue

        # -- period --
        try:
            if "period_start" in col and "period_end" in col and cell(row, "period_start") and cell(row, "period_end"):
                start, end = parse_date(cell(row, "period_start"), dayfirst), parse_date(cell(row, "period_end"), dayfirst)
            elif "billing_period" in col and cell(row, "billing_period"):
                parts = re.split(r"\s+(?:to|-|–|—)\s+|\s*(?:–|—)\s*", cell(row, "billing_period"), maxsplit=1, flags=re.I)
                if len(parts) != 2:
                    raise ValueError("billing period should look like '01/09/2026 - 30/09/2026'")
                start, end = parse_date(parts[0], dayfirst), parse_date(parts[1], dayfirst)
            elif "prev_read_date" in col and "curr_read_date" in col:
                # Bills give the date of the previous and the current meter reading; the bill covers the days AFTER the
                # first up to and including the second.
                start = parse_date(cell(row, "prev_read_date"), dayfirst) + timedelta(days=1)
                end = parse_date(cell(row, "curr_read_date"), dayfirst)
            else:
                raise ValueError("no billing period on this row")
        except ValueError as e:
            out.rows_rejected += 1
            iss.add("bad_period", "error", f"Account {acct}: {e}.", acct=acct, row=rown)
            continue
        if end < start:
            out.rows_rejected += 1
            iss.add("period_order", "error", f"Account {acct}: the period ends ({end:%d %b %Y}) before it starts ({start:%d %b %Y}).", acct=acct, row=rown)
            continue
        days = (end - start).days + 1

        # -- numbers --
        nums: dict[str, float | None] = {}
        bad_fields = []
        for f in NUMBER_FIELDS:
            if f in col:
                try:
                    nums[f] = parse_number(cell(row, f))
                except ValueError:
                    nums[f] = None
                    bad_fields.append(f)
        core_bad = [f for f in bad_fields if f in ("units_kwh", "prev_reading", "curr_reading")]
        if core_bad:
            out.rows_rejected += 1
            iss.add("bad_number", "error", f"Account {acct}: '{cell(row, core_bad[0])}' is not a number ({core_bad[0].replace('_', ' ')}).", acct=acct, row=rown)
            continue
        if bad_fields:
            iss.add("bad_number", "warning", f"Account {acct}: unreadable amount in {', '.join(f.replace('_', ' ') for f in bad_fields)}; left empty.", acct=acct, row=rown, count=len(bad_fields))

        prev, curr, mult = nums.get("prev_reading"), nums.get("curr_reading"), nums.get("multiplier")
        units = nums.get("units_kwh")
        factor = mult if mult else 1.0
        if units is None:
            if prev is None or curr is None:
                out.rows_rejected += 1
                iss.add("missing_units", "error", f"Account {acct}: no units and no pair of readings to work them out from.", acct=acct, row=rown)
                continue
            if curr < prev:
                out.rows_rejected += 1
                iss.add("reading_went_backwards", "error", f"Account {acct}: current reading {curr:g} is below the previous {prev:g}, and no units were given.", acct=acct, row=rown)
                continue
            units = (curr - prev) * factor
            iss.add("units_from_readings", "info", f"Account {acct}: units were not printed, so (current − previous) × multiplier was used.", acct=acct, row=rown)
        elif prev is not None and curr is not None:
            if curr < prev:
                iss.add("meter_rollover", "info", f"Account {acct}: current reading is below the previous one (the dial may have rolled over); the billed units were kept.", acct=acct, row=rown)
            else:
                calc = (curr - prev) * factor
                if abs(calc - units) > max(1.0, 0.01 * abs(units)):
                    iss.add("readings_mismatch", "warning",
                            f"Account {acct}: billed {units:,.1f} kWh but (current − previous) × multiplier is {calc:,.1f} kWh. The billed figure was kept.",
                            acct=acct, row=rown)
        if units < 0:
            out.rows_rejected += 1
            iss.add("negative_units", "error", f"Account {acct}: negative units ({units:,.1f} kWh).", acct=acct, row=rown)
            continue
        if units > max_kw * 24 * days:
            out.rows_rejected += 1
            iss.add("implausible_units", "error", f"Account {acct}: {units:,.0f} kWh in {days} days is above the plausible limit ({max_kw:,.0f} kW sustained).", acct=acct, row=rown)
            continue
        if (nums.get("max_demand_kva") or 0) < 0:
            out.rows_rejected += 1
            iss.add("negative_demand", "error", f"Account {acct}: negative maximum demand.", acct=acct, row=rown)
            continue
        if days < 20 or days > 70:
            iss.add("unusual_period", "warning", f"Account {acct}: the bill covers {days} days; monthly bills are normally 28 to 33.", acct=acct, row=rown)

        # -- optional text fields --
        def maybe_date(name: str) -> date | None:
            raw = cell(row, name)
            if not raw:
                return None
            try:
                return parse_date(raw, dayfirst)
            except ValueError:
                iss.add("bad_date", "warning", f"Account {acct}: {name.replace('_', ' ')} '{raw}' is not a date; left empty.", acct=acct, row=rown)
                return None

        rt = cell(row, "read_type").lower()
        read_type = ("estimated" if rt in {"e", "est", "estimated", "estimate", "y", "yes", "true", "1"} else
                     "actual" if rt in {"a", "act", "actual", "n", "no", "false", "0", "r", "read"} else "unknown")
        b = Bill(row=rown, account_no=acct, meter_no=(cell(row, "meter_no").strip("'") or None), period_start=start, period_end=end,
                 units_kwh=round(units, 3), tariff=cell(row, "tariff") or None, bill_no=cell(row, "bill_no") or None,
                 bill_date=maybe_date("bill_date"), due_date=maybe_date("due_date"), read_type=read_type,
                 prev_reading=prev, curr_reading=curr, multiplier=mult, max_demand_kva=nums.get("max_demand_kva"),
                 charges={f: nums.get(f) for f in CHARGE_FIELDS})
        if read_type == "estimated":
            iss.add("estimated_reading", "info", "Some bills are based on an ESTIMATED meter reading, not an actual one. A later bill may correct them.", acct=acct, row=rown)

        # -- the same bill twice in one file --
        key = (account_key(acct), start, end)
        if key in seen:
            first = seen[key]
            out.rows_duplicate += 1
            if abs(first.units_kwh - b.units_kwh) < 1e-6:
                iss.add("duplicate_rows", "info", f"Account {acct}: the same bill appears more than once; the first was kept.", acct=acct, row=rown)
            else:
                iss.add("conflicting_duplicate", "warning",
                        f"Account {acct}: two different bills for {start:%d %b} to {end:%d %b %Y} ({first.units_kwh:,.1f} and {b.units_kwh:,.1f} kWh); the first was kept.",
                        acct=acct, row=rown)
            continue
        seen[key] = b
        out.bills.append(b)

    out.issues = iss.values()
    if out.rows_total == 0:
        out.fatal = "The file has a header but no bills."
    return out


# ---- Step 2: file the bills (this is the 'door' the web page, the CLI and the demo all use) ----
def import_bills(conn: sqlite3.Connection, settings: Settings, data: bytes, filename: str, user: str,
                 dry_run: bool = False, register_unknown: bool = False, force: bool = False) -> ImportReport:
    """Validate a KPLC bill file and (unless ``dry_run``) store it.  Never partially applies."""
    digest = hashlib.sha256(data).hexdigest()
    rep = ImportReport(filename=filename, sha256=digest, dry_run=dry_run)

    # A file already imported is refused (a failed earlier attempt does not count).
    prior = conn.execute("SELECT id FROM imports WHERE sha256=? AND kind='bills' AND status!='failed' ORDER BY id LIMIT 1", (digest,)).fetchone()
    if prior and not force and not dry_run:
        rep.status, rep.duplicate_of = "duplicate_file", prior["id"]
        rep.fatal = f"This exact file was already imported (import #{prior['id']}). Nothing was changed."
        return rep

    res = parse_bill_csv(data, settings)
    rep.rows_total, rep.rows_rejected, rep.rows_duplicate = res.rows_total, res.rows_rejected, res.rows_duplicate
    iss = _BillIssues()
    iss.extend(res.issues)                                     # carry the parser's findings over, then add the database ones
    if res.fatal:
        rep.status, rep.fatal, rep.issues = "failed", res.fatal, res.issues
        if not dry_run:
            _record(conn, rep, user, len(data), kind="bills")
        return rep

    # ---- match every bill to a registered meter ----
    # Rule: one account = one meter. Match on the account number first; if that is unknown, a meter number that belongs to
    # a meter with NO account yet links them; anything else is either auto-registered (if the user ticked the box) or rejected.
    by_account = {account_key(r["kplc_account"]): r["meter_id"] for r in conn.execute("SELECT meter_id, kplc_account FROM meters WHERE kplc_account IS NOT NULL AND kplc_account!=''")}
    by_meter_no = {account_key(r["meter_no"]): r for r in conn.execute("SELECT meter_id, meter_no, kplc_account FROM meters WHERE meter_no IS NOT NULL AND meter_no!=''")}
    existing_ids = {r["meter_id"] for r in conn.execute("SELECT meter_id FROM meters")}
    new_meters: dict[str, dict] = {}                           # meter_id -> fields for meters created by this import
    links: dict[str, str] = {}                                 # meter_id -> account to set on an existing meter
    matched: list[Bill] = []
    unknown_accounts: dict[str, int] = {}
    for b in res.bills:
        ak = account_key(b.account_no)
        mid = by_account.get(ak)
        if mid is None and b.meter_no and account_key(b.meter_no) in by_meter_no:
            m = by_meter_no[account_key(b.meter_no)]
            if m["kplc_account"]:
                rep.rows_rejected += 1
                iss.add("account_meter_mismatch", "error",
                        f"Account {b.account_no} quotes meter {b.meter_no}, which is registered under a different account ({m['kplc_account']}).", acct=b.account_no, row=b.row)
                continue
            mid = m["meter_id"]
            links[mid] = b.account_no
            by_account[ak] = mid
            iss.add("account_linked", "info", f"Account {b.account_no} was linked to meter {mid} by its meter number.", acct=b.account_no)
        if mid is None:
            if not register_unknown:
                rep.rows_rejected += 1
                unknown_accounts[b.account_no] = unknown_accounts.get(b.account_no, 0) + 1
                iss.add("unknown_account", "error",
                        f"Account {b.account_no} is not registered to any meter. Add the meter on the Meters page, or tick “Register unknown accounts as new meters”.",
                        acct=b.account_no, row=b.row)
                continue
            base = re.sub(r"[^A-Za-z0-9._-]", "", b.meter_no or "") or f"ACC-{re.sub(r'[^A-Za-z0-9]', '', b.account_no)}"
            mid = base[:40]
            n = 2
            while mid in existing_ids or mid in new_meters:
                mid = f"{base[:36]}-{n}"
                n += 1
            new_meters[mid] = {"label": f"Meter {b.meter_no or b.account_no}", "kplc_account": b.account_no, "meter_no": b.meter_no}
            by_account[ak] = mid
        elif b.meter_no and mid not in new_meters:
            reg = conn.execute("SELECT meter_no FROM meters WHERE meter_id=?", (mid,)).fetchone()
            if reg and reg["meter_no"] and account_key(reg["meter_no"]) != account_key(b.meter_no):
                iss.add("meter_no_differs", "warning",
                        f"Account {b.account_no}: the bill shows meter {b.meter_no} but {reg['meter_no']} is registered. Has the meter been replaced?", acct=b.account_no)
        b.meter_id = mid
        matched.append(b)
    rep.new_meters = sorted(new_meters)

    # ---- compare with what is stored ----
    keep_existing = settings["data.on_db_conflict"] == "keep_existing"
    inserts, updates = [], []
    for b in matched:
        old = conn.execute("SELECT id, units_kwh, total_amount FROM bills WHERE account_no=? AND period_start=? AND period_end=?",
                           (b.account_no, b.period_start.isoformat(), b.period_end.isoformat())).fetchone()
        if old is None:
            # A bill for the same meter that overlaps these dates would double-count energy: warn (the data is still kept).
            ov = conn.execute("SELECT period_start, period_end FROM bills WHERE meter_id=? AND period_start<=? AND period_end>=?",
                              (b.meter_id, b.period_end.isoformat(), b.period_start.isoformat())).fetchone() if b.meter_id not in new_meters else None
            if ov:
                iss.add("overlapping_period", "warning",
                        f"Account {b.account_no}: {b.period_start:%d %b} to {b.period_end:%d %b %Y} overlaps a stored bill ({ov['period_start']} to {ov['period_end']}).", acct=b.account_no)
            inserts.append(b)
            rep.rows_loaded += 1
        elif abs(old["units_kwh"] - b.units_kwh) < 1e-6 and abs((old["total_amount"] or 0) - (b.charges.get("total_amount") or 0)) < 0.005:
            rep.rows_unchanged += 1
        elif keep_existing:
            rep.rows_kept_existing += 1
        else:
            updates.append((old["id"], b))
            rep.rows_replaced += 1
    rep.first_day = min((b.period_start.isoformat() for b in matched), default=None)
    rep.last_day = max((b.period_end.isoformat() for b in matched), default=None)
    rep.issues = iss.values()
    rep.status = "warnings" if any(i.severity in ("error", "warning") for i in rep.issues) else "ok"
    if not (rep.rows_loaded or rep.rows_replaced or rep.rows_unchanged or rep.rows_kept_existing):
        # Nothing at all could be used. Mark it failed, so fixing the cause (say, registering the meters) and uploading the
        # same file again is allowed instead of being refused as a repeat.
        rep.status, rep.fatal = "failed", "No bill in this file could be loaded. The problems found are listed below."
    if dry_run:
        return rep

    # ---- save: one transaction, all or nothing ----
    with conn:
        for mid, f in new_meters.items():
            conn.execute("INSERT INTO meters(meter_id,label,include_in_total,created_at,kplc_account,meter_no) VALUES(?,?,?,?,?,?)",
                         (mid, f["label"], int(bool(settings["meters.default_include"])), now_iso(), f["kplc_account"], f["meter_no"]))
        for mid, acct in links.items():
            conn.execute("UPDATE meters SET kplc_account=? WHERE meter_id=? AND (kplc_account IS NULL OR kplc_account='')", (acct, mid))
        import_id = _record(conn, rep, user, len(data), commit=False, kind="bills")
        for b in inserts:
            conn.execute(_INSERT_SQL, _row_values(b, import_id))
        for bid, b in updates:
            conn.execute(_UPDATE_SQL, _row_values(b, import_id)[1:] + (bid,))
    try:
        export_consolidated(conn, settings)                    # keep the CSV on disk in step with the database
    except OSError:
        pass                                                   # a read-only disk must never lose the import itself
    return rep


_COLS = ["meter_id", "account_no", "meter_no", "bill_no", "bill_date", "due_date", "period_start", "period_end", "tariff", "read_type",
         "prev_reading", "curr_reading", "multiplier", "units_kwh", "max_demand_kva"] + CHARGE_FIELDS + ["import_id"]
_INSERT_SQL = f"INSERT INTO bills({','.join(_COLS)}) VALUES({','.join('?' * len(_COLS))})"
_UPDATE_SQL = f"UPDATE bills SET {','.join(c + '=?' for c in _COLS[1:])} WHERE id=?"


def _row_values(b: Bill, import_id: int) -> tuple:
    iso = lambda d: d.isoformat() if d else None
    return (b.meter_id, b.account_no, b.meter_no, b.bill_no, iso(b.bill_date), iso(b.due_date), iso(b.period_start), iso(b.period_end),
            b.tariff, b.read_type, b.prev_reading, b.curr_reading, b.multiplier, b.units_kwh, b.max_demand_kva,
            *[b.charges.get(f) for f in CHARGE_FIELDS], import_id)


# ---- Step 3: the consolidated CSV ----
# One row per stored bill in the fixed column order above. This is the file the facilities office can open in Excel, and
# what the 'bills export' command and the Download button hand out. Text starting with = + - @ is neutralised so a
# spreadsheet cannot run it as a formula.
def consolidated_rows(conn: sqlite3.Connection, settings: Settings, lo: str | None = None, hi: str | None = None, meter: str | None = None) -> list[list]:
    q = """SELECT b.*, m.label AS meter_label, i.filename AS source_file FROM bills b
           JOIN meters m ON m.meter_id=b.meter_id LEFT JOIN imports i ON i.id=b.import_id
           WHERE b.period_end BETWEEN ? AND ?""" + (" AND b.meter_id=?" if meter else "") + " ORDER BY b.period_end, b.meter_id"
    args = [lo or "0000-01-01", hi or "9999-12-31"] + ([meter] if meter else [])
    building = settings["building.name"]
    rows = []
    for r in conn.execute(q, args):
        days = (date.fromisoformat(r["period_end"]) - date.fromisoformat(r["period_start"])).days + 1
        rows.append([building, r["meter_id"], r["meter_label"], r["account_no"], r["meter_no"], r["tariff"], r["bill_no"], r["bill_date"], r["due_date"],
                     r["period_start"], r["period_end"], days, r["read_type"], r["prev_reading"], r["curr_reading"], r["multiplier"],
                     r["units_kwh"], round(r["units_kwh"] / days, 2), r["max_demand_kva"], r["energy_charge"], r["demand_charge"], r["fuel_cost_charge"],
                     r["forex_adjustment"], r["inflation_adjustment"], r["erc_levy"], r["warma_levy"], r["rep_levy"], r["vat"], r["other_charges"],
                     r["total_amount"], round(r["total_amount"] / r["units_kwh"], 2) if r["total_amount"] and r["units_kwh"] else None, r["source_file"]])
    return rows


def consolidated_csv(conn: sqlite3.Connection, settings: Settings, lo: str | None = None, hi: str | None = None, meter: str | None = None) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CONSOLIDATED_COLUMNS)
    for row in consolidated_rows(conn, settings, lo, hi, meter):
        w.writerow(["" if v is None else (("'" + v) if isinstance(v, str) and v[:1] in "=+-@" else v) for v in row])
    return buf.getvalue()


# Write the CSV to disk (instance/exports/bills_consolidated.csv). Written to a temporary name first and then renamed, so
# a person opening the file never sees a half-written one.
def export_consolidated(conn: sqlite3.Connection, settings: Settings) -> Path:
    dest = settings.path("paths.exports")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / "bills_consolidated.csv"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(consolidated_csv(conn, settings), encoding="utf-8", newline="")
    tmp.replace(target)
    return target


# ---- Step 4: what the Bills page shows ----
# Months that have bills, newest first (by the month the bill period ENDS in, which is when KPLC read the meter).
def bill_months(conn: sqlite3.Connection) -> list[str]:
    return [r["m"] for r in conn.execute("SELECT DISTINCT substr(period_end,1,7) m FROM bills ORDER BY m DESC")]


# One row per bill for the chosen month (and optionally one meter), each with the figures a reader wants and any flags.
# FLAGS (all rule-based, thresholds in Admin > Settings > KPLC bills):
#   high / low       units per day versus the average of the meter's own earlier bills (needs bills.min_history of them)
#   estimated        KPLC estimated the reading instead of taking one
#   readings         (current - previous) x multiplier does not equal the billed units
#   smart meter      the bill disagrees with the smart-meter energy for the same days (only when readings cover the period)
def bill_rows(conn: sqlite3.Connection, settings: Settings, month: str | None = None, meter: str | None = None) -> list[dict]:
    hi_pct, lo_pct = float(settings["bills.high_pct"]), float(settings["bills.low_pct"])
    need = int(settings["bills.min_history"])
    tol = float(settings["bills.reconcile_pct"])
    per_day = 1440 // int(settings["data.interval_minutes"])
    min_cov = float(settings["bills.reconcile_min_coverage_pct"]) / 100
    rows = conn.execute("""SELECT b.*, m.label AS meter_label, m.location FROM bills b JOIN meters m ON m.meter_id=b.meter_id
                           ORDER BY b.meter_id, b.period_start""").fetchall()
    out: list[dict] = []
    history: dict[str, list[float]] = {}
    for r in rows:
        d = dict(r)
        d["days"] = (date.fromisoformat(r["period_end"]) - date.fromisoformat(r["period_start"])).days + 1
        d["kwh_per_day"] = r["units_kwh"] / d["days"]
        d["cost_per_kwh"] = (r["total_amount"] / r["units_kwh"]) if r["total_amount"] and r["units_kwh"] else None
        hist = history.setdefault(r["meter_id"], [])
        flags: list[tuple[str, str]] = []
        d["vs_history_pct"] = None
        if len(hist) >= need:
            avg = sum(hist[-6:]) / len(hist[-6:])
            if avg > 0:
                d["vs_history_pct"] = (d["kwh_per_day"] - avg) / avg * 100
                if d["vs_history_pct"] >= hi_pct:
                    flags.append(("warning", f"{d['vs_history_pct']:+.0f}% per day against its earlier bills (average {avg:,.1f} kWh/day)"))
                elif d["vs_history_pct"] <= -lo_pct:
                    flags.append(("warning", f"{d['vs_history_pct']:+.0f}% per day against its earlier bills (average {avg:,.1f} kWh/day)"))
        hist.append(d["kwh_per_day"])
        if r["read_type"] == "estimated":
            flags.append(("note", "Estimated reading: KPLC did not read the meter"))
        if r["prev_reading"] is not None and r["curr_reading"] is not None and r["curr_reading"] >= r["prev_reading"]:
            calc = (r["curr_reading"] - r["prev_reading"]) * (r["multiplier"] or 1.0)
            if abs(calc - r["units_kwh"]) > max(1.0, 0.01 * r["units_kwh"]):
                flags.append(("warning", f"Readings give {calc:,.1f} kWh but the bill says {r['units_kwh']:,.1f} kWh"))
        in_scope = (month is None or r["period_end"][:7] == month) and (meter is None or r["meter_id"] == meter)
        d["metered_kwh"], d["metered_diff_pct"] = None, None
        if in_scope:
            s = conn.execute("SELECT COUNT(*) n, SUM(kwh) k FROM readings WHERE meter_id=? AND day BETWEEN ? AND ?",
                             (r["meter_id"], r["period_start"], r["period_end"])).fetchone()
            if s["n"] and s["n"] >= min_cov * d["days"] * per_day:
                d["metered_kwh"] = s["k"]
                if s["k"] > 0:
                    d["metered_diff_pct"] = (r["units_kwh"] - s["k"]) / s["k"] * 100
                    if abs(d["metered_diff_pct"]) > tol:
                        flags.append(("warning", f"Bill differs from the smart meter by {d['metered_diff_pct']:+.1f}% ({s['k']:,.0f} kWh metered)"))
        d["flags"] = flags
        d["severity"] = "warning" if any(f[0] == "warning" for f in flags) else ("note" if flags else "ok")
        if in_scope:
            out.append(d)
    return out


# Month totals for the table under the bills list: how many bills, kWh, KES and flagged bills per month.
def month_totals(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("""SELECT substr(period_end,1,7) month, COUNT(*) bills, COUNT(DISTINCT meter_id) meters, SUM(units_kwh) kwh,
                                             SUM(total_amount) kes, SUM(CASE WHEN read_type='estimated' THEN 1 ELSE 0 END) estimated
                                             FROM bills GROUP BY month ORDER BY month DESC""")]
