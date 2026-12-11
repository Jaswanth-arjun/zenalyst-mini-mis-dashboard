# Zenalyst take-home: Mini MIS Dashboard

A deterministic Python pipeline that ingests SAP invoices, Tally vouchers and a
bank statement, reconciles them, flags exceptions and reports monthly MIS, plus a
one-page dashboard.

One command runs everything:

```bash
pip install -r requirements.txt
python run.py run --input . --output output
```

On Windows you can also use `run.bat --input . --output output`.

That writes, into `output/`:

| File | What it holds |
| --- | --- |
| `matches.csv` | every link: `sap`↔`tally` and `tally`↔`bank` (never `sap`↔`bank`) |
| `exceptions.csv` | at most one exception per record, most specific type first |
| `mis_summary.json` | monthly MIS keyed by `YYYY-MM`, all amounts in INR |
| `standard_records.csv` | bonus output, only when `--rules` is passed |
| `zenalyst.db` | the SQLite database the run used |

## The data pack

Three months of data (1 July to 30 September 2026) for a fictional construction
company, plus the July answer key.

| File | What it is | ID column |
| --- | --- | --- |
| `sap_invoices.csv` | Sales and purchase invoices from SAP, including invoices posted before July that were still open on 1 July | `Document No` |
| `tally_vouchers.csv` | The company's bank book, exported from Tally | `Voucher No` |
| `bank_statement.csv` | The bank statement for the same current account | `Txn ID` |
| `opening_balances.json` | Opening balance in Tally and at the bank on 1 July 2026 | – |
| `answer_key_july/` | Expected `matches.csv`, `exceptions.csv` and `mis_summary.json` for July | – |
| `bonus/` | Sample rules file and the expected July standard records | – |

Things to know about the data:

- **Tally amounts:** Debit is money coming into the bank, Credit is money going out.
  Amounts use Indian digit grouping (`1,23,456.00`).
- **Journal vouchers:** book entries that hit the bank account, such as bank
  charges or interest booked by the accounts team.
- **TDS:** rates vary by party type (0.1 %, 1 %, 2 %, 10 %), charged on the net
  (pre-GST) amount, rounded to whole rupees. Cash is lower than the gross.
- **Dates:** each file uses its own format (`DD.MM.YYYY`, `D-Mon-YY`,
  `DD/MM/YYYY`) and the same transaction can be a few days apart in Tally and the
  bank.

## How it works (short version)

1. **Ingest** the four files into a normalised SQLite schema (`parties`,
   `invoices`, `vouchers`, `bank_lines`, `links`, `exceptions`). Every row is an
   upsert on its natural key, so ingestion is idempotent.
2. **Reconcile** in passes, surest first: amount net of TDS, then the reference
   written in the narration, then multi-invoice settlements, then part payments;
   for the bank: journal vouchers, exact amounts, one bank line for several
   vouchers, then small charge differences. A tie is never forced — it becomes
   `needs_review`.
3. **Flag exceptions**: `duplicate`, `amount_mismatch`, `unmatched`,
   `needs_review`, at most one per record. Unpaid SAP invoices are not
   exceptions.
4. **Compute MIS** per month from the links, then write the three files.

Full details, schema and scaling notes: [DESIGN.md](DESIGN.md).

## Verification

```bash
python verify_july.py     # links + exceptions F1, MIS field-by-field diff
python verify_bonus.py    # bonus standard records vs the expected July file
```

Current result on July (`output` regenerated from this repo):

```
LINKS        precision 1.0000  recall 1.0000  F1 1.0000   (591/591 pairs)
EXCEPTIONS   precision 1.0000  recall 1.0000  F1 1.0000   (5/5 records)
MIS          all 9 figures and top_5_vendors match the key exactly
BONUS        874/874 July rows identical, every field 100 %
```

## Dashboard

```bash
streamlit run dashboard.py
```

Month filter, the exact MIS figures from `mis_summary.json`, a 3-month trend
chart and table, top 5 vendors, and the `exceptions.csv` list with a type filter.

## Bonus: AI rule engine

```bash
python run.py run --input . --output output --rules bonus/rules_sample.md
```

The rules file is read **once** and compiled into a structured specification
(party → category map, category keywords, flag thresholds). If `OPENAI_API_KEY`
is set, one LLM call does that compile and the result is cached next to the rules
file; otherwise the built-in defaults are used. The specification is then applied
with plain deterministic Python to every row — the LLM never sees a row.

Optional environment variables: `ZENALYST_LLM_MODEL` (default `gpt-4o-mini`),
`ZENALYST_LLM_BASE_URL` for an OpenAI-compatible endpoint.

Output columns: `source, source_id, txn_date, party_id, direction, amount,
category, reference, flags`.

## Project layout

```
run.py / run.bat        one-command entry point
dashboard.py            Streamlit dashboard
verify_july.py          July scorecard (links, exceptions, MIS)
verify_bonus.py         bonus scorecard
zenalyst/
  parsing.py            dates, Indian numbers, references, party names
  db.py                 SQLite schema + indexes
  ingest.py             idempotent loaders (upserts)
  reconcile.py          the matching passes
  mis.py                monthly MIS from the database
  rules.py              bonus: rules -> spec -> standard records
  exports.py            CSV / JSON writers
  pipeline.py, cli.py   wiring and command line
```

## Corrections to the brief

Two SAP document numbers in the brief's worked examples do not match this data
pack. Everything else in the examples is correct.

| Worked example | Brief says | In this data |
| --- | --- | --- |
| 1 · Kanchi Educational Society, INV-2113 | 9000045131 | 9000045129 |
| 3 · Sri Balaji Cements, SBC/897/26-27 | 5100078278 | 5100078276 |

The July answer key uses the numbers in this data.
