"""
COE dashboards - daily sync from Metabase.

For each dashboard listed in DASHBOARDS below, this script:
  1. downloads the dashboard's Metabase question(s) as CSV,
  2. rebuilds the data block inside the dashboard's HTML file,
  3. writes the file back. The design and logic of the dashboard are never touched.

If a question fails or comes back with unexpected columns, that dashboard is
skipped (it keeps its last good data) and the run is marked as failed at the end,
so GitHub shows a red cross. The other dashboards still update.

Run on GitHub Actions (see .github/workflows/sync_coe.yml) or by hand:
    export METABASE_API_KEY="your-key"
    python sync_coe.py                       # all dashboards
    python sync_coe.py users                 # one dashboard
    python sync_coe.py users --csv 844=export.csv   # use a downloaded CSV instead of Metabase
"""
import csv, io, json, os, re, sys, time
from datetime import datetime, timedelta, timezone

import warnings

import requests

warnings.filterwarnings("ignore", message=".*mixed types.*")  # pandas DtypeWarning on large questions

METABASE_URL = os.environ.get("METABASE_URL", "https://analytics.metalbook.app").rstrip("/")
IST = timezone(timedelta(hours=5, minutes=30))
LOCAL_CSV = {}  # question id -> local CSV path (from --csv)

# Metabase question "Payment Compliance - Invoice Level" (Buyers dashboard: amount pending receipt per buyer, and the
# invoices shown for a buyer on the Inactive Buyers card). Can also be set as the GitHub secret METABASE_PAYMENT_CARD_ID.
PAYMENT_CARD = int(os.environ.get("METABASE_PAYMENT_CARD_ID") or 390)


# ---------------------------------------------------------------- Metabase
_CSV_CACHE = {}


def fetch_csv(card_id):
    """Return (header, rows) for a Metabase question. Values are strings, as in a CSV download.
    Each question is downloaded once per run, even when several dashboards use it."""
    if card_id not in _CSV_CACHE:
        _CSV_CACHE[card_id] = _fetch_csv(card_id)
    header, body = _CSV_CACHE[card_id]
    return list(header), [list(r) for r in body]


def _fetch_csv(card_id):
    text = fetch_text(card_id)
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        raise RuntimeError(f"Question {card_id} returned nothing")
    header, body = rows[0], [r for r in rows[1:] if any(c.strip() for c in r)]
    return header, body


# Metabase sends a question's ORIGINAL column names to scripts, but a CSV downloaded from the
# browser uses the column TITLES set in the question. These rules map the original names to the
# titles the dashboards were built with. A name is only renamed when the title is not already there.
AGG = re.compile(r"^(?:(?:Sum|Max|Min|Avg|Average|Count|Distinct values) of )+")


def _last_part(h):
    """'Some Question - id → Sum of Max of amount' -> 'amount'."""
    h = re.split(r"\s*(?:→|->)\s*", h)[-1]
    return AGG.sub("", h).strip()


def _joined(h):
    return bool(re.search(r"(?:→|->)", h))


RENAMES = {
    650: [lambda h: "invoice_number" if h == "original_invoice_number" else None],
    725: [lambda h: {"tenure_in_days": "tenure_in_days_system", "order_amount": "order_amount_before_tax",
                     "CM": "CM_before_tax", "marketing_expense": "marketing_expense_before_tax",
                     "credit_cost": "credit_cost_calculated", "logistic_cost": "logistic_cost_before_tax",
                     "ordered_weight": "ordered_weight (kg)", "NM": "NM_before_tax"}.get(h)],
    714: [lambda h: {"invoice_number": "buyer_invoice_number", "invoice_date": "buyer_invoice_date",
                     "invoice_amount": "buyer_invoice_amount", "invoice_status": "buyer_invoice_status"}.get(h)],
    # 831: plain CM / NM / MACC are the projected values; the joined '… → CM' columns are the actuals
    831: [lambda h: {"CM": "projected_CM", "NM": "projected_NM", "MACC": "projected_MACC"}.get(h),
          lambda h: ("actual_" + _last_part(h)) if _joined(h) and _last_part(h) in ("CM", "NM", "MACC") else None],
    # 836: 'Sum of Sum of net_revenue' -> net_revenue, etc.
    836: [lambda h: AGG.sub("", h) if AGG.match(h) else None],
    # 846: '… → Max of outstanding_credit_limit' -> outstanding_credit_limit, '… → Sum of amount' -> total_credit_limit
    846: [lambda h: ({"amount": "total_credit_limit"}.get(_last_part(h), _last_part(h))) if _joined(h) else None],
}
_TEXT_CACHE = {}


def rename_header(card_id, head):
    head = list(head)
    for rule in RENAMES.get(card_id, []):
        for i, h in enumerate(head):
            new = rule(h)
            if new and new != h and new not in head:
                head[i] = new
    return head


def fetch_text(card_id):
    """Return a Metabase question's results as CSV text, with column names mapped (see RENAMES)."""
    if card_id not in _TEXT_CACHE:
        text = _download(card_id)
        lines = text.split("\n", 1)
        head = next(csv.reader(io.StringIO(lines[0])))
        new = rename_header(card_id, head)
        if new != head:
            buf = io.StringIO()
            csv.writer(buf, lineterminator="").writerow(new)
            text = buf.getvalue() + ("\n" + lines[1] if len(lines) > 1 else "")
        _TEXT_CACHE[card_id] = text
    return _TEXT_CACHE[card_id]


def check_columns(specs):
    """Download every question a dashboard needs and check all their columns before building,
    so one run reports every missing column at once. specs: [(card_id, [columns]), ...]"""
    problems = []
    for card_id, needed in specs:
        head = next(csv.reader(io.StringIO(fetch_text(card_id))))
        missing = [c for c in needed if c not in head]
        if missing:
            problems.append(f"Question {card_id} is missing column(s): {', '.join(missing)}. "
                            f"Columns it returned: {', '.join(head)}")
    if problems:
        raise RuntimeError(" || ".join(problems))


