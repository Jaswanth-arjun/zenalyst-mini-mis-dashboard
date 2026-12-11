"""SQLite schema and connection helpers.

The schema is normalised: parties, invoices, vouchers, bank_lines, links and
exceptions.  Every table has a natural primary key taken from the source data,
which is what makes ingestion idempotent.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- One row per SAP customer / vendor.
CREATE TABLE IF NOT EXISTS parties (
    party_id       TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    kind           TEXT NOT NULL              -- 'customer' | 'vendor' | 'both'
);

-- SAP invoices (both sales and purchase).
CREATE TABLE IF NOT EXISTS invoices (
    document_no    TEXT PRIMARY KEY,
    document_type  TEXT NOT NULL,             -- 'Sales' | 'Purchase'
    party_id       TEXT REFERENCES parties(party_id),
    party_name     TEXT NOT NULL,
    posting_date   TEXT NOT NULL,             -- ISO YYYY-MM-DD
    reference      TEXT,
    reference_key  TEXT,
    net_amount     REAL NOT NULL,
    gst_amount     REAL NOT NULL,
    gross_amount   REAL NOT NULL,
    due_date       TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoices_posting ON invoices(posting_date);
CREATE INDEX IF NOT EXISTS idx_invoices_ref     ON invoices(reference_key);
CREATE INDEX IF NOT EXISTS idx_invoices_party   ON invoices(party_id);

-- Tally vouchers (the current-account bank book).
CREATE TABLE IF NOT EXISTS vouchers (
    voucher_no     TEXT PRIMARY KEY,
    voucher_type   TEXT NOT NULL,             -- Receipt | Payment | Journal
    voucher_date   TEXT NOT NULL,             -- ISO
    party_ledger   TEXT,
    party_id       TEXT REFERENCES parties(party_id),
    narration      TEXT,
    debit          REAL NOT NULL,             -- money in
    credit         REAL NOT NULL,             -- money out
    amount         REAL NOT NULL,             -- debit - credit, signed
    direction      TEXT NOT NULL CHECK (direction IN ('in', 'out'))
);
CREATE INDEX IF NOT EXISTS idx_vouchers_date  ON vouchers(voucher_date);
CREATE INDEX IF NOT EXISTS idx_vouchers_party ON vouchers(party_id);

-- Bank statement lines.
CREATE TABLE IF NOT EXISTS bank_lines (
    txn_id         TEXT PRIMARY KEY,
    txn_date       TEXT NOT NULL,             -- ISO
    value_date     TEXT,
    description    TEXT,
    ref_cheque     TEXT,
    debit          REAL NOT NULL,
    credit         REAL NOT NULL,
    balance        REAL,
    amount         REAL NOT NULL,             -- credit - debit, signed
    direction      TEXT NOT NULL CHECK (direction IN ('in', 'out'))
);
CREATE INDEX IF NOT EXISTS idx_bank_date ON bank_lines(txn_date);

-- Reconciliation links: sap<->tally or tally<->bank, never sap<->bank.
CREATE TABLE IF NOT EXISTS links (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    match_group    TEXT NOT NULL,
    left_source    TEXT NOT NULL,
    left_id        TEXT NOT NULL,
    right_source   TEXT NOT NULL,
    right_id       TEXT NOT NULL,
    match_type     TEXT NOT NULL,             -- exact | fuzzy
    confidence     REAL NOT NULL,
    reason         TEXT NOT NULL,
    UNIQUE (left_source, left_id, right_source, right_id)
);
CREATE INDEX IF NOT EXISTS idx_links_left  ON links(left_source, left_id);
CREATE INDEX IF NOT EXISTS idx_links_right ON links(right_source, right_id);

-- At most one exception per record.
CREATE TABLE IF NOT EXISTS exceptions (
    source         TEXT NOT NULL,             -- sap | tally | bank
    record_id      TEXT NOT NULL,
    exception_type TEXT NOT NULL,             -- unmatched | duplicate | amount_mismatch | needs_review
    note           TEXT NOT NULL,
    PRIMARY KEY (source, record_id)
);

-- Party ledger names learned from reference matches (SAP name <-> Tally ledger).
CREATE TABLE IF NOT EXISTS party_aliases (
    alias          TEXT PRIMARY KEY,
    party_id       TEXT NOT NULL REFERENCES parties(party_id)
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def reset_derived(conn: sqlite3.Connection) -> None:
    """Links, exceptions and learned aliases are recomputed on every run."""
    conn.execute("DELETE FROM links")
    conn.execute("DELETE FROM exceptions")
    conn.execute("DELETE FROM party_aliases")
    conn.commit()
