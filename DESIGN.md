# Design

## 1. Shape of the system

```
input CSVs ──► ingest.py ──► SQLite (normalised) ──► reconcile.py ──► links + exceptions
                                                            │
                                                            ├──► mis.py  ──► mis_summary.json
                                                            └──► exports.py ──► matches.csv, exceptions.csv
rules.md ──► rules.py (one LLM call) ──► spec JSON ──► deterministic apply ──► standard_records.csv
```

`pipeline.run_pipeline()` is the only wiring point; the CLI, the verifiers and
the dashboard all go through the files it writes.

## 2. Schema

| Table | Key | Purpose |
| --- | --- | --- |
| `parties` | `party_id` | SAP customer/vendor master (name, kind) |
| `invoices` | `document_no` | SAP invoices; `reference_key` is the normalised invoice/bill number |
| `vouchers` | `voucher_no` | Tally bank book; `amount` is signed (`debit - credit`) |
| `bank_lines` | `txn_id` | bank statement; `amount` is signed (`credit - debit`) |
| `links` | `(left_source, left_id, right_source, right_id)` | one row per reconciliation pair, with `match_group` for multi-links |
| `exceptions` | `(source, record_id)` | at most one exception per record, enforced by the primary key |
| `party_aliases` | `alias` | Tally ledger name → SAP party id, learned from references |
| `opening_balance` | `as_of` | the JSON file, for the bank reconciliation |

Indexes: `invoices(posting_date)`, `invoices(reference_key)`,
`invoices(party_id)`, `vouchers(voucher_date)`, `vouchers(party_id)`,
`bank_lines(txn_date)`, `links(left_source, left_id)`,
`links(right_source, right_id)`.

**Idempotency.** Every load is `INSERT ... ON CONFLICT(<natural key>) DO UPDATE`.
Derived tables (`links`, `exceptions`, `party_aliases`) are deleted and rebuilt
inside one transaction, so a second run produces byte-identical output files.

## 3. Reconciliation passes

Surest matches consume records first, so a weak rule never steals a record from
a strong one. Only unmatched records enter the next pass.

**SAP ↔ Tally**

1. **Amount net of TDS** per party: `voucher = gross − round(net × rate)` for
   rate ∈ {0, 0.1 %, 1 %, 2 %, 10 %}. Wins over a reference, because narrations
   carry typos (`SBC/887/06-27`, a bill of the wrong party).
2. **Reference in the narration** (`Inv 2111`, `SBC/897/26-27`, `Inv 2129, 2144`),
   accepted only when the invoice belongs to the same party.
3. **Residual** after a reference: the narration named more invoices than the
   amount implies — search the party's other invoices for the exact remainder.
4. **Combinations**: 2–4 invoices of one party settled by one voucher.
5. **Part payments**: the voucher closes an invoice's *remaining* balance exactly.
6. **Remainder**: nothing else fits — left unlinked (an advance is not an
   exception).

**Tally ↔ Bank**

1. **Journal vouchers**: exact subset of the month's bank-charge lines
   (bounded knapsack over amounts). Returned-payment charges (`RTN`) are not
   regular charges, so the 590 ECS line stays unbooked while the 80 RTGS + 1 SMS
   lines sum exactly to the journal.
2. **Same amount**, same direction, bank date − voucher date ∈ [−10, +12] days.
3. **One bank line, several vouchers**: subset of 2–4 vouchers.
4. **Small difference** (≤ ₹200, payer/beneficiary charges).

A tie between two equally good candidates is never broken by luck: the voucher
goes to `needs_review` and stays unlinked.

**Duplicates** are removed before matching (same date, party, amount, direction;
the later voucher is flagged). A reference that appears twice would otherwise
link twice.

## 4. Exceptions

One per record, most specific first: `duplicate` (later copy) → `amount_mismatch`
(Tally voucher, only for a one-to-one bank settlement) → `unmatched` (bank line
with no link) → `needs_review`. Unpaid SAP invoices and part payments are not
exceptions.

## 5. MIS

- Revenue / expenses: net (pre-GST) of SAP sales / purchase invoices posted in
  the month.
- Net cash flow: bank credits − debits in the month. Closing balance: last bank
  line of the month.
- Receivables / payables: for every invoice posted by month end, sum the Tally
  vouchers dated on or before month end, split across the invoices a voucher
  settles in proportion to their expected amounts; if that is less than
  `gross − TDS`, the invoice counts at full gross.
- Unreconciled: bank lines up to month end with no link.

## 6. Scaling to 50 clients × 10 lakh transactions a month

Today the code loads a client's rows into memory and uses SQLite. That is right
for one client and one quarter; at 5 crore transactions a month the shape has to
change, but not the logic:

1. **PostgreSQL, partitioned by client and month.** Add `client_id` to every
   table; `PARTITION BY RANGE (txn_date)`. Replace the in-memory dicts with SQL
   joins on the indexes above; `COPY` for load instead of row-by-row upserts.
2. **Keep the pass order and make each pass a set-based query.** Amount pass:
   `JOIN` on `(party_id, direction)` and compare `amount` with `gross − tds`
   computed from four rate expressions; reference pass: `JOIN` on
   `reference_key`; subsets: only within a party block, never across the file.
3. **Bucket before comparing.** Group by `(client_id, party_id, direction)` and
   pre-round amounts to paise, so a pass touches thousands of small blocks instead
   of crores of rows. That is the difference between O(n²) and O(n·block).
4. **Run 50 clients in parallel** — one job per client, no shared state; each job
   writes its own partition. A month's MIS is a materialised view refreshed after
   reconciliation.
5. **Bound the subsets.** Today's knapsack is fine on 90 charge lines; at scale,
   journal matching runs per `(client, month, charge-type)` bucket and the
   combination search is capped at four items.
6. **Audit trail.** `links` keeps `match_type`, `confidence` and `reason`, so a
   reviewer can audit the same rows a year later; the pass that produced a link
   is reproducible because everything is deterministic — no sampling, no
   randomness, no LLM in the record path.