def _download(card_id):
    if card_id in LOCAL_CSV:
        text = open(LOCAL_CSV[card_id], encoding="utf-8-sig", newline="").read()
    else:
        key = os.environ.get("METABASE_API_KEY", "").strip()
        if not key:
            raise RuntimeError("METABASE_API_KEY is not set")
        url = f"{METABASE_URL}/api/card/{card_id}/query/csv"
        last = None
        for attempt in range(1, 4):
            try:
                r = requests.post(url, headers={"x-api-key": key}, data={"format_rows": "false"}, timeout=600)
                if r.status_code == 401:
                    raise RuntimeError("Metabase said 401 Unauthorized: the API key is wrong or was revoked")
                if r.status_code == 403:
                    raise RuntimeError(f"Metabase said 403 Forbidden for question {card_id}: the API key's group "
                                       "has no access to the collection this question is saved in")
                if r.status_code == 404:
                    raise RuntimeError(f"Metabase question {card_id} was not found (deleted or renumbered?)")
                r.raise_for_status()
                r.encoding = "utf-8"
                text = r.text.lstrip("﻿")
                break
            except RuntimeError:
                raise
            except Exception as e:  # network blip / Metabase busy: wait and retry
                last = e
                print(f"   question {card_id}: attempt {attempt} failed ({e}); retrying...")
                time.sleep(20 * attempt)
        else:
            raise RuntimeError(f"Could not reach Metabase for question {card_id}: {last}")
        if text.lstrip().startswith("{") and '"error"' in text[:500]:
            raise RuntimeError(f"Metabase returned an error for question {card_id}: {text[:300]}")
    if not text.strip():
        raise RuntimeError(f"Question {card_id} returned nothing")
    return text


def require(card_id, header, needed):
    missing = [c for c in needed if c not in header]
    if missing:
        raise RuntimeError(f"Question {card_id} is missing column(s): {', '.join(missing)}. "
                           f"Columns it returned: {', '.join(header)}")


def clean(v):
    """CSV text -> dashboard value: trimmed text, or null when empty."""
    v = v.strip()
    return v or None


# ---------------------------------------------------------------- HTML data blocks
_DEC = json.JSONDecoder()

def replace_block(html, name, value, compact, ascii_only=False):
    """Replace the JSON after `const|let NAME =` with `value`. Exactly one such block must exist."""
    hits = []
    for m in re.finditer(r"(?:const|let|var)\s+" + re.escape(name) + r"\s*=\s*", html):
        i = m.end()
        if html[i:i + 1] not in "[{":
            continue
        try:
            _, end = _DEC.raw_decode(html, i)
        except ValueError:
            continue
        hits.append((i, end))
    if len(hits) != 1:
        raise RuntimeError(f"Expected one data block named {name}, found {len(hits)}")
    i, end = hits[0]
    text = json.dumps(value, ensure_ascii=ascii_only, separators=(",", ":") if compact else None)
    return html[:i] + text + html[end:]


# ---------------------------------------------------------------- Dashboards
def build_users(today):
    """USERS - Data Quality Check  <-  question 844 'All Active Users - CRM Admins'.
    Every column and row of the question, values trimmed, blanks as null."""
    header, body = fetch_csv(844)
    require(844, header, ["User ID", "Full Name", "Role", "Sub Role", "Reporting Managers",
                          "Manager Name", "Departments", "Monthly Target"])
    if not body:
        raise RuntimeError("Question 844 returned 0 users")
    raw = {"cols": header, "rows": [[clean(v) for v in r] for r in body], "asOf": today}
    print(f"   844: {len(body)} users, {len(header)} columns")
    return {"RAW": (raw, False)}


def build_organisations(today):
    """ORGANISATIONS - Data Quality Check  <-  question 845 'All organisations (Min 1 invoice) + KYC Docs'
    (RAW), and questions 650 + 840 for the billing history (RAW_BILL).
    One row per organisation x commodity. Every column and row of the question; values kept exactly
    as Metabase sends them (not trimmed), blanks as null."""
    header, body = fetch_csv(845)
    require(845, header, ["organisation_id", "organisation_name", "commodity_name", "role", "oracle_side_role",
                          "buyer_invoices_count", "supplier_invoices_count", "pan", "gst_certificate",
                          "cancelled_cheque", "authorisation_letter", "email_confirmation", "office_documents"])
    if not body:
        raise RuntimeError("Question 845 returned 0 rows")
    raw = {"asOf": today, "cols": header, "rows": [[v if v != "" else None for v in r] for r in body]}
    print(f"   845: {len(body)} organisation x commodity rows, "
          f"{len(set(r[header.index('organisation_id')] for r in body))} organisations")
    return {"RAW": (raw, True), "RAW_BILL": (raw_bill(), True)}


