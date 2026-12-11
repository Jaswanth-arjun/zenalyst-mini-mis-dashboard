"""Monthly MIS computation.

Every figure is derived from the database (invoices, links, bank lines) so the
same code works for any month, not just July.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections import Counter, defaultdict
from decimal import Decimal

from .parsing import money
from .reconcile import TDS_RATES, _dec

def month_of(iso_date: str) -> str:
    return iso_date[:7]


def _month_end(month: str) -> dt.date:
    year, mon = int(month[:4]), int(month[5:7])
    if mon == 12:
        return dt.date(year, 12, 31)
    return dt.date(year, mon + 1, 1) - dt.timedelta(days=1)


def _load(conn: sqlite3.Connection):
    invoices = []
    for row in conn.execute("SELECT * FROM invoices"):
        invoices.append({
            "doc": row["document_no"], "type": row["document_type"],
            "party_id": row["party_id"], "party_name": row["party_name"],
            "date": row["posting_date"], "month": month_of(row["posting_date"]),
            "net": _dec(row["net_amount"]), "gross": _dec(row["gross_amount"]),
        })
    vouchers = {row["voucher_no"]: {
        "date": row["voucher_date"], "amount": _dec(row["amount"]).copy_abs(),
        "direction": row["direction"],
    } for row in conn.execute("SELECT * FROM vouchers")}
    bank = [{
        "txn_id": row["txn_id"], "date": row["txn_date"], "month": month_of(row["txn_date"]),
        "credit": _dec(row["credit"]), "debit": _dec(row["debit"]),
        "amount": _dec(row["amount"]).copy_abs(), "balance": _dec(row["balance"]),
    } for row in conn.execute("SELECT * FROM bank_lines ORDER BY txn_date, txn_id")]
    sap_links = list(conn.execute(
        "SELECT left_id, right_id FROM links WHERE left_source='sap' AND right_source='tally'"))
    bank_links = list(conn.execute(
        "SELECT right_id FROM links WHERE left_source='tally' AND right_source='bank'"))
    return invoices, vouchers, bank, sap_links, bank_links


def _tds(invoice: dict, rate: Decimal) -> Decimal:
    return (invoice["net"] * rate).quantize(Decimal("1"))


def _party_rates(invoices: list[dict], vouchers: dict, sap_links) -> dict[str, Decimal]:
    """Learn each party's TDS rate from its single-invoice payments."""
    by_doc = {i["doc"]: i for i in invoices}
    votes: dict[str, Counter] = defaultdict(Counter)
    counts: Counter = Counter()
    for link in sap_links:
        counts[link["right_id"]] += 1
    for link in sap_links:
        if counts[link["right_id"]] != 1:
            continue
        invoice = by_doc.get(link["left_id"])
        voucher = vouchers.get(link["right_id"])
        if not invoice or not voucher or not invoice["party_id"]:
            continue
        for rate in TDS_RATES:
            if (invoice["gross"] - _tds(invoice, rate) - voucher["amount"]).copy_abs() <= Decimal("0.02"):
                votes[invoice["party_id"]][rate] += 1
                break
    return {party: counter.most_common(1)[0][0] for party, counter in votes.items()}


def _allocated_receipts(invoices: list[dict], vouchers: dict, sap_links, rates) -> dict[str, list[tuple[str, Decimal]]]:
    """Split each voucher's amount across the invoices it settles.

    One voucher can pay several invoices; the split is proportional to the
    expected amount of each invoice (gross less TDS).  Returns a map of
    document_no -> [(voucher_date, amount_settled)].
    """
    by_doc = {i["doc"]: i for i in invoices}
    grouped: dict[str, list[str]] = defaultdict(list)
    for link in sap_links:
        grouped[link["right_id"]].append(link["left_id"])

    result: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    for voucher_no, doc_nos in grouped.items():
        voucher = vouchers.get(voucher_no)
        if not voucher:
            continue
        weights = []
        for doc in doc_nos:
            invoice = by_doc[doc]
            rate = rates.get(invoice["party_id"] or "", Decimal("0"))
            weights.append(max(invoice["gross"] - _tds(invoice, rate), Decimal("0.01")))
        total_weight = sum(weights)
        for doc, weight in zip(doc_nos, weights):
            share = (voucher["amount"] * weight / total_weight).quantize(Decimal("0.01"))
            result[doc].append((voucher["date"], share))
    return result


def compute_mis(conn: sqlite3.Connection) -> dict:
    invoices, vouchers, bank, sap_links, bank_links = _load(conn)
    rates = _party_rates(invoices, vouchers, sap_links)
    receipts = _allocated_receipts(invoices, vouchers, sap_links, rates)
    linked_bank = {row["right_id"] for row in bank_links}

    # The bank statement defines the reporting window: a month with no bank
    # lines has no closing balance to report.
    months = sorted({b["month"] for b in bank})
    summary: dict[str, dict] = {}

    for month in months:
        end = _month_end(month)
        revenue = sum((i["net"] for i in invoices
                       if i["month"] == month and i["type"].lower() == "sales"), Decimal("0"))
        expenses = sum((i["net"] for i in invoices
                        if i["month"] == month and i["type"].lower() == "purchase"), Decimal("0"))

        month_bank = [b for b in bank if b["month"] == month]
        cash_in = sum((b["credit"] for b in month_bank), Decimal("0"))
        cash_out = sum((b["debit"] for b in month_bank), Decimal("0"))
        closing = month_bank[-1]["balance"] if month_bank else Decimal("0")

        def outstanding(doc_type: str) -> Decimal:
            total = Decimal("0")
            for invoice in invoices:
                if invoice["type"].lower() != doc_type:
                    continue
                if dt.date.fromisoformat(invoice["date"]) > end:
                    continue
                rate = rates.get(invoice["party_id"] or "", Decimal("0"))
                expected = invoice["gross"] - _tds(invoice, rate)
                paid = sum((amount for when, amount in receipts.get(invoice["doc"], [])
                            if dt.date.fromisoformat(when) <= end), Decimal("0"))
                if paid < expected - Decimal("0.01"):
                    total += invoice["gross"]
            return total

        vendor_totals: dict[str, Decimal] = defaultdict(Decimal)
        for invoice in invoices:
            if invoice["month"] == month and invoice["type"].lower() == "purchase":
                vendor_totals[invoice["party_name"]] += invoice["net"]
        top5 = sorted(vendor_totals.items(), key=lambda item: (-item[1], item[0]))[:5]

        unreconciled = [b for b in bank
                        if dt.date.fromisoformat(b["date"]) <= end and b["txn_id"] not in linked_bank]

        summary[month] = {
            "revenue": money(revenue),
            "expenses": money(expenses),
            "net_cash_flow": money(cash_in - cash_out),
            "closing_bank_balance": money(closing),
            "receivables_outstanding": money(outstanding("sales")),
            "payables_outstanding": money(outstanding("purchase")),
            "top_5_vendors": [{"vendor": name, "net_amount": money(amount)} for name, amount in top5],
            "unreconciled_count": len(unreconciled),
            "unreconciled_amount": money(sum((b["amount"] for b in unreconciled), Decimal("0"))),
        }
    return summary
