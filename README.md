# COE Dashboards – Centre of Excellence, Data Quality Check

Six data quality dashboards, refreshed automatically from Metabase every day at **10:00 AM India time** and shown behind one password-protected link:

**https://snehaagrawal21.github.io/coe-dashboards/**

Nobody needs to download or upload CSV files. GitHub does it every morning.

---

## How it works

```
Metabase (12 questions)
      │  downloaded every day at 10:00 AM India time, using the API key
      ▼
GitHub Actions (timer in .github/workflows/sync_coe.yml)
      ├── sync_dashboard.py → question 784 → Approval Matrix
      └── sync_coe.py       → other 11 questions → other 5 dashboards
      │  fresh data saved into the dashboard files ("Daily COE sync" commit)
      ▼
6 dashboard HTML files
      │  all opened from one front page
      ▼
index.html (password screen, then 6 cards)
      │  published by GitHub Pages
      ▼
https://snehaagrawal21.github.io/coe-dashboards/
```

Only the data inside the dashboards changes each day. The link, the password and the design stay the same.

---

## The 6 dashboards

| Dashboard | File | Metabase questions |
| --- | --- | --- |
| Users | `users_data_quality_check.html` | 844 |
| Organisations | `organisation_data_quality_check.html` | 845 (plus 650 and 840 for billing history) |
| Buyers | `buyer_data_quality_check.html` | 650, 846, 390 (payment compliance: amount pending, invoices of inactive buyers) |
| Vendors | `vendor_data_quality_check.html` | 840 (including onboarding dates) |
| Buyer Orders | `order_invoice_data_quality_check.html` | 831, 725, 714, 836, 631 (plus 650 for buyer onboarding dates) |
| Approval Matrix | `Approval_Matrix_Dashboard.html` | 784 |

---

## Files in this repository

| File | What it does |
| --- | --- |
| `index.html` | Front page: asks for the password every time, then shows the 6 cards. Clicking a card opens that dashboard exactly as designed. |
| 6 dashboard `.html` files | The dashboards. Each holds its design, its checks and its data. |
| `sync_coe.py` | Downloads the 11 questions for Users, Organisations, Buyers, Vendors and Buyer Orders, and puts the fresh data into their files. |
| `sync_dashboard.py` | Downloads question 784 and puts the fresh data into the Approval Matrix file. |
| `.github/workflows/sync_coe.yml` | The daily timer. Runs both programs, saves the updated files and reports any errors. |
| `README.md` | This page. |

**Secrets** (Settings → Secrets and variables → Actions), kept hidden by GitHub:

- `METABASE_API_KEY` – the Metabase API key
- `METABASE_CARD_ID` – 784 (Approval Matrix question)

---

## Common tasks

**Refresh now:** Actions → Sync COE Dashboards → Run workflow → Run workflow. Takes about 8 minutes.

**Change the refresh time:** edit `.github/workflows/sync_coe.yml`, line `- cron: "30 4 * * *"`. The time is in UTC (India time minus 5 hours 30 minutes), minute first, then hour. Example: 9:00 AM India = `"30 3 * * *"`.

**Change the password:** on a Mac, run `echo -n 'NewPassword' | shasum -a 256` in Terminal. Copy the long code and paste it between the quotes of `var LOCK_HASH = '...';` in `index.html`. The password itself is never stored in this repository.

**Change the API key:** Settings → Secrets and variables → Actions → `METABASE_API_KEY` → pencil → Update secret.

**A run shows a red cross:** open the run → sync → the failed step, and read the lines that say **NOT UPDATED**. A dashboard that fails keeps its last good data, and the others still update.

---

## Important rules

- When editing a Metabase question, always use **Save → Replace original question**, so its number stays the same.
- Don't rename or remove columns the dashboards use, unless the programs are updated to match.
- Keep all dashboard files in the main folder with the same file names. `index.html` finds them by name.
- Don't disable the workflow. If GitHub pauses it after 60 days without changes, re-enable it under Actions.
