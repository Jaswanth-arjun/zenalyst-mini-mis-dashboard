"""Idempotent ingestion of the four input files into SQLite.

Every insert is an upsert keyed on the natural key from the source file
(Document No / Voucher No / Txn ID), so running ingestion twice never creates
duplicate rows.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .parsing import money, parse_amount, parse_date, reference_key

INPUT_FILES = (
    "sap_invoices.csv",
    "tally_vouchers.csv",
    "bank_statement.csv",
    "opening_balances.json",
)

OPENING_SCHEMA = """
CREATE TABLE IF NOT EXISTS opening_balance (
    as_of         TEXT PRIMARY KEY,
    tally_balance REAL NOT NULL,
    bank_balance  REAL NOT NULL,
    note          TEXT
);
"""


def _rows(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _party_kind(document_type: str) -> str:
    return "customer" if document_type.strip().lower() == "sales" else "vendor"


def load_parties(conn: sqlite3.Connection, invoices: list[dict]) -> None:
    """SAP is the master: party id, name and whether it is a customer/vendor."""
    master: dict[str, dict] = {}
    for row in invoices:
        party_id = (row.get("Customer/Vendor ID") or "").strip()
        if not party_id:
            continue
        kind = _party_kind(row.get("Document Type", ""))
        entry = master.setdefault(
            party_id, {"name": row.get("Customer/Vendor Name", ""), "kinds": set()}
        )
        entry["kinds"].add(kind)
    for party_id, entry in master.items():
        kinds = entry["kinds"]
        kind = "both" if len(kinds) > 1 else next(iter(kinds))
        conn.execute(
            """
            INSERT INTO parties (party_id, name, kind) VALUES (?, ?, ?)
            ON CONFLICT(party_id) DO UPDATE SET name = excluded.name, kind = excluded.kind
            """,
            (party_id, entry["name"], kind),
        )


def load_invoices(conn: sqlite3.Connection, invoices: list[dict]) -> int:
    for row in invoices:
        reference = (row.get("Reference") or "").strip()
        conn.execute(
            """
            INSERT INTO invoices (document_no, document_type, party_id, party_name,
                                  posting_date, reference, reference_key,
                                  net_amount, gst_amount, gross_amount, due_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document_no) DO UPDATE SET
                document_type = excluded.document_type,
                party_id      = excluded.party_id,
                party_name    = excluded.party_name,
                posting_date  = excluded.posting_date,
                reference     = excluded.reference,
                reference_key = excluded.reference_key,
                net_amount    = excluded.net_amount,
                gst_amount    = excluded.gst_amount,
                gross_amount  = excluded.gross_amount,
                due_date      = excluded.due_date
            """,
            (
                (row["Document No"] or "").strip(),
                (row.get("Document Type") or "").strip(),
                (row.get("Customer/Vendor ID") or "").strip() or None,
                (row.get("Customer/Vendor Name") or "").strip(),
                parse_date(row["Posting Date"]),
                reference,
                reference_key(reference),
                money(parse_amount(row.get("Net Amount"))),
                money(parse_amount(row.get("GST Amount"))),
                money(parse_amount(row.get("Gross Amount"))),
                parse_date(row["Due Date"]) if (row.get("Due Date") or "").strip() else None,
            ),
        )
    return len(invoices)


def load_vouchers(conn: sqlite3.Connection, vouchers: list[dict]) -> int:
    for row in vouchers:
        debit = parse_amount(row.get("Debit"))
        credit = parse_amount(row.get("Credit"))
        amount = debit - credit
        direction = "in" if amount >= 0 else "out"
        conn.execute(
            """
            INSERT INTO vouchers (voucher_no, voucher_type, voucher_date, party_ledger,
                                  narration, debit, credit, amount, direction)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(voucher_no) DO UPDATE SET
                voucher_type = excluded.voucher_type,
                voucher_date = excluded.voucher_date,
                party_ledger = excluded.party_ledger,
                narration    = excluded.narration,
                debit        = excluded.debit,
                credit       = excluded.credit,
                amount       = excluded.amount,
                direction    = excluded.direction
            """,
            (
                (row["Voucher No"] or "").strip(),
                (row.get("Voucher Type") or "").strip(),
                parse_date(row["Date"]),
                (row.get("Party Ledger") or "").strip(),
                (row.get("Narration") or "").strip(),
                money(debit),
                money(credit),
                money(amount),
                direction,
            ),
        )
    return len(vouchers)


def load_bank(conn: sqlite3.Connection, lines: list[dict]) -> int:
    for row in lines:
        debit = parse_amount(row.get("Debit"))
        credit = parse_amount(row.get("Credit"))
        amount = credit - debit
        conn.execute(
            """
            INSERT INTO bank_lines (txn_id, txn_date, value_date, description, ref_cheque,
                                    debit, credit, balance, amount, direction)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(txn_id) DO UPDATE SET
                txn_date    = excluded.txn_date,
                value_date  = excluded.value_date,
                description = excluded.description,
                ref_cheque  = excluded.ref_cheque,
                debit       = excluded.debit,
                credit      = excluded.credit,
                balance     = excluded.balance,
                amount      = excluded.amount,
                direction   = excluded.direction
            """,
            (
                (row["Txn ID"] or "").strip(),
                parse_date(row["Txn Date"]),
                parse_date(row["Value Date"]) if (row.get("Value Date") or "").strip() else None,
                (row.get("Description") or "").strip(),
                (row.get("Ref / Cheque No") or "").strip(),
                money(debit),
                money(credit),
                money(parse_amount(row.get("Balance"))),
                money(amount),
                "in" if amount >= 0 else "out",
            ),
        )
    return len(lines)


def load_opening(conn: sqlite3.Connection, path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    conn.execute("DELETE FROM opening_balance")
    conn.execute(
        "INSERT INTO opening_balance (as_of, tally_balance, bank_balance, note) VALUES (?, ?, ?, ?)",
        (
            payload.get("as_of"),
            float(payload.get("tally_bank_ledger_opening_balance", 0.0)),
            float(payload.get("bank_statement_opening_balance", 0.0)),
            payload.get("note", ""),
        ),
    )
    return payload


def ingest(conn: sqlite3.Connection, input_dir: str | Path) -> dict[str, int]:
    """Load all four files.  Safe to run repeatedly (upserts)."""
    base = Path(input_dir)
    missing = [name for name in INPUT_FILES if not (base / name).exists()]
    if missing:
        raise FileNotFoundError(f"missing input file(s) in {base}: {', '.join(missing)}")

    conn.executescript(OPENING_SCHEMA)
    invoices = _rows(base / "sap_invoices.csv")
    vouchers = _rows(base / "tally_vouchers.csv")
    bank = _rows(base / "bank_statement.csv")

    loaded: dict[str, int] = {}
    with conn:  # one transaction: all-or-nothing
        load_parties(conn, invoices)
        loaded["invoices"] = load_invoices(conn, invoices)
        loaded["vouchers"] = load_vouchers(conn, vouchers)
        loaded["bank_lines"] = load_bank(conn, bank)
        load_opening(conn, base / "opening_balances.json")
    return loaded
