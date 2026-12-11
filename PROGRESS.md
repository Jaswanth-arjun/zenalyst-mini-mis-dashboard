# Progress

Last updated with the July-September run in this repo.

## Status

| # | Item | State |
| --- | --- | --- |
| 1 | Project structure, SQLite schema, idempotent ingestion | Done |
| 2 | Core reconciliation, exceptions, MIS, `verify_july.py` | Done — 100 % on July |
| 3 | One-command CLI (`run --input … --output …`) | Done |
| 4 | Streamlit dashboard | Done |
| 5 | `README.md`, `DESIGN.md`, this file | Done |
| 6 | Bonus AI rule engine (`--rules`) | Done — 874/874 July rows exact |

## July verification scores

```
python verify_july.py
  LINKS        predicted 591  expected 591  tp 591
               precision 1.0000  recall 1.0000  F1 1.0000
  EXCEPTIONS   predicted 5  expected 5  tp 5
               precision 1.0000  recall 1.0000  F1 1.0000
  MIS          revenue 49,632,299.00            OK
               expenses 40,326,028.86           OK
               net_cash_flow -19,604,077.61     OK
               closing_bank_balance 16,845,922.39  OK
               receivables_outstanding 100,053,528.96  OK
               payables_outstanding 45,643,027.69     OK
               top_5_vendors                    OK
               unreconciled 1 line / 590.00     OK
  RESULT       links OK | exceptions OK | MIS OK
```

```
python verify_bonus.py
  July rows ours=874 expected=874, missing 0, extra 0
  every column 874/874 (100 %), rows identical 874/874
```

## Checks run

- `python run.py run --input . --output output` — 1179 invoices, 785 vouchers,
  981 bank lines, 1823 match rows, 11 exceptions, 3 months of MIS.
- Same command twice into the same folder: row counts unchanged and
  `matches.csv`, `exceptions.csv`, `mis_summary.json` byte-identical (idempotent).
- Two runs into two fresh folders: byte-identical output files (deterministic).
- `streamlit run dashboard.py` — page renders the July-September figures.

## Known gaps

- **Cross-month bank lag.** A voucher dated on the 31st can match a bank line in
  the next month; both are linked, but the link appears in the earlier month's
  slice of `matches.csv` (the answer key's own rule).
- **Part payments** are only linked when the voucher closes the invoice's exact
  remaining balance. A genuinely odd part payment with no reference stays
  unlinked rather than risking a false link.
- **No `needs_review` cases in this data.** The rule is implemented (two equally
  good candidates, or two invoice combinations) but July-September produced none,
  so that path is unexercised.
- **Unmatched Tally vouchers are not exceptions.** The key only flags bank lines
  as `unmatched`, and an unmatched customer receipt can be a legitimate advance.
- The dashboard is read-only and has no drill-down into individual links.

## Exact commands

```bash
# environment
pip install -r requirements.txt

# full pipeline + dashboard data
python run.py run --input . --output output

# bonus (rules compile + standard records)
python run.py run --input . --output output --rules bonus/rules_sample.md

# scorecards
python verify_july.py
python verify_bonus.py

# dashboard
streamlit run dashboard.py
```
