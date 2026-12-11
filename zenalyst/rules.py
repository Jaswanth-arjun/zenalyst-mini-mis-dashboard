"""Bonus: plain-English rules -> standard records.

The rules file is read **once**.  If an LLM key is available the rules are
compiled into a structured JSON specification (party categories, category
keywords, flag thresholds).  The specification is then applied with plain
deterministic Python to every row - the LLM never sees a row.

Without a key the built-in specification is used, so the engine always runs.

Environment:
    OPENAI_API_KEY           API key for the one compile call
    ZENALYST_LLM_MODEL       model name (default: gpt-4o-mini)
    ZENALYST_LLM_BASE_URL    OpenAI-compatible base URL
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Optional

from .parsing import extract_references, normalize_name, party_similarity, reference_key

# ---------------------------------------------------------------------------
# Default specification (the sample rules file, encoded)
# ---------------------------------------------------------------------------

SPEC_VERSION = "spec-v3"

DEFAULT_SPEC = {
    "categories": {
        "Equipment hire": ["earthmover", "crane", "hoist", "transit mixer", "scaffolding",
                           "equipment hire"],
        "Subcontract": ["contractor", "labour", "shuttering", "bar bending", "fabrication",
                        "earthwork", "earth works", "painting"],
        "Professional fees": ["consultant", "architect", "surveyor", "security", "testing lab"],
        "Logistics": ["roadline", "road line", "transport", "diesel", "fuel", "logistics"],
        "Materials": ["cement", "steel", "sand", "aggregate", "concrete", "rmc", "brick",
                      "block", "hardware", "electrical", "cable", "plumbing", "paint",
                      "tile", "sanitary", "glass", "aluminium", "timber", "granite",
                      "waterproof"],
    },
    "non_party_categories": {
        # Charges first: 'ECS RTN CHGS INCL GST' is a bank charge, not a tax.
        "Bank charges": ["bank charge", "charges", "chgs"],
        "Payroll": ["salar", "payroll", "wages"],
        "Statutory": ["gst", "tds", "pf", "esi", "statutory"],
        "Finance cost": ["loan", "emi", "finance cost", "interest paid"],
        "Interest income": ["interest"],
        "Rent": ["rent"],
    },
    "party_categories": {},
    "sales_category": "Revenue",
    "collections_category": "Collections",
    "high_value_threshold": 1000000,
    "flag_names": {"high_value": "high_value", "no_reference": "no_reference",
                   "cheque": "cheque"},
    "amount_source": {"sap": "gross", "tally": "voucher", "bank": "line"},
}


def _classify_by_keywords(text: str, mapping: dict[str, list[str]]) -> Optional[str]:
    haystack = (text or "").lower()
    for category, keywords in mapping.items():
        for keyword in keywords:
            if len(keyword) <= 4:      # 'rent', 'gst', 'pf': match whole words only
                if re.search(rf"\b{re.escape(keyword)}\b", haystack):
                    return category
            elif keyword in haystack:
                return category
    return None


def classify_party(name: str, spec: dict) -> Optional[str]:
    return _classify_by_keywords(name, spec.get("categories", {}))


# ---------------------------------------------------------------------------
# One-off compilation with an LLM
# ---------------------------------------------------------------------------

PROMPT = """You convert finance rules into a JSON specification. Read the rules
file and return ONE JSON object. No explanation, JSON only.

The JSON schema:
{
  "party_categories": {"<party_id>": "<category name>"},
  "categories": {"<category>": ["keyword", ...]},
  "non_party_categories": {"<category>": ["keyword", ...]},
  "high_value_threshold": <number>,
  "flag_names": {"high_value": "...", "no_reference": "...", "cheque": "..."}
}

Rules file:
---8<---
{rules}
---8<---

SAP parties (id, name, customer or vendor):
{parties}

