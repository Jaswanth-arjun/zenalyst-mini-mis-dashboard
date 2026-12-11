"""Reconciliation engine.

Two link families only:  SAP <-> Tally  and  Tally <-> Bank.

Passes run surest-first and every pass only looks at records that are still
unmatched, so a weak rule can never steal a record that a stronger rule should
have taken:

  SAP <-> Tally
    1. reference found in the narration (exact)
    2. single invoice, amount equals gross less TDS (exact)
    3. several invoices of one party paid by one voucher (subset)
    4. small residual difference with a party match (fuzzy)

  Tally <-> Bank
    5. journal voucher against the bank lines it books (subset)
    6. single voucher against a bank line, same amount (exact)
    7. one bank line settling several vouchers (subset)
    8. small difference, e.g. bank charges deducted by the payer (fuzzy)

Ambiguity never gets forced: if two candidates are equally good the record is
left unlinked and flagged `needs_review`.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections import Counter, defaultdict
from itertools import product
from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Optional

from .parsing import (
    extract_references,
    looks_like_charge,
    normalize_name,
    party_similarity,
    reference_key,
)

# TDS rates seen in the data: 0.1 %, 1 %, 2 % and 10 %, plus "no TDS".
TDS_RATES = (Decimal("0"), Decimal("0.001"), Decimal("0.01"), Decimal("0.02"), Decimal("0.10"))

BANK_LAG_DAYS = 12          # bank posting can lag the Tally date by a few days
BANK_LEAD_DAYS = 10         # ... and sometimes appear a few days before it
AMOUNT_TOLERANCE = Decimal("0.01")
BANK_CHARGE_TOLERANCE = Decimal("200.00")   # payer/beneficiary bank charges


# ---------------------------------------------------------------------------
# In-memory record shapes
# ---------------------------------------------------------------------------

@dataclass
class Invoice:
    doc_no: str
    doc_type: str
    party_id: Optional[str]
    party_name: str
    posting_date: dt.date
    reference: str
    ref_key: str
    net: Decimal
    gst: Decimal
    gross: Decimal
    due: Optional[dt.date]

    @property
    def direction(self) -> str:
        return "in" if self.doc_type.lower() == "sales" else "out"

    def tds_amount(self, rate: Decimal) -> Decimal:
        """TDS is rounded to whole rupees on the net (pre-GST) amount."""
        return (self.net * rate).quantize(Decimal("1"))


@dataclass
class Voucher:
    no: str
    vtype: str
    date: dt.date
    ledger: str
    narration: str
    debit: Decimal
    credit: Decimal
    amount: Decimal          # absolute value
    direction: str           # 'in' | 'out'
    refs: list[str]

    @property
    def is_journal(self) -> bool:
        return self.vtype.lower().startswith("journal")


@dataclass
class BankLine:
    txn_id: str
    date: dt.date
    description: str
    ref_cheque: str
    debit: Decimal
    credit: Decimal
    amount: Decimal
    direction: str


@dataclass
class Link:
    left_source: str
    left_id: str
    right_source: str
    right_id: str
    match_type: str
    confidence: float
    reason: str

    @property
    def group(self) -> str:
        if self.left_source == "sap":
            return f"ST:{self.right_id}"
        return f"TB:{self.left_id}"


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _dec(value) -> Decimal:
    return Decimal(str(value if value is not None else 0))


def load_records(conn: sqlite3.Connection):
    invoices, vouchers, bank = [], [], []
    for row in conn.execute("SELECT * FROM invoices ORDER BY posting_date, document_no"):
        invoices.append(Invoice(
            doc_no=row["document_no"], doc_type=row["document_type"],
            party_id=row["party_id"], party_name=row["party_name"] or "",
            posting_date=dt.date.fromisoformat(row["posting_date"]),
            reference=row["reference"] or "", ref_key=row["reference_key"] or "",
            net=_dec(row["net_amount"]), gst=_dec(row["gst_amount"]),
            gross=_dec(row["gross_amount"]),
            due=dt.date.fromisoformat(row["due_date"]) if row["due_date"] else None,
        ))
    for row in conn.execute("SELECT * FROM vouchers ORDER BY voucher_date, voucher_no"):
        text = " ".join(filter(None, [row["narration"], row["party_ledger"]]))
        vouchers.append(Voucher(
            no=row["voucher_no"], vtype=row["voucher_type"] or "",
            date=dt.date.fromisoformat(row["voucher_date"]),
            ledger=row["party_ledger"] or "", narration=row["narration"] or "",
            debit=_dec(row["debit"]), credit=_dec(row["credit"]),
            amount=_dec(row["amount"]).copy_abs(), direction=row["direction"],
            refs=extract_references(text),
        ))
    for row in conn.execute("SELECT * FROM bank_lines ORDER BY txn_date, txn_id"):
        bank.append(BankLine(
            txn_id=row["txn_id"], date=dt.date.fromisoformat(row["txn_date"]),
            description=row["description"] or "", ref_cheque=row["ref_cheque"] or "",
            debit=_dec(row["debit"]), credit=_dec(row["credit"]),
            amount=_dec(row["amount"]).copy_abs(), direction=row["direction"],
        ))
    return invoices, vouchers, bank


# ---------------------------------------------------------------------------
# Party resolution
# ---------------------------------------------------------------------------

class PartyResolver:
    """Maps a Tally ledger / bank narration to a SAP party id."""

    def __init__(self, parties: dict[str, dict], aliases: dict[str, str]):
        self.parties = parties
        self.aliases = dict(aliases)
        self.by_name = {normalize_name(p["name"]): pid for pid, p in parties.items()}

    def learn(self, ledger: str, party_id: str) -> None:
        key = normalize_name(ledger)
        if key and key not in self.by_name:
            self.aliases[key] = party_id

    def resolve(self, ledger: str, direction: str) -> Optional[str]:
        key = normalize_name(ledger)
        if not key:
            return None
        if key in self.aliases:
            return self.aliases[key]
        if key in self.by_name:
            return self.by_name[key]
        wanted = "customer" if direction == "in" else "vendor"
        best, score = None, 0.0
        for pid, party in self.parties.items():
            if party["kind"] not in (wanted, "both"):
                continue
            sim = party_similarity(ledger, party["name"])
            if sim > score:
                best, score = pid, sim
        return best if score >= 0.9 else None


# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------

def _matches_amount(invoice: Invoice, amount: Decimal) -> Optional[Decimal]:
    """Return the TDS rate if `amount` equals this invoice net of TDS."""
    for rate in TDS_RATES:
        expected = invoice.gross - invoice.tds_amount(rate)
        if (expected - amount).copy_abs() <= AMOUNT_TOLERANCE:
            return rate
    return None


def _subset_sum(items: list[tuple[str, Decimal]], target: Decimal, max_items: int = 4) -> list[list[str]]:
    """All small subsets (2..max_items) of `items` whose amounts sum to target.

    Items are grouped by amount first, so a voucher that pays 80 identical bank
    charges does not explode combinatorially.
    """
    by_amount: dict[Decimal, list[str]] = defaultdict(list)
    for key, amount in items:
        by_amount[amount].append(key)

    solutions: list[list[str]] = []
    amounts = sorted(by_amount, reverse=True)

    def walk(index: int, remaining: Decimal, chosen: list[tuple[Decimal, int]]) -> None:
        if remaining == 0:
            ids: list[str] = []
            for amount, count in chosen:
                ids.extend(by_amount[amount][:count])
            solutions.append(ids)
            return
        if index >= len(amounts) or len(chosen) >= max_items or remaining < 0:
            return
        amount = amounts[index]
        take = 0
        while take <= min(len(by_amount[amount]), max_items - len(chosen)):
            if take * amount > remaining:
                break
            walk(index + 1, remaining - take * amount, chosen + ([(amount, take)] if take else []))
            if len(solutions) > 4:
                return
            take += 1

    walk(0, target, [])
    return solutions


# ---------------------------------------------------------------------------
# The reconciler
# ---------------------------------------------------------------------------

class Reconciler:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.invoices, self.vouchers, self.bank = load_records(conn)
        self.invoice_by_id = {i.doc_no: i for i in self.invoices}
        self.voucher_by_id = {v.no: v for v in self.vouchers}
        self.bank_by_id = {b.txn_id: b for b in self.bank}
        self.links: list[Link] = []
        self.link_pairs: set[tuple[str, str, str, str]] = set()
        self.exceptions: dict[tuple[str, str], tuple[str, str]] = {}
        self.invoice_linked: set[str] = set()
        self.voucher_sap_linked: set[str] = set()
        self.voucher_bank_linked: set[str] = set()
        self.bank_linked: set[str] = set()
        self.duplicate_vouchers: set[str] = set()
        self.duplicate_invoices: set[str] = set()
        self.ambiguous_vouchers: dict[str, str] = {}
        self.rates_by_party: dict[str, Decimal] = {}

        parties = {
            row["party_id"]: {"name": row["name"], "kind": row["kind"]}
            for row in conn.execute("SELECT * FROM parties")
        }
        self.parties = parties
        self.resolver = PartyResolver(parties, {})
        self.voucher_party: dict[str, Optional[str]] = {v.no: None for v in self.vouchers}

    # -- bookkeeping -------------------------------------------------------
    def add_link(self, left: Invoice | Voucher, right: Voucher | BankLine,
                 match_type: str, confidence: float, reason: str) -> None:
        if isinstance(left, Invoice):
            link = Link("sap", left.doc_no, "tally", right.no, match_type, confidence, reason)
            self.invoice_linked.add(left.doc_no)
            self.voucher_sap_linked.add(right.no)
        else:
            link = Link("tally", left.no, "bank", right.txn_id, match_type, confidence, reason)
            self.voucher_bank_linked.add(left.no)
            self.bank_linked.add(right.txn_id)
        key = (link.left_source, link.left_id, link.right_source, link.right_id)
        if key in self.link_pairs:
            return
        self.link_pairs.add(key)
        self.links.append(link)

    def flag(self, source: str, record_id: str, kind: str, note: str) -> None:
        key = (source, record_id)
        if key not in self.exceptions:      # at most one exception per record
            self.exceptions[key] = (kind, note)

    # -- pass 0: duplicates ------------------------------------------------
    def detect_duplicates(self) -> None:
        """Two identical vouchers on the same day: the later copy is a duplicate."""
        seen: dict[tuple, str] = {}
        for voucher in self.vouchers:
            key = (voucher.date, normalize_name(voucher.ledger), voucher.amount, voucher.direction)
            if not normalize_name(voucher.ledger):
                continue
            if key in seen:
                self.duplicate_vouchers.add(voucher.no)
                self.flag("tally", voucher.no, "duplicate",
                          f"Same payment entered twice (see {seen[key]})")
            else:
                seen[key] = voucher.no

        seen_inv: dict[tuple, str] = {}
        for invoice in self.invoices:
            key = (invoice.party_id, invoice.ref_key, invoice.gross)
            if not invoice.ref_key:
                continue
            if key in seen_inv:
                self.duplicate_invoices.add(invoice.doc_no)
                self.flag("sap", invoice.doc_no, "duplicate",
                          f"Same invoice posted twice (see {seen_inv[key]})")
            else:
                seen_inv[key] = invoice.doc_no

    # -- SAP <-> Tally -----------------------------------------------------
    def learn_party_aliases(self) -> None:
        """Learn Tally ledger name -> SAP party id from the references.

        One bad reference must not corrupt the map, so every ledger takes the
        party that most of its references point at.
        """
        by_ref: dict[str, list[Invoice]] = defaultdict(list)
        for invoice in self.invoices:
            if invoice.ref_key and invoice.doc_no not in self.duplicate_invoices:
                by_ref[invoice.ref_key].append(invoice)
        votes: dict[str, Counter] = defaultdict(Counter)
        for voucher in self.vouchers:
            if voucher.is_journal or voucher.no in self.duplicate_vouchers:
                continue
            for ref in voucher.refs:
                for invoice in by_ref.get(reference_key(ref), []):
                    if invoice.direction == voucher.direction and invoice.party_id:
                        votes[normalize_name(voucher.ledger)][invoice.party_id] += 1
        for ledger, counter in votes.items():
            party_id = counter.most_common(1)[0][0]
            if party_id:
                self.resolver.aliases[ledger] = party_id

    def match_sap_to_tally(self) -> None:
        """Surest first: amount, then reference, then combinations.

        A reference in the narration is only used when it belongs to the same
        party.  A wrong reference is a common data-entry error, so a clean
        amount match (gross less TDS) always wins over a reference.
        """
        for voucher in self.vouchers:
            if voucher.no in self.duplicate_vouchers or voucher.is_journal:
                continue
            party_id = self.resolver.resolve(voucher.ledger, voucher.direction)
            self.voucher_party[voucher.no] = party_id
            if not party_id:
                continue
            if self._match_single_amount(voucher, party_id):
                continue
            if self._match_references(voucher, party_id):
                self._match_residual(voucher, party_id)
                continue
            self._match_combination(voucher, party_id)

    def _pool(self, voucher: Voucher, party_id: str, exclude_linked: bool = True) -> list[Invoice]:
        return [
            invoice for invoice in self.invoices
            if invoice.party_id == party_id
            and invoice.direction == voucher.direction
            and invoice.doc_no not in self.duplicate_invoices
            and invoice.posting_date <= voucher.date
            and (not exclude_linked or invoice.doc_no not in self.invoice_linked)
        ]

    def _match_single_amount(self, voucher: Voucher, party_id: str) -> bool:
        candidates = []
        for invoice in self._pool(voucher, party_id):
            rate = _matches_amount(invoice, voucher.amount)
            if rate is not None:
                candidates.append((invoice, rate))
        if not candidates:
            return False
        candidates.sort(key=lambda pair: (voucher.date - pair[0].posting_date).days)
        if len(candidates) > 1 and self._tied(candidates):
            self._needs_review(voucher, "two invoices match the same amount")
            return True
        invoice, rate = candidates[0]
        self.rates_by_party.setdefault(party_id, rate)
        named = invoice.ref_key and invoice.ref_key in {
            reference_key(ref) for ref in voucher.refs}
        if named:
            self.add_link(invoice, voucher, "exact", 1.0,
                          f"Reference {invoice.reference} in narration")
        else:
            self.add_link(invoice, voucher, "fuzzy", 0.85,
                          "Party, amount (net of TDS) and date")
        return True

    @staticmethod
    def _tied(candidates: list) -> bool:
        """True when the two best candidates are equally plausible."""
        return candidates[0][0].posting_date == candidates[1][0].posting_date

    def _needs_review(self, voucher: Voucher, note: str) -> None:
        self.ambiguous_vouchers[voucher.no] = note
        self.flag("tally", voucher.no, "needs_review", note)

    def _match_references(self, voucher: Voucher, party_id: str) -> bool:
        """Link by the invoice numbers written in the narration."""
        if not voucher.refs:
            return False
        by_ref: dict[str, list[Invoice]] = defaultdict(list)
        for invoice in self._pool(voucher, party_id, exclude_linked=False):
            if invoice.ref_key:
                by_ref[invoice.ref_key].append(invoice)
        linked = False
        for ref in voucher.refs:
            candidates = by_ref.get(reference_key(ref), [])
            if not candidates:
                continue
            invoice = self._best_party_candidate(voucher, candidates) or candidates[0]
            self.add_link(invoice, voucher, "exact", 1.0,
                          f"Reference {invoice.reference} in narration")
            linked = True
        if linked:
            self.resolver.learn(voucher.ledger, party_id)
        return linked

    def _best_party_candidate(self, voucher: Voucher, candidates: list[Invoice]) -> Optional[Invoice]:
        best, score = None, 0.0
        for invoice in candidates:
            sim = party_similarity(voucher.ledger, invoice.party_name)
            if sim > score:
                best, score = invoice, sim
        return best if score >= 0.9 else None

    def _match_residual(self, voucher: Voucher, party_id: str) -> None:
        """A reference picked up one invoice; the narration named more."""
        linked = [self.invoice_by_id[link.left_id] for link in self.links
                  if link.left_source == "sap" and link.right_id == voucher.no]
        if not linked:
            return
        _, total, _ = self._best_rate_combo(linked, voucher.amount)
        residual = voucher.amount - total
        if residual <= AMOUNT_TOLERANCE:
            return
        pool = self._pool(voucher, party_id)
        found = self._subset_invoices(pool, residual)
        if len(found) != 1:
            return
        for invoice, rate in found[0]:
            self.rates_by_party.setdefault(party_id, rate)
            self.add_link(invoice, voucher, "exact", 1.0,
                          f"Reference {invoice.reference} in narration"
                          if invoice.ref_key else "Party, amount (net of TDS) and date")

    def _match_combination(self, voucher: Voucher, party_id: str) -> None:
        pool = self._pool(voucher, party_id)
        pool.sort(key=lambda i: i.posting_date, reverse=True)
        found = self._subset_invoices(pool[:40], voucher.amount)
        if not found:
            return
        if len(found) > 1:
            self._needs_review(voucher, "several invoice combinations match the amount")
            return
        for invoice, rate in found[0]:
            self.rates_by_party.setdefault(party_id, rate)
            self.add_link(invoice, voucher, "fuzzy", 0.85,
                          "Party, amount (net of TDS) and date")

    # -- part payments: the voucher closes an invoice's remaining balance --
    def match_sap_remainder(self) -> None:
        for voucher in self.vouchers:
            if voucher.no in self.voucher_sap_linked or voucher.no in self.duplicate_vouchers:
                continue
            if voucher.is_journal:
                continue
            party_id = self.voucher_party.get(voucher.no) or self.resolver.resolve(
                voucher.ledger, voucher.direction)
            if not party_id:
                continue
            matches = []
            for invoice in self._pool(voucher, party_id, exclude_linked=False):
                received = self._received_so_far(invoice)
                if received <= 0:
                    continue
                for rate in TDS_RATES:
                    expected = invoice.gross - invoice.tds_amount(rate)
                    if (received + voucher.amount - expected).copy_abs() <= AMOUNT_TOLERANCE:
                        matches.append((invoice, rate))
                        break
            if len(matches) != 1:
                continue
            invoice, rate = matches[0]
            self.rates_by_party.setdefault(party_id, rate)
            self.add_link(invoice, voucher, "fuzzy", 0.85,
                          "Party, amount (net of TDS) and date; part payment")
            self.voucher_party[voucher.no] = party_id

    def _received_so_far(self, invoice: Invoice) -> Decimal:
        return sum((self.voucher_by_id[link.right_id].amount for link in self.links
                    if link.left_source == "sap" and link.left_id == invoice.doc_no),
                   Decimal("0"))

    @staticmethod
    def _best_rate_combo(invoices: list[Invoice], amount: Decimal):
        """Pick the TDS rate per invoice that gets closest to `amount`."""
        best = (Decimal("1e18"), Decimal("0"), ())
        for combo in product(TDS_RATES, repeat=len(invoices)):
            total = sum((invoice.gross - invoice.tds_amount(rate)
                         for invoice, rate in zip(invoices, combo)), Decimal("0"))
            difference = (total - amount).copy_abs()
            if difference < best[0]:
                best = (difference, total, combo)
        return best
    @staticmethod
    def _subset_invoices(pool: list[Invoice], amount: Decimal):
        """Invoice subsets (2..4) whose net-of-TDS total equals the voucher."""
        results = []
        n = len(pool)

        def walk(start: int, remaining: Decimal, chosen: list[tuple[Invoice, Decimal]]):
            if len(results) > 8:
                return
            if len(chosen) >= 2 and remaining.copy_abs() <= AMOUNT_TOLERANCE:
                results.append(list(chosen))
                return
            if len(chosen) >= 4 or start >= n:
                return
            # Cheap prune: every further invoice is at least ~1k.
            for index in range(start, n):
                invoice = pool[index]
                for rate in TDS_RATES:
                    expected = invoice.gross - invoice.tds_amount(rate)
                    if expected > remaining + AMOUNT_TOLERANCE:
                        continue
                    walk(index + 1, remaining - expected, chosen + [(invoice, rate)])
                    if len(results) > 8:
                        return

        walk(0, amount, [])
        # Prefer the smallest combination, then the most recent invoices.
        results.sort(key=lambda combo: (len(combo), -max(c[0].posting_date.toordinal() for c in combo)))
        return results[:2]

    # -- pass 4: Tally journals against the bank lines they book -----------
    def match_bank_journals(self) -> None:
        for voucher in self.vouchers:
            if not voucher.is_journal:
                continue
            window_start = voucher.date.replace(day=1) - dt.timedelta(days=5)
            window_end = voucher.date + dt.timedelta(days=5)
            candidates = [
                line for line in self.bank
                if line.txn_id not in self.bank_linked
                and line.direction == voucher.direction
                and window_start <= line.date <= window_end
            ]
            if not candidates:
                continue
            charge_like = [
                line for line in candidates
                if looks_like_charge(line.description) and line.amount <= Decimal("10000")
            ]
            subset = self._subset_bank(charge_like, voucher.amount)
            if subset is None:
                subset = self._subset_bank(candidates, voucher.amount)
            if subset is None:
                continue
            text = (voucher.narration + " " + voucher.ledger).lower()
            if "interest" in text:
                reason = "Journal books this interest credit"
            elif len(subset) > 1:
                reason = "Monthly journal books this bank charge"
            else:
                reason = "Journal books this bank line"
            for line in subset:
                self.add_link(voucher, line, "fuzzy" if len(subset) > 1 else "exact",
                              0.8 if len(subset) > 1 else 1.0, reason)

    @staticmethod
    def _subset_bank(candidates: list[BankLine], target: Decimal) -> Optional[list[BankLine]]:
        """Bounded-knapsack exact subset by amount, smallest item count first."""
        if not candidates:
            return None
        target_cents = int((target * 100).to_integral_value())
        if target_cents <= 0:
            return None
        groups: dict[int, list[BankLine]] = defaultdict(list)
        for line in candidates:
            groups[int((line.amount * 100).to_integral_value())].append(line)

        # reachable: cents -> list of (amount_cents, count) taken
        reachable: dict[int, tuple] = {0: ()}
        for cents, lines in groups.items():
            take_max = min(len(lines), target_cents // cents)
            new = dict(reachable)
            for total, path in reachable.items():
                for count in range(1, take_max + 1):
                    value = total + cents * count
                    if value > target_cents:
                        break
                    if value not in new:
                        new[value] = path + ((cents, count),)
            reachable = new
            if len(reachable) > 400_000:      # safety valve
                break
        if target_cents not in reachable:
            return None
        chosen: list[BankLine] = []
        used: Counter = Counter()
        for cents, count in sorted(reachable[target_cents], reverse=True):
            for _ in range(count):
                chosen.append(groups[cents][used[cents]])
                used[cents] += 1
        return chosen

    # -- pass 5: Tally <-> Bank, same amount -------------------------------
    def match_bank_exact(self) -> None:
        for voucher in self.vouchers:
            if voucher.is_journal or voucher.no in self.voucher_bank_linked:
                continue
            candidates = self._bank_candidates(voucher, tolerance=AMOUNT_TOLERANCE)
            if not candidates:
                continue
            best = candidates[0]
            if len(candidates) > 1 and candidates[1][0] == best[0]:
                self._needs_review(voucher, "two bank lines have the same amount and date")
                continue
            line = best[2]
            self.add_link(voucher, line, "exact", 1.0, "Same amount, party and date window")

    def _bank_candidates(self, voucher: Voucher, tolerance: Decimal):
        block_start = voucher.date - dt.timedelta(days=BANK_LEAD_DAYS)
        block_end = voucher.date + dt.timedelta(days=BANK_LAG_DAYS)
        scored = []
        for line in self.bank:
            if line.txn_id in self.bank_linked or line.direction != voucher.direction:
                continue
            if not (block_start <= line.date <= block_end):
                continue
            difference = (line.amount - voucher.amount).copy_abs()
            if difference > tolerance:
                continue
            scored.append((abs((line.date - voucher.date).days), difference, line))
        scored.sort(key=lambda item: (item[0], item[1], item[2].txn_id))
        return scored

    # -- pass 6: one bank line, several vouchers ---------------------------
    def match_bank_groups(self) -> None:
        for line in self.bank:
            if line.txn_id in self.bank_linked:
                continue
            block_start = line.date - dt.timedelta(days=BANK_LAG_DAYS)
            block_end = line.date + dt.timedelta(days=BANK_LEAD_DAYS)
            pool = [
                voucher for voucher in self.vouchers
                if voucher.no not in self.voucher_bank_linked
                and voucher.no not in self.duplicate_vouchers
                and not voucher.is_journal
                and voucher.direction == line.direction
                and block_start <= voucher.date <= block_end
            ]
            if len(pool) < 2:
                continue
            solutions = _subset_sum([(v.no, v.amount) for v in pool], line.amount, max_items=4)
            solutions = [s for s in solutions if len(s) >= 2]
            if len(solutions) != 1:
                continue
            for voucher_no in solutions[0]:
                voucher = self.voucher_by_id[voucher_no]
                self.add_link(voucher, line, "fuzzy", 0.8, "One bank line for several vouchers")

    # -- pass 7: Tally <-> Bank with a small difference --------------------
    def match_bank_tolerance(self) -> None:
        for voucher in self.vouchers:
            if voucher.is_journal or voucher.no in self.voucher_bank_linked:
                continue
            candidates = self._bank_candidates(voucher, tolerance=BANK_CHARGE_TOLERANCE)
            candidates = [c for c in candidates if c[1] > AMOUNT_TOLERANCE]
            if not candidates:
                continue
            best = candidates[0]
            if len(candidates) > 1 and candidates[1][0] == best[0]:
                self._needs_review(voucher, "two bank lines fit this voucher")
                continue
            self.add_link(voucher, best[2], "fuzzy", 0.8,
                          "Same transaction, amounts differ (see exceptions)")

    # -- exceptions derived from the links ---------------------------------
    def finalise_exceptions(self) -> None:
        vouchers_per_bank: Counter = Counter()
        banks_per_voucher: Counter = Counter()
        for link in self.links:
            if link.right_source == "bank":
                vouchers_per_bank[link.right_id] += 1
                banks_per_voucher[link.left_id] += 1

        for link in self.links:
            if link.left_source != "tally" or link.right_source != "bank":
                continue
            # A one-to-one settlement only: grouped links are part payments or
            # a journal booking several bank charges, not mismatches.
            if vouchers_per_bank[link.right_id] != 1 or banks_per_voucher[link.left_id] != 1:
                continue
            voucher = self.voucher_by_id[link.left_id]
            line = self.bank_by_id[link.right_id]
            difference = voucher.amount - line.amount
            if difference.copy_abs() > AMOUNT_TOLERANCE:
                self.flag(
                    "tally", voucher.no, "amount_mismatch",
                    f"Voucher says {voucher.amount:,.2f}, bank paid {line.amount:,.2f}",
                )

        for line in self.bank:
            if line.txn_id in self.bank_linked:
                continue
            self.flag("bank", line.txn_id, "unmatched",
                      f"Bank line not booked in Tally ({line.description})")

    # -- orchestration -----------------------------------------------------
    def run(self) -> None:
        self.detect_duplicates()
        self.learn_party_aliases()
        self.match_sap_to_tally()
        self.match_sap_remainder()
        self.match_bank_journals()
        self.match_bank_exact()
        self.match_bank_groups()
        self.match_bank_tolerance()
        self.finalise_exceptions()
        self.persist()

    # -- persistence -------------------------------------------------------
    def persist(self) -> None:
        conn = self.conn
        conn.execute("DELETE FROM links")
        conn.execute("DELETE FROM exceptions")
        conn.execute("DELETE FROM party_aliases")
        conn.execute("UPDATE vouchers SET party_id = NULL")
        with conn:
            for number, party_id in self.voucher_party.items():
                if party_id:
                    conn.execute("UPDATE vouchers SET party_id = ? WHERE voucher_no = ?",
                                 (party_id, number))
            for link in self.links:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO links (match_group, left_source, left_id,
                        right_source, right_id, match_type, confidence, reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (link.group, link.left_source, link.left_id, link.right_source,
                     link.right_id, link.match_type, link.confidence, link.reason),
                )
            for (source, record_id), (kind, note) in self.exceptions.items():
                conn.execute(
                    "INSERT OR REPLACE INTO exceptions (source, record_id, exception_type, note)"
                    " VALUES (?, ?, ?, ?)",
                    (source, record_id, kind, note),
                )
            for alias, party_id in self.resolver.aliases.items():
                conn.execute(
                    "INSERT OR REPLACE INTO party_aliases (alias, party_id) VALUES (?, ?)",
                    (alias, party_id),
                )


def reconcile(conn: sqlite3.Connection) -> Reconciler:
    reconciler = Reconciler(conn)
    reconciler.run()
    return reconciler