def ist_date(v):
    """Metabase date/time -> 'YYYY-MM-DD' in India time. Accepts ISO values (unformatted export)
    and 'December 1, 2026, 8:00 AM' style values (formatted export)."""
    v = (v or "").strip()
    if not v:
        return ""
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return (d.astimezone(IST) if d.tzinfo else d).strftime("%Y-%m-%d")
    except ValueError:
        pass
    for fmt in ("%B %d, %Y, %I:%M %p", "%B %d, %Y"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise RuntimeError(f"Unrecognised date value: {v!r}")


def dict_encode(cols, records):
    """Rows -> {'cols', 'dict', 'rows'}: each column's distinct values listed once, rows hold their positions."""
    values = {c: [] for c in cols}
    pos = {c: {} for c in cols}
    rows = []
    for rec in records:
        row = []
        for c in cols:
            v = rec[c]
            if v not in pos[c]:
                pos[c][v] = len(values[c])
                values[c].append(v)
            row.append(pos[c][v])
        rows.append(row)
    return values, rows


BUYER_COLS = ["order_id", "order_date", "order_status", "order_source", "enquiry_id", "region", "platform",
              "commodity_type", "commodity_name", "invoice_number", "invoice_date", "supplier_organisation_id",
              "supplier_organisation_name", "buyer_code", "buyer_organisation_id", "buyer_organisation_name",
              "sales_person_id", "sales_person_name", "collection_person_id", "collection_person_name"]
CREDIT_COLS = ["organisation_id", "organisation_name", "sales_person_id", "sales_person_name", "buyer_code",
               "last_invoice_date", "last_original_invoice_number", "last_invoice_commodity_platform",
               "last_invoice_commodity_type", "last_invoice_commodity_name", "last_invoice_enquiry_id",
               "last_invoice_order_id", "last_invoice_order_date", "last_invoice_order_status",
               "outstanding_credit_limit", "total_credit_limit"]
# In the dashboard the credit columns are called unutilised_credit_limit (= Metabase's outstanding_credit_limit),
# and the collection person (from question 650) is added at the end.
CREDIT_OUT = CREDIT_COLS[:14] + ["unutilised_credit_limit", "total_credit_limit", "collection_person_name"]
PAYINV_COLS = ["customer_id", "invoice_number", "invoice_date", "invoice_amount", "invoice_status",
               "payment_received_date", "payment_status", "amount_received", "balance", "platform",
               "commodity_type", "commodity_name"]
INACTIVE_MIN_CREDIT = 100000  # same as INACTIVE_MIN_CREDIT in the Buyers dashboard


def build_buyers(today):
    """BUYERS - Data Quality Check
    RAW    <-  question 650 'Buyer (Min 1 Invoice) - RM Mapped through Org': the invoice rows missing a
               sales person, collection person or buyer Oracle code (the only rows the cards count).
    CREDIT <-  question 846 'Buyers Last Invoice Date + Credit Limit': every buyer (Inactive Buyers card),
               plus the collection person from 650. LASTINV <- 846 last invoice date per buyer.
    ONBOARD <- 650 first invoice per buyer. PENDING, PAYINV <- the payment question (PAYMENT_CARD).
    Dates in India time."""
    check_columns([(650, BUYER_COLS), (846, CREDIT_COLS)])
    header, body = fetch_csv(650)
    require(650, header, BUYER_COLS)
    if not body:
        raise RuntimeError("Question 650 returned 0 rows")
    ix = {c: header.index(c) for c in BUYER_COLS}
    kept = []
    for r in body:
        rec = {c: r[ix[c]] for c in BUYER_COLS}
        if any(rec[c].strip() == "" for c in ("sales_person_id", "collection_person_id", "buyer_code")):
            rec["order_date"] = ist_date(rec["order_date"])
            rec["invoice_date"] = ist_date(rec["invoice_date"])
            kept.append(rec)
    values, rows = dict_encode(BUYER_COLS, kept)
    raw = {"cols": BUYER_COLS, "dict": values, "rows": rows, "asOf": today, "total": len(kept)}
    print(f"   650: {len(body)} invoice rows, {len(kept)} with a missing field")

    # collection person per buyer: the one on its latest invoice in question 650 that has one
    coll, coll_day = {}, {}
    for r in body:
        org, name = r[ix["buyer_organisation_id"]].strip(), r[ix["collection_person_name"]].strip()
        day = ist_date(r[ix["invoice_date"]]) or ""
        if org and name and day >= coll_day.get(org, ""):
            coll[org], coll_day[org] = name, day

    header, body = fetch_csv(846)
    require(846, header, CREDIT_COLS)
    ix = {c: header.index(c) for c in CREDIT_COLS}
    num = lambda v: v.replace(",", "").strip()
    credit, lastinv = [], {}
    for r in body:
        rec = [r[ix[c]].strip() if c not in ("organisation_name", "sales_person_name") else r[ix[c]] for c in CREDIT_COLS]
        rec[14], rec[15] = num(rec[14]), num(rec[15])
        rec[5], rec[12] = ist_date(rec[5]), ist_date(rec[12])
        rec.append(coll.get(rec[0], ""))
        credit.append(rec)
        if rec[0] and rec[5]:
            lastinv[rec[0]] = rec[5]
    if not credit:
        raise RuntimeError("Question 846 returned 0 buyers")
    print(f"   846: {len(credit)} buyers, {sum(1 for c in credit if c[14] or c[15])} with a credit limit")
    onboard = {org: b["first"] for org, b in sorted(billing("buyer").items())}
    print(f"   onboarding dates: {len(onboard)} buyers")
    pending, payinv = payments(credit)
    return {"RAW": (raw, True), "ONBOARD": (onboard, True), "LASTINV": (dict(sorted(lastinv.items())), True),
            "CREDIT": ({"cols": CREDIT_OUT, "rows": credit, "asOf": today}, True),
            "PENDING": (pending, True), "PAYINV": ({"cols": PAYINV_COLS, "rows": payinv}, True)}


# Column names accepted in the payment question, in order of preference
PAY_NAMES = {
    "customer_id": ["customer_id", "buyer_organisation_id", "organisation_id"],
    "invoice_number": ["invoice_number", "original_invoice_number"],
    "invoice_date": ["invoice_date"],
    "invoice_amount": ["invoice_amount"],
    "invoice_status": ["invoice_status"],
    "payment_received_date": ["payment_received_date", "payment_received_on"],
    "payment_status": ["payment_status"],
    "amount_received": ["amount_received"],
    "balance": ["balance", "ledger_balance", "outstanding", "outstanding_amount", "outstanding_balance"],
    "platform": ["platform"],
    "commodity_type": ["commodity_type"],
    "commodity_name": ["commodity_name"],
}


def payments(credit):
    """From the payment question: PENDING = amount pending receipt per buyer (sum of the balance of its invoices),
    PAYINV = every invoice of the buyers whose unutilised credit limit is above INACTIVE_MIN_CREDIT
    (the ones the Inactive Buyers card can show). Solar and VOID invoices are left out. Dates in India time."""
    header, body = fetch_csv(PAYMENT_CARD)
    low = {h.strip().lower(): i for i, h in enumerate(header)}
    ix, missing = {}, []
    for col, names in PAY_NAMES.items():
        hit = next((low[n] for n in names if n in low), None)
        if hit is None:
            missing.append(col)
        ix[col] = hit
    if missing:
        raise RuntimeError(f"Question {PAYMENT_CARD} is missing column(s): {', '.join(missing)}. "
                           f"Columns it returned: {', '.join(header)}")

    def f(v):
        v = (v or "").replace(",", "").strip()
        try:
            return round(float(v), 2)
        except ValueError:
            return None

    def solar(r):
        return any("SOLAR" in (r[ix[c]] or "").upper() for c in ("platform", "commodity_type", "commodity_name"))

    def unutilised(c):
        try:
            return float(c[14] or 0)
        except ValueError:
            return 0.0

    show = {c[0] for c in credit if unutilised(c) > INACTIVE_MIN_CREDIT}
    pending, payinv = {}, []
    for r in body:
        cust = r[ix["customer_id"]].strip()
        if not cust or (r[ix["invoice_status"]] or "").strip().upper() == "VOID" or solar(r):
            continue
        bal = f(r[ix["balance"]]) or 0.0
        pending[cust] = round(pending.get(cust, 0.0) + bal, 2)
        if cust in show:
            payinv.append([cust, r[ix["invoice_number"]].strip(), ist_date(r[ix["invoice_date"]]) or None,
                           f(r[ix["invoice_amount"]]), r[ix["invoice_status"]].strip() or None,
                           ist_date(r[ix["payment_received_date"]]) or "", r[ix["payment_status"]].strip() or None,
                           f(r[ix["amount_received"]]), bal, r[ix["platform"]].strip() or None,
                           r[ix["commodity_type"]].strip() or None, r[ix["commodity_name"]].strip() or None])
    if not pending:
        raise RuntimeError(f"Question {PAYMENT_CARD} returned no invoices")
    payinv.sort(key=lambda x: x[2] or "", reverse=True)   # newest invoice first ...
    payinv.sort(key=lambda x: x[0])                       # ... within each buyer
    print(f"   {PAYMENT_CARD}: {len(pending)} buyers with invoices, "
          f"{sum(1 for v in pending.values() if v)} with an amount pending; {len(payinv)} invoices kept for "
          f"{len({p[0] for p in payinv})} buyers with unutilised credit above {INACTIVE_MIN_CREDIT:,}")
    return dict(sorted(pending.items())), payinv


# ---------------------------------------------------------------- Billing history (onboarding dates)
# Every invoice of every organisation, from the full results of question 650 (buyer side) and
# question 840 (supplier side). Used for:
#   Buyers / Vendors  ONBOARD   organisation -> date of its first ever invoice on that side
#   Buyer Orders      BUYERS    buyer -> [date of its first ever invoice, name]
#   Organisations     RAW_BILL  invoices per organisation, side and day, plus the Oracle codes on them
# Dates in India time.
BILL_SIDES = {
    # side: (question, organisation id, organisation name, Oracle code column, side number in RAW_BILL)
    "buyer": (650, "buyer_organisation_id", "buyer_organisation_name", "buyer_code", 0),
    "supplier": (840, "supplier_organisation_id", "supplier_organisation_name", "vendor_oracle_code", 1),
}
_BILLING = {}


def billing(side):
    """{organisation id: {"first": first invoice date, "last": last invoice date, "name": the name used on most of its invoices,
    "days": {date: number of invoices}, "codes": set of Oracle codes}} for one side."""
    if side in _BILLING:
        return _BILLING[side]
    card, id_col, name_col, code_col, _ = BILL_SIDES[side]
    cols = [id_col, name_col, code_col, "invoice_number", "invoice_date"]
    header, body = fetch_csv(card)
    require(card, header, cols)
    ix = {c: header.index(c) for c in cols}
    out, invoices, latest, names = {}, {}, {}, {}
    for r in body:
        org, day = r[ix[id_col]].strip(), ist_date(r[ix["invoice_date"]])
        if not org or not day:
            continue
        b = out.setdefault(org, {"first": day, "last": day, "name": "", "days": {}, "codes": set()})
        b["first"], b["last"] = min(b["first"], day), max(b["last"], day)
        invoices.setdefault((org, day), set()).add(r[ix["invoice_number"]].strip())
        code = r[ix[code_col]].strip()
        if code:
            b["codes"].add(code)
        name = r[ix[name_col]].strip()
        if name:
            c = names.setdefault(org, {})
            c[name] = (c.get(name, (0, ""))[0] + 1, max(c.get(name, (0, ""))[1], day))
    for (org, day), nums in invoices.items():
        out[org]["days"][day] = len(nums)
    for org, c in names.items():
        out[org]["name"] = max(c.items(), key=lambda kv: kv[1])[0]   # most used name, then the most recent
    if not out:
        raise RuntimeError(f"Question {card} returned no invoices with an organisation and a date")
    _BILLING[side] = out
    return out


def raw_bill():
    """RAW_BILL for the Organisations dashboard: {"days": [[organisation, side, date, invoices], ...],
    "codes": {organisation: [[customer codes], [vendor codes]]}}. Side 0 = buyer, 1 = supplier."""
    days, codes = [], {}
    for side, (_, _, _, _, n) in BILL_SIDES.items():
        for org, b in billing(side).items():
            days += [[org, n, d, c] for d, c in b["days"].items()]
            codes.setdefault(org, [[], []])[n] = sorted(b["codes"])
    days.sort(key=lambda d: (d[0], d[1], d[2]))
    print(f"   billing: {len(days)} organisation-days, {len(codes)} organisations")
    return {"days": days, "codes": dict(sorted(codes.items()))}


VENDOR_COLS = ["order_id", "order_date", "order_status", "order_source", "enquiry_id", "platform", "region",
               "commodity_type", "commodity_name", "supplier_organisation_id", "supplier_organisation_name",
               "supplier_category", "vendor_oracle_code", "invoice_number", "original_invoice_number", "invoice_date",
               "invoice_amount", "invoice_status", "supply_person_id", "supply_person_name"]


def build_vendors(today):
    """VENDORS - Data Quality Check  <-  question 840 'Supplier (Min 1 Invoice) - Supply RM Mapping through Org'.
    Invoice rows that have a supplier organisation ID and are missing a supply manager, vendor Oracle code
    or vendor type (the only rows the cards count)."""
    header, body = fetch_csv(840)
    require(840, header, VENDOR_COLS)
    if not body:
        raise RuntimeError("Question 840 returned 0 rows")
    ix = {c: header.index(c) for c in VENDOR_COLS}
    kept = []
    for r in body:
        rec = {c: r[ix[c]] for c in VENDOR_COLS}
        if rec["supplier_organisation_id"].strip() == "":
            continue
        if any(rec[c].strip() == "" for c in ("supply_person_id", "vendor_oracle_code", "supplier_category")):
            rec["order_date"] = ist_date(rec["order_date"])
            rec["invoice_date"] = ist_date(rec["invoice_date"])
            kept.append(rec)
    values, rows = dict_encode(VENDOR_COLS, kept)
    raw = {"cols": VENDOR_COLS, "dict": values, "rows": rows, "asOf": today, "total": len(kept)}
    print(f"   840: {len(body)} invoice rows, {len(kept)} with a missing field")
    sup = sorted(billing("supplier").items())
    onboard = {org: b["first"] for org, b in sup}
    lastinv = {org: b["last"] for org, b in sup}
    print(f"   onboarding and last invoice dates: {len(onboard)} suppliers")
    return {"RAW": (raw, True), "ONBOARD": (onboard, True), "LASTINV": (lastinv, True)}


# ---------------------------------------------------------------- Buyer Orders
BO_COLS = ["enquiry_id", "order_id", "order_date", "order_status", "region", "platform", "commodity_type",
           "commodity_name", "sales_person", "collection_manager_full_name", "payment_type", "payment_term_type",
           "IFC_days", "IBC_days", "tenure_in_days", "credit_cost", "buyer_invoice_number", "buyer_invoice_date",
           "buyer_invoice_amount", "oracle_customer_code", "buyer_organisation_id", "buyer_organisation_name",
           "buyer_invoice_status", "payment_received_on", "supplier_invoice_number", "supplier_invoice_date",
           "supplier_organisation_id", "supplier_organisation_name", "delivery_date", "delivery_status", "item_id",
           "input_type", "ordered_weight", "serviced_weight", "buyer_price_per_kg", "net_revenue",
           "supplier_price_per_kg", "procurement_cost", "freight_per_mt", "logistic_cost", "marketing_cost_mt",
           "marketing_expense", "vehicle_number", "supplier_item_id", "supplier_serviced_weight"]
BO_NUM = {"IFC_days", "IBC_days", "tenure_in_days", "credit_cost", "buyer_invoice_amount", "ordered_weight",
          "serviced_weight", "buyer_price_per_kg", "net_revenue", "supplier_price_per_kg", "procurement_cost",
          "freight_per_mt", "logistic_cost", "marketing_cost_mt", "marketing_expense", "supplier_serviced_weight"}
BO_DATES = {"order_date", "buyer_invoice_date", "payment_received_on", "supplier_invoice_date", "delivery_date"}
ENQ_COLS = ["enquiry_id", "enquiry_date", "expiry_date", "enquiry_status", "platform",
            "region", "commodity_type", "commodity_name", "buyer_organisation_id", "buyer_organisation_name",
            "sales_person", "supply_person_name"]


def is_solar(r):
    """True when the platform, commodity type or commodity name is Solar (Buyer Orders leaves these out completely)."""
    return any("SOLAR" in str(r.get(c) or "").upper() for c in ("platform", "commodity_type", "commodity_name"))


def frame(card_id, needed, numeric=()):
    """Read a question with pandas (blank and 'NA'-style values become empty), keeping only `needed` columns.
    Returns a list of dicts: text as str or None, numeric columns as float or None."""
    import pandas as pd
    text = fetch_text(card_id)
    head = next(csv.reader(io.StringIO(text)))
    require(card_id, head, needed)
    df = pd.read_csv(io.StringIO(text), dtype=str, usecols=needed)
    numeric = [c for c in needed if c in numeric]
    if numeric:
        dn = pd.read_csv(io.StringIO(text), usecols=numeric)
    out = []
    cols_text = {c: df[c].tolist() for c in needed}
    cols_num = {c: dn[c].tolist() for c in numeric}
    for i in range(len(df)):
        rec = {}
        for c in needed:
            v = cols_num[c][i] if c in cols_num else cols_text[c][i]
            if c in cols_num:
                rec[c] = to_float(v)
            else:
                rec[c] = None if v is None or (isinstance(v, float) and v != v) else v
        out.append(rec)
    if not out:
        raise RuntimeError(f"Question {card_id} returned 0 rows")
    return out


def to_float(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return None if v != v else float(v)
    t = str(v).replace(",", "").replace("%", "").strip()
    return float(t) if t else None


def rnd(v, nd, as_int=True):
    """Round like the original build; whole numbers become ints unless as_int=False."""
    if v is None:
        return None
    x = round(v, nd)
    return int(x) if as_int and x == int(x) else x


def pct_factor(pairs, what):
    """Metabase may send a percentage as 24.12 or as 0.2412. Work out which by comparing it with the
    ratio of the underlying numbers. Returns 1 or 100."""
    ratios = sorted(p / r for p, r in pairs if p and r)
    if not ratios:
        return 1
    m = ratios[len(ratios) // 2]
    if 50 <= m <= 200:
        return 1
    if 0.5 <= m <= 2:
        return 100
    raise RuntimeError(f"Could not tell the scale of {what} (median ratio {m})")


def build_buyer_orders(today):
    """BUYER ORDERS - Data Quality Check, from 5 questions:
      714 'Complete Buyer Order Invoice (Item) Overview' -> invoice/item rows + totals
      725 'Order Level CM - MACC View'                   -> proj (projected CM or MACC below 0),
                                                            open (every ORDER_PLACED order) and
                                                            noinv (every order with no buyer invoice)
      831 'CM/NM/MACC (Projected vs Actual)'             -> pva (actual 5% or more below projected)
      836 'Marketing Cost is more than 5% of CM'         -> mkt (orders flagged Alarming)
      631 'Enquiries Item Level'                         -> enq (every Active, Created or Expired enquiry)
    Rows are kept for every order that has an invoice failing a row/invoice check, or that is flagged by an
    order-level check (which includes every ORDER_PLACED order). Solar orders and enquiries are removed from all
    5 questions first. Day counts are worked out in the browser. Dates in India time."""
    from collections import Counter
    as_of = datetime.strptime(today, "%Y-%m-%d").date()

    def days_since(d):
        return (as_of - datetime.strptime(d, "%Y-%m-%d").date()).days

    def plus(d, n):
        return (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=n)).strftime("%Y-%m-%d")

    def dt(v):
        return ist_date(v) or None

    kinds = ("CM", "NM", "MACC")
    c725 = ["order_id", "order_date", "order_status", "enquiry_id", "region", "platform",
            "commodity_type", "commodity_name", "buyer_organisation_id", "sales_person",
            "collection_manager_name", "payment_type", "payment_term_type", "IFC_days", "IBC_days",
            "tenure_in_days_system", "order_amount_before_tax", "CM_before_tax",
            "marketing_expense_before_tax", "credit_cost_calculated", "MACC"]
    c831 = ["enquiry_id", "order_id", "order_date", "order_status", "region", "platform",
            "commodity_type", "commodity_name", "buyer_organisation_id", "sales_person",
            "collection_manager_name"] + [f"{p}{k}{s}" for k in kinds for p, s in
            (("projected_", ""), ("actual_", ""), ("", "_difference"), ("", "_difference_pct"))]
    c836 = ["order_id", "net_revenue", "GM", "CM", "marketing_expense", "marketing_ratio_over_cm", "NM", "marketing_flag"]
    c631 = ["enquiry_id", "enquiry_date", "expiry_date", "enquiry_status", "platform", "region",
            "commodity_type", "commodity_name", "buyer_organisation_id", "buyer_organisation_name",
            "sales_person_name", "supply_person_name", "order_id", "item_id", "item_required_weight",
            "item_target_price"]
    check_columns([(725, c725), (831, c831), (836, c836), (714, BO_COLS), (631, c631)])

    # ---- 725: order level CM & MACC
    head725 = next(csv.reader(io.StringIO(fetch_text(725))))
    name725 = "buyer_organisation_name" if "buyer_organisation_name" in head725 else None
    q725 = frame(725, c725 + ([name725] if name725 else []),
                 numeric={"IFC_days", "IBC_days", "tenure_in_days_system", "order_amount_before_tax",
                          "CM_before_tax", "marketing_expense_before_tax", "credit_cost_calculated", "MACC"})
    q714 = frame(714, BO_COLS, numeric=BO_NUM)
    solar_orders = {r["order_id"] for r in q725 + q714 if is_solar(r)}
    q725 = [r for r in q725 if r["order_id"] not in solar_orders]
    q714 = [r for r in q714 if r["order_id"] not in solar_orders]
    names714 = {r["buyer_organisation_id"]: r["buyer_organisation_name"] for r in q714 if r["buyer_organisation_name"]}

    def order_fields(r, full=True):
        f = {"enquiry_id": r["enquiry_id"], "order_id": r["order_id"], "order_date": dt(r["order_date"]),
             "order_status": r["order_status"], "region": r["region"], "platform": r["platform"],
             "commodity_type": r["commodity_type"], "commodity_name": r["commodity_name"],
             "sales_person": r["sales_person"], "collection_manager_full_name": r["collection_manager_name"],
             "buyer_organisation_id": r["buyer_organisation_id"]}
        if full:
            f.update({"payment_type": r["payment_type"], "payment_term_type": r["payment_term_type"],
                      "IFC_days": rnd(r["IFC_days"], 4), "IBC_days": rnd(r["IBC_days"], 4),
                      "tenure_in_days": rnd(r["tenure_in_days_system"], 4)})
        return f

    def with_name(r):
        f = order_fields(r)
        for k, src in (("IFC_days", "IFC_days"), ("IBC_days", "IBC_days"), ("tenure_in_days", "tenure_in_days_system")):
            if r[src] is None:
                f[k] = None
        org = r["buyer_organisation_id"]
        f["buyer_organisation_name"] = ((r.get(name725) if name725 else None) or names714.get(org)
                                        or billing("buyer").get(org, {}).get("name") or None)
        return f

    proj, open_ = {}, {}
    for r in q725:
        cm, macc = r["CM_before_tax"], r["MACC"]
        if (macc is not None and macc < 0) or (cm is not None and cm < 0):
            proj[r["order_id"]] = {"f": order_fields(r), "m": {k: rnd(r[k], 2) for k in (
                "order_amount_before_tax", "CM_before_tax", "marketing_expense_before_tax",
                "credit_cost_calculated", "MACC")}}
        if r["order_status"] == "ORDER_PLACED":
            open_[r["order_id"]] = {"f": with_name(r), "m": {}}
    print(f"   725: {len(q725)} orders ({len(solar_orders)} Solar orders left out), "
          f"{len(proj)} with projected CM or MACC below 0, {len(open_)} ORDER_PLACED")

    # ---- 831: projected vs actual
    q831 = frame(831, c831,
                 numeric={f"{p}{k}{s}" for k in kinds for p, s in
                          (("projected_", ""), ("actual_", ""), ("", "_difference"), ("", "_difference_pct"))})
    fac = {k: pct_factor([(r[f"{k}_difference_pct"], r[f"{k}_difference"] / abs(r[f"projected_{k}"]))
                          for r in q831 if r[f"{k}_difference"] is not None and r[f"projected_{k}"]], f"{k}_difference_pct")
           for k in kinds}
    q831 = [r for r in q831 if r["order_id"] not in solar_orders and not is_solar(r)]
    pva = {}
    for r in q831:
        pcts = {k: None if r[f"{k}_difference_pct"] is None else r[f"{k}_difference_pct"] * fac[k] for k in kinds}
        if any(v is not None and round(v, 2) >= 5 for v in pcts.values()):
            m = {}
            for k in kinds:
                m[f"projected_{k}"] = rnd(r[f"projected_{k}"], 2)
                m[f"actual_{k}"] = rnd(r[f"actual_{k}"], 2)
                m[f"{k}_difference"] = rnd(r[f"{k}_difference"], 2)
                m[f"{k}_difference_pct"] = rnd(pcts[k], 2)
            pva[r["order_id"]] = {"f": order_fields(r, full=False), "m": m}
    print(f"   831: {len(q831)} orders, {len(pva)} with actual 5% or more below projected")

    # ---- 836: marketing cost vs CM
    q836 = frame(836, c836,
                 numeric={"net_revenue", "GM", "CM", "marketing_expense", "marketing_ratio_over_cm", "NM"})
    f836 = pct_factor([(r["marketing_ratio_over_cm"], r["marketing_expense"] / r["CM"]) for r in q836
                       if r["marketing_ratio_over_cm"] and r["marketing_expense"] and r["CM"]], "marketing_ratio_over_cm")
    q836 = [r for r in q836 if r["order_id"] not in solar_orders]
    mkt = {}
    for r in q836:
        exact = (r["marketing_expense"] / r["CM"]) if r["marketing_expense"] is not None and r["CM"] else None
        if str(r["marketing_flag"] or "").strip().upper() == "ALARMING" or (exact is not None and r["CM"] > 0 and exact >= 0.05):
            vals = {k: rnd(r[k], 2, as_int=False) for k in ("net_revenue", "GM", "CM", "marketing_expense")}
            ratio = r["marketing_ratio_over_cm"]
            vals["marketing_ratio_over_cm"] = rnd(None if ratio is None else ratio * f836, 2, as_int=False)
            vals["NM"] = rnd(r["NM"], 2, as_int=False)
            mkt[r["order_id"]] = vals
    print(f"   836: {len(q836)} orders, {len(mkt)} flagged Alarming")

    # ---- 714: invoice / item rows (read above, Solar already removed)
    recs = []
    for r in q714:
        rec = {}
        for c in BO_COLS:
            v = r[c]
            rec[c] = rnd(v, 4) if c in BO_NUM else (dt(v) if c in BO_DATES else v)
        recs.append(rec)

    def blank(v):
        return v is None or str(v).strip() == ""

    def zb(v):
        return blank(v) or float(v) == 0

    # Keep only the orders that fail at least one card. These rules must match the cards in
    # order_invoice_data_quality_check.html (15 Dec 2026 version): buyer items and vehicle number are
    # checked line by line; the supplier cards use the supplier's own item, serviced weight and price.
    def row_fails(r):
        has_item, has_sup = not blank(r["item_id"]), not blank(r["supplier_invoice_number"])
        has_sup_item = not blank(r["supplier_item_id"])
        return (not has_item
                or (has_item and (zb(r["serviced_weight"]) or zb(r["buyer_price_per_kg"])))
                or blank(r["vehicle_number"])
                or not has_sup or blank(r["supplier_organisation_id"])
                or (has_sup and not has_sup_item)
                or (has_sup and has_sup_item and (zb(r["supplier_price_per_kg"]) or zb(r["supplier_serviced_weight"]))))

    def inv_fails(rs):
        status = [str(r["buyer_invoice_status"] or "").lower() for r in rs]
        return (any(row_fails(r) for r in rs)
                or all(blank(r["buyer_invoice_status"]) for r in rs)
                or any("delet" in x or "cancel" in x for x in status))

    by_inv = {}
    for r in recs:
        if not blank(r["buyer_invoice_number"]):
            by_inv.setdefault((r["order_id"], r["buyer_invoice_number"]), []).append(r)
    with_inv = {o for o, _ in by_inv}
    # orders with no buyer invoice: their fields from question 714 (where the order has rows), else from 725
    F714 = ["enquiry_id", "order_id", "order_date", "order_status", "region", "platform", "commodity_type",
            "commodity_name", "sales_person", "collection_manager_full_name", "buyer_organisation_id",
            "buyer_organisation_name", "payment_type", "payment_term_type", "IFC_days", "IBC_days", "tenure_in_days"]
    first714 = {}
    for r in recs:
        first714.setdefault(r["order_id"], r)
    noinv = {}
    for o, r in first714.items():
        if o not in with_inv:
            noinv[o] = {"f": {k: r[k] for k in F714}, "m": {}}
    for r in q725:
        if r["order_id"] not in with_inv and r["order_id"] not in noinv:
            noinv[r["order_id"]] = {"f": with_name(r), "m": {}}
    flagged = set(mkt) | set(proj) | set(pva) | set(open_)
    keep = {o for (o, _), rs in by_inv.items() if inv_fails(rs)} | (flagged & with_inv)
    kept = [r for r in recs if r["order_id"] in keep]
    values, rows = dict_encode(BO_COLS, kept)

    inv_plat = Counter(by_inv[k][0]["platform"] for k in by_inv)
    first = {}
    for r in recs:
        first.setdefault(r["order_id"], r["platform"])
    totals = {"invoices": len(by_inv),
              "buyers": len({rs[0]["buyer_organisation_id"] for rs in by_inv.values()} - {None}),
              "invoicesByPlatform": dict(sorted(inv_plat.items())),
              "orders": len(first),
              "ordersByPlatform": dict(Counter(first.values()).most_common())}
    print(f"   714: {len(q714)} rows, {totals['orders']} orders, {totals['invoices']} invoices; "
          f"keeping {len(kept)} rows of {len(keep)} orders with an issue")

    # ---- 631: every Active, Created or Expired enquiry (days open are worked out in the browser)
    q631 = frame(631, c631, numeric={"item_required_weight", "item_target_price"})
    solar_enq = {r["enquiry_id"] for r in q631 if is_solar(r)}
    enq = {}
    for r in q631:
        if r["enquiry_id"] in solar_enq or r["enquiry_status"] not in ("ACTIVE", "CREATED", "EXPIRED"):
            continue
        e = enq.get(r["enquiry_id"])
        if e is None:
            e = enq[r["enquiry_id"]] = {
                "enquiry_id": r["enquiry_id"], "enquiry_date": dt(r["enquiry_date"]),
                "expiry_date": dt(r["expiry_date"]), "enquiry_status": r["enquiry_status"],
                "platform": r["platform"], "region": r["region"], "commodity_type": r["commodity_type"],
                "commodity_name": r["commodity_name"], "buyer_organisation_id": r["buyer_organisation_id"],
                "buyer_organisation_name": r["buyer_organisation_name"], "sales_person": r["sales_person_name"],
                "supply_person_name": r["supply_person_name"], "_items": []}
        e["_items"].append([r["item_id"], rnd(r["item_required_weight"], 4), rnd(r["item_target_price"], 4)])
    ev, er = dict_encode(ENQ_COLS, list(enq.values()))
    for row, e in zip(er, enq.values()):
        row.append(e["_items"])
    totals["solarOrdersRemoved"] = len(solar_orders)
    totals["solarEnquiriesRemoved"] = len(solar_enq)
    print(f"   631: {len(q631)} enquiry items, {len(enq)} Active/Created/Expired enquiries "
          f"({len(solar_enq)} Solar enquiries left out); {len(noinv)} orders without a buyer invoice")

    raw = {"enq": {"cols": ENQ_COLS, "dict": ev, "rows": er}, "asOf": today, "totals": totals,
           "cols": BO_COLS, "dict": values, "rows": rows, "mkt": mkt, "proj": proj, "pva": pva, "open": open_,
           "noinv": noinv}
    buyers = {org: [b["first"], b["name"]] for org, b in sorted(billing("buyer").items())}
    print(f"   onboarding dates: {len(buyers)} buyers")
    return {"RAW": (raw, True, True), "BUYERS": (buyers, True, True)}


DASHBOARDS = {
    # key: (html file, builder)
    "users": ("users_data_quality_check.html", build_users),
    "organisations": ("organisation_data_quality_check.html", build_organisations),
    "buyers": ("buyer_data_quality_check.html", build_buyers),
    "vendors": ("vendor_data_quality_check.html", build_vendors),
    "buyer_orders": ("order_invoice_data_quality_check.html", build_buyer_orders),
}


# ---------------------------------------------------------------- Main
def main(argv):
    names = []
    it = iter(argv)
    for a in it:
        if a == "--csv":
            card, path = next(it).split("=", 1)
            LOCAL_CSV[int(card)] = path
        else:
            names.append(a)
    names = names or list(DASHBOARDS)
    unknown = [n for n in names if n not in DASHBOARDS]
    if unknown:
        sys.exit(f"Unknown dashboard(s): {', '.join(unknown)}. Choose from: {', '.join(DASHBOARDS)}")

    today = os.environ.get("COE_AS_OF") or datetime.now(IST).strftime("%Y-%m-%d")  # COE_AS_OF: testing only
    failed = []
    for name in names:
        path, builder = DASHBOARDS[name]
        print(f"== {name} ({path})")
        try:
            blocks = builder(today)
            html = open(path, encoding="utf-8").read()
            for block, (value, compact, *opt) in blocks.items():
                html = replace_block(html, block, value, compact, *opt)
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
            print(f"   updated, data as of {today}")
        except Exception as e:
            failed.append(name)
            for msg in str(e).split(" || "):
                print(f"   NOT UPDATED: {msg}")
    if failed:
        sys.exit(f"Finished with errors. Not updated: {', '.join(failed)} (they keep their previous data).")
    print("All done.")


if __name__ == "__main__":
    main(sys.argv[1:])