Every vendor must get the category the rules give for its trade. Use only
category names that appear in the rules file."""


def _call_llm(prompt: str) -> Optional[dict]:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    base = os.environ.get("ZENALYST_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("ZENALYST_LLM_MODEL", "gpt-4o-mini")
    payload = json.dumps({
        "model": model,
        "temperature": 0,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
    }).encode()
    request = urllib.request.Request(
        f"{base}/chat/completions", data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.loads(response.read().decode())
        content = body["choices"][0]["message"]["content"]
        return json.loads(content)
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError) as error:
        print(f"warning: rule compilation with the LLM failed ({error}); using defaults")
        return None


def compile_rules(rules_path: Path, parties: list[tuple[str, str, str]]) -> dict:
    """Read the rules once, cache the structured spec next to it."""
    text = rules_path.read_text(encoding="utf-8")
    digest = hashlib.sha256((text + SPEC_VERSION).encode()).hexdigest()[:16]
    cache = rules_path.with_suffix(".compiled.json")
    if cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            if cached.get("_digest") == digest:
                return cached["spec"]
        except (ValueError, KeyError):
            pass

    spec = json.loads(json.dumps(DEFAULT_SPEC))       # deep copy
    listing = "\n".join(f"- {pid}: {name} ({kind})" for pid, name, kind in parties)
    prompt = PROMPT.replace("{rules}", text).replace("{parties}", listing)
    compiled = _call_llm(prompt)
    if compiled:
        if isinstance(compiled.get("party_categories"), dict):
            spec["party_categories"] = compiled["party_categories"]
        # Keyword maps are only taken from the LLM when it actually filled them.
        for key in ("categories", "non_party_categories"):
            value = compiled.get(key)
            if isinstance(value, dict) and any(value.values()):
                spec[key] = value
        if isinstance(compiled.get("flag_names"), dict) and compiled["flag_names"]:
            spec["flag_names"] = compiled["flag_names"]
        if isinstance(compiled.get("high_value_threshold"), (int, float)):
            spec["high_value_threshold"] = float(compiled["high_value_threshold"])

    try:
        cache.write_text(json.dumps({"_digest": digest, "spec": spec}, indent=2),
                         encoding="utf-8")
    except OSError:
        pass
    return spec


# ---------------------------------------------------------------------------
# Deterministic application
# ---------------------------------------------------------------------------

def _party_categories(spec: dict, parties: sqlite3.Connection) -> dict[str, str]:
    """Party -> category.  LLM mapping wins, keywords are the fallback."""
    llm_mapping = dict(spec.get("party_categories", {}))
    mapping: dict[str, str] = {}
    for party_id, name, kind in parties:
        if kind == "customer":       # customers are always Revenue / Collections
            continue
        # The rules' category keywords describe the trade, so they come first;
        # the LLM's party list is the fallback for a name no keyword covers.
        category = classify_party(name, spec) or llm_mapping.get(party_id)
        if category:
            mapping[party_id] = category
    return mapping


def _reference_index(conn: sqlite3.Connection) -> dict[str, dict]:
    """party -> reference lookup, for references written free-form.

    'VST-710', 'VST/710/26-27' and a bare '710' all point at the same bill.
    """
    index: dict[str, dict] = defaultdict(lambda: {"full": {}, "number": defaultdict(list)})
    for row in conn.execute("SELECT party_id, reference FROM invoices"):
        reference = (row["reference"] or "").strip()
        if not row["party_id"] or not reference:
            continue
        tokens = re.findall(r"[A-Za-z]+|\d+", reference)
        if len(tokens) < 2:
            continue
        entry = index[row["party_id"]]
        entry["full"].setdefault((tokens[0].upper(), tokens[1]), reference)
        entry["number"][tokens[1]].append(reference)
    return index


def _references_for_party(text: str, entry: dict, loose: bool = False) -> list[str]:
    """Every reference in `text` that belongs to the party.

    `loose` is for bank narrations, where the statement prints only the bill
    number ('... BALAJI CEMENTS 897' or 'VST-710').  Book narrations use the
    strict form so a mistyped year ('SBC/887/06-27') does not count.
    """
    found: list[str] = []
    text = text or ""
    full = entry.get("full", {}) if entry else {}
    numbers = entry.get("number", {}) if entry else {}
    if loose:
        for match in re.finditer(r"\b([A-Za-z]{2,5})[\s\-/]?(\d{2,5})\b", text):
            reference = full.get((match.group(1).upper(), match.group(2)))
            if reference:
                found.append(reference)
        for match in re.finditer(r"(?<![\w/\-])(\d{2,6})(?![\w/\-])", text):
            found.extend(numbers.get(match.group(1), []))
    for reference in extract_references(text):
        tokens = re.findall(r"[A-Za-z]+|\d+", reference)
        if len(tokens) >= 2:
            resolved = full.get((tokens[0].upper(), tokens[1]))
            if resolved:
                found.append(resolved)
    return sorted(set(found))


def _cheque_in_tally(voucher: dict) -> bool:
    text = " ".join(filter(None, [voucher.get("narration"), voucher.get("ledger")])).lower()
    return bool(re.search(r"\b(chq|cheque)\b\s*(no\.?)?\s*\d*", text)) and \
        bool(re.search(r"\d", text))


def _cheque_in_bank(line: dict) -> bool:
    text = (line.get("description") or "").upper()
    return bool(re.search(r"\b(CHQ|CLG|CHEQUE)\b", text))


def standardise(conn: sqlite3.Connection, rules_path: Path) -> list[dict]:
    parties = [(row["party_id"], row["name"], row["kind"])
               for row in conn.execute("SELECT party_id, name, kind FROM parties")]
    spec = compile_rules(rules_path, parties)
    party_category = _party_categories(spec, parties)
    customer_ids = {pid for pid, _, kind in parties if kind == "customer"}

    flags_cfg = spec.get("flag_names", DEFAULT_SPEC["flag_names"])
    threshold = Decimal(str(spec.get("high_value_threshold", 1000000)))
    sales_category = spec.get("sales_category", "Revenue")
    collections_category = spec.get("collections_category", "Collections")

    party_reference_index = _reference_index(conn)
    refs_by_party: dict[str, dict[str, str]] = defaultdict(dict)
    for row in conn.execute("SELECT party_id, reference_key, reference FROM invoices"):
        if row["party_id"] and row["reference_key"]:
            refs_by_party[row["party_id"]][row["reference_key"]] = row["reference"]

    def valid_refs(party_id: Optional[str], texts: list[str], loose: bool = False) -> list[str]:
        if not party_id:
            return []
        entry = party_reference_index.get(party_id, {})
        found: set[str] = set()
        for text in texts:
            found.update(_references_for_party(text or "", entry, loose))
        return sorted(found)

    def build_flags(party_id, reference, amount, is_cheque, no_reference_applies) -> str:
        flags = []
        if amount >= threshold:
            flags.append(flags_cfg.get("high_value", "high_value"))
        if no_reference_applies and party_id and not reference:
            flags.append(flags_cfg.get("no_reference", "no_reference"))
        if is_cheque:
            flags.append(flags_cfg.get("cheque", "cheque"))
        return ";".join(sorted(flags))

    # Tally vouchers and the bank lines they are linked to
    aliases = {row["alias"]: row["party_id"] for row in conn.execute(
        "SELECT alias, party_id FROM party_aliases")}
    vouchers = {row["voucher_no"]: dict(row)
                for row in conn.execute("SELECT * FROM vouchers")}
    for voucher in vouchers.values():
        if not voucher["party_id"]:
            # Duplicates are held out of reconciliation, so learn their party
            # from the ledger alias instead.
            voucher["party_id"] = aliases.get(normalize_name(voucher["party_ledger"]))
    bank_of_voucher: dict[str, list[str]] = defaultdict(list)
    voucher_of_bank: dict[str, list[str]] = defaultdict(list)
    for row in conn.execute("SELECT * FROM links WHERE left_source='tally' "
                            "AND right_source='bank'"):
        bank_of_voucher[row["left_id"]].append(row["right_id"])
        voucher_of_bank[row["right_id"]].append(row["left_id"])

    voucher_category: dict[str, str] = {}
    for number, voucher in vouchers.items():
        party_id = voucher["party_id"]
        if party_id and party_id in party_category:
            voucher_category[number] = party_category[party_id]
        elif party_id:
            voucher_category[number] = collections_category if voucher["direction"] == "in" \
                else "Materials"
        else:
            text = f"{voucher['narration']} {voucher['party_ledger']}"
            voucher_category[number] = (
                _classify_by_keywords(text, spec["non_party_categories"]) or "")

    records: list[dict] = []

    for row in conn.execute("SELECT * FROM invoices ORDER BY document_no"):
        direction = "in" if row["document_type"].lower() == "sales" else "out"
        category = sales_category if direction == "in" else party_category.get(row["party_id"], "")
        reference = row["reference"] or ""
        amount = Decimal(str(row["gross_amount"]))
        records.append({
            "source": "sap", "source_id": row["document_no"], "txn_date": row["posting_date"],
            "party_id": row["party_id"] or "", "direction": direction,
            "amount": f"{amount:.2f}", "category": category,
            "reference": reference if reference_key(reference) in
                         refs_by_party.get(row["party_id"], {}) else "",
            "flags": build_flags(row["party_id"], reference, amount, False, False),
        })

    for number, voucher in vouchers.items():
        party_id = voucher["party_id"]
        direction = voucher["direction"]
        amount = Decimal(str(voucher["amount"])).copy_abs()
        category = voucher_category.get(number, "")
        if voucher["voucher_type"].lower() == "receipt" and party_id:
            category = collections_category
        reference = ";".join(valid_refs(party_id, [voucher["narration"]]))
        is_cheque = _cheque_in_tally(voucher)
        records.append({
            "source": "tally", "source_id": number, "txn_date": voucher["voucher_date"],
            "party_id": party_id or "", "direction": direction,
            "amount": f"{amount:.2f}", "category": category, "reference": reference,
            "flags": build_flags(party_id, reference, amount, is_cheque, True),
        })

    for row in conn.execute("SELECT * FROM bank_lines ORDER BY txn_id"):
        line = dict(row)
        linked = voucher_of_bank.get(line["txn_id"], [])
        party_id = vouchers[linked[0]]["party_id"] if linked else None
        category = voucher_category.get(linked[0], "") if linked else ""
        if party_id and party_id in customer_ids and line["direction"] == "in":
            category = collections_category
        if not category:
            category = _classify_by_keywords(
                f"{line['description']} {line['ref_cheque']}",
                spec["non_party_categories"]) or ""
        amount = Decimal(str(line["amount"])).copy_abs()
        reference = ";".join(valid_refs(
            party_id, [line["description"], line["ref_cheque"]], loose=True))
        records.append({
            "source": "bank", "source_id": line["txn_id"], "txn_date": line["txn_date"],
            "party_id": party_id or "", "direction": line["direction"],
            "amount": f"{amount:.2f}", "category": category, "reference": reference,
            "flags": build_flags(party_id, reference, amount,
                                 _cheque_in_bank(line), True),
        })

    order = {"sap": 0, "tally": 1, "bank": 2}
    records.sort(key=lambda record: (order[record["source"]], record["source_id"]))
    return records
