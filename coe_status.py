"""
COE front page status  ->  index.html

Runs after sync_dashboard.py and sync_coe.py. Opens each dashboard in a hidden browser, reads the
numbers the dashboard itself works out, and writes them into the STATUS block in index.html. The front
page then shows, under each card, either "Non Compliant: <count>" or "Compliant" (count is 0).

What is counted (each record once, however many cards it fails):
  Organisations  - the dashboard's Non Compliant organisations (total minus Compliant). Like the
                   dashboard, "Incomplete KYC - Including Letter" is not counted.
  Buyers         - buyers on any card (Missing buckets, edge cases left out), except
                   "Inactive Buyers (Last 6 months) with Open Credit Limit"
  Vendors        - vendors on any card (Missing buckets, edge cases left out)
  Users          - the dashboard's Non Compliant users, plus sales admins on the
                   "Sales Admin - Monthly Target Missing" card. "Previous Months Target Missing" is left out.
  Buyer Orders   - orders on any order card, except the cards under "Margin Alerts"
  Approval       - "Worth a Closer Look" (unique enquiry IDs)
These exclusions apply to the front page only; the counts inside each dashboard do not change.

The dashboards are read as they are; nothing in them is changed. For Buyers, Vendors and Users one line
is added to a temporary copy so the script can see the dashboard's own result. If a dashboard can't be
read (for example its code changed), its status is left blank on the front page and this script says
why, but the other dashboards and the refresh are not affected.

Run locally:  pip install playwright && python -m playwright install chromium && python coe_status.py
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone

from playwright.sync_api import sync_playwright

from sync_coe import replace_block

IST = timezone(timedelta(hours=5, minutes=30))
INDEX = "index.html"
TIMEOUT = 180_000  # ms per dashboard: the orders file is large

# key on the front page -> (file, unit, patch, reader)
#   patch: (anchor text in the dashboard, line added after it) to expose the dashboard's own result
PATCH_MODEL = ("let model = {};", "window.__COE_MODEL = () => model;")
PATCH_ORDERS = ("const model = {};", "window.__COE_MODEL = () => model;")
BUYERS_LEFT_OUT = {"inactive"}  # Inactive Buyers (Last 6 months) with Open Credit Limit
MARGIN_LABEL = "Margin Alerts"   # order cards in the rows under this heading are left out
PATCH_USERS = ("const needFix = rows.filter(", None)  # line added after the statement ends

READ_SUMMARY = """() => {
  const s = document.getElementById('summary');
  return s ? s.innerText : null;
}"""

READ_BUYERS_VENDORS = """(leftOut) => {
  const get = window.__COE_MODEL;
  if (!get) return null;
  const model = get();
  const keys = new Set(), cards = {};
  for (const [k, v] of Object.entries(model)) {
    if (!v || !v.groups || !v.groups.missing) return null;
    if (!leftOut.includes(k)) v.groups.missing.forEach((o) => keys.add(String(o._key)));
    cards[k] = v.groups.missing.length;
  }
  const shown = [...document.querySelectorAll('.card-num')].map((e) => Number(e.textContent.replace(/[^0-9]/g, '')));
  return { n: keys.size, cards, shown };
}"""

READ_USERS = """() => {
  const u = window.__COE_USERS;
  if (!u) return null;
  const ids = new Set(u.needFix.map((r) => r['User ID']));
  const target = (u.model.sales_target && u.model.sales_target.missing) || null;
  if (!target) return null;
  target.forEach((r) => ids.add(r['User ID']));
  return { n: ids.size, needFix: u.needFix.length, target: target.length };
}"""

READ_ORDERS = """(marginLabel) => {
  const get = window.__COE_MODEL;
  if (!get) return null;
  const model = get();
  // rows (card sections) under the Margin Alerts heading
  const label = [...document.querySelectorAll('.group-label')].find((p) => p.textContent.trim() === marginLabel);
  if (!label) return null;
  const marginRows = new Set();
  for (let e = label.nextElementSibling; e && !e.classList.contains('group-label'); e = e.nextElementSibling)
    if (e.id) marginRows.add(e.id);
  const marginKeys = new Set();
  marginRows.forEach((id) => document.querySelectorAll('#' + id + ' [data-type]').forEach((c) => marginKeys.add(c.dataset.type)));
  // enquiry cards count enquiries, not orders: the dashboard leaves them out of Non Compliant too
  const enquiryKeys = new Set([...document.querySelectorAll('[data-type]')]
    .filter((c) => /enquir/i.test((c.querySelector('.card-sub') || {}).textContent || '')).map((c) => c.dataset.type));
  const all = new Set(), front = new Set(), keys = [];
  for (const [k, v] of Object.entries(model)) {
    if (!v || !v.orders || !v.orders.missing || enquiryKeys.has(k)) continue;
    keys.push(k);
    v.orders.missing.forEach((o) => { all.add(o.order_id); if (!marginKeys.has(k)) front.add(o.order_id); });
  }
  return { n: front.size, all: all.size, margin: [...marginKeys], keys };
}"""

READ_APPROVAL = """() => {
  for (const k of document.querySelectorAll('#kpiRow .kpi')) {
    const l = k.querySelector('.label'), v = k.querySelector('.value');
    if (l && v && l.textContent.trim() === 'Worth a Closer Look') return v.textContent;
  }
  return null;
}"""

DASHBOARDS = {
    "organisation": ("organisation_data_quality_check.html", "organisations", None),
    "buyer": ("buyer_data_quality_check.html", "buyers", PATCH_MODEL),
    "vendors": ("vendor_data_quality_check.html", "vendors", PATCH_MODEL),
    "users": ("users_data_quality_check.html", "users", PATCH_USERS),
    "orders": ("order_invoice_data_quality_check.html", "orders", PATCH_ORDERS),
    "approval": ("Approval_Matrix_Dashboard.html", "enquiries", None),
}


def num(text):
    return int(re.sub(r"[^0-9]", "", text))


def summary_number(text, label):
    """'11,414 Orders  4,600 Compliant  6,814 Non Compliant' -> number before `label`."""
    m = re.search(r"([\d,]+)\s+" + re.escape(label) + r"\b", text)
    if not m:
        raise RuntimeError(f"'{label}' not found in the summary line: {text!r}")
    return num(m.group(1))


def patched_copy(path, patch, tmp):
    html = open(path, encoding="utf-8").read()
    if patch:
        anchor, line = patch
        if html.count(anchor) != 1:
            raise RuntimeError(f"code line '{anchor}' not found once (found {html.count(anchor)}); "
                               "the dashboard code changed, so its status can't be read")
        if line is None:  # users: add after the needFix statement (ends at the first ';' + newline)
            i = html.index(anchor)
            end = html.index(";\n", i) + 2
            html = html[:end] + "  window.__COE_USERS = { needFix, model };\n" + html[end:]
        else:
            i = html.index(anchor) + len(anchor)
            html = html[:i] + " " + line + html[i:]
    out = os.path.join(tmp, os.path.basename(path))
    open(out, "w", encoding="utf-8").write(html)
    return out


def read_one(page, key, path, tmp):
    file, unit, patch = DASHBOARDS[key]
    url = "file://" + os.path.abspath(patched_copy(path, patch, tmp))
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(url, wait_until="load", timeout=TIMEOUT)

    if key == "approval":
        page.wait_for_selector("#kpiRow .kpi .value", timeout=TIMEOUT)
        v = page.evaluate(READ_APPROVAL)
        if v is None:
            raise RuntimeError("'Worth a Closer Look' card not found")
        return num(v), None
    if key in ("buyer", "vendors"):
        page.wait_for_selector(".card-num", timeout=TIMEOUT)
        r = page.evaluate(READ_BUYERS_VENDORS, sorted(BUYERS_LEFT_OUT) if key == "buyer" else [])
        if r is None:
            raise RuntimeError("could not read the cards")
        # self-check: the counts behind the cards must match the numbers shown on them
        if sorted(r["cards"].values()) != sorted(r["shown"]):
            raise RuntimeError(f"card numbers don't match (read {r['cards']}, shown {r['shown']})")
        return r["n"], None
    if key == "users":
        page.wait_for_selector(".card-num", timeout=TIMEOUT)
        r = page.evaluate(READ_USERS)
        if r is None:
            raise RuntimeError("could not read the users result")
        text = page.evaluate(READ_SUMMARY) or ""
        compliant = summary_number(text, "Compliant")
        active = summary_number(text, "Active Users")
        if active - compliant != r["needFix"]:  # self-check against the dashboard's own summary
            raise RuntimeError(f"summary shows {active - compliant} non compliant, read {r['needFix']}")
        return r["n"], None
    # organisation, orders: the summary line
    page.wait_for_function("() => { const s = document.getElementById('summary'); return s && /Compliant/.test(s.innerText); }",
                           timeout=TIMEOUT)
    text = page.evaluate(READ_SUMMARY)
    if key == "orders":
        r = page.evaluate(READ_ORDERS, MARGIN_LABEL)
        if r is None:
            raise RuntimeError(f"could not read the order cards or the '{MARGIN_LABEL}' heading")
        if not r["margin"]:
            raise RuntimeError(f"no cards found under '{MARGIN_LABEL}'")
        shown = summary_number(text, "Non Compliant")
        if r["all"] != shown:  # self-check: all order cards together must give the dashboard's own number
            raise RuntimeError(f"summary shows {shown} non compliant, read {r['all']}")
        return r["n"], None
    return summary_number(text, "Organisations") - summary_number(text, "Compliant"), None


def main():
    today = os.environ.get("COE_AS_OF") or datetime.now(IST).strftime("%Y-%m-%d")
    status = {"asOf": today, "items": {}}
    problems = []
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
        browser = p.chromium.launch()
        for key, (file, unit, _) in DASHBOARDS.items():
            print(f"== {key} ({file})")
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            try:
                n, _ = read_one(page, key, file, tmp)
                status["items"][key] = {"n": n, "unit": unit}
                print(f"   {'Compliant' if n == 0 else f'Non Compliant: {n:,}'} {unit if n else ''}".rstrip())
            except Exception as e:
                status["items"][key] = None
                problems.append(key)
                print(f"   STATUS NOT READ: {e}")
            finally:
                page.close()
        browser.close()

    html = open(INDEX, encoding="utf-8").read()
    html = replace_block(html, "STATUS", status, True)
    open(INDEX, "w", encoding="utf-8").write(html)
    print(f"index.html status updated ({today})")
    if problems:
        sys.exit(f"Status not read for: {', '.join(problems)} (their note is left blank on the front page).")


if __name__ == "__main__":
    main()
