"""Value parsing helpers: dates, Indian number formats, references, party names.

Every source file uses a different date format and number style, so all
parsing lives here and nowhere else.
"""

from __future__ import annotations

import datetime as _dt
import re
from decimal import Decimal, ROUND_HALF_UP

# The three date formats that appear in the pack, plus ISO for our own data.
_DATE_FORMATS = (
    "%d.%m.%Y",   # SAP        15.05.2026
    "%d-%b-%y",   # Tally      1-Jul-26
    "%d/%m/%Y",   # Bank       01/07/2026
    "%Y-%m-%d",   # ISO (internal / opening balances)
)

_AMOUNT_CLEAN = re.compile(r"[^0-9.\-]")


def parse_date(value: str) -> str:
    """Return an ISO date string (YYYY-MM-DD).  Raises ValueError if unknown."""
    text = (value or "").strip()
    if not text:
        raise ValueError("empty date")
    for fmt in _DATE_FORMATS:
        try:
            return _dt.datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date: {value!r}")


def to_date(iso: str) -> _dt.date:
    return _dt.date.fromisoformat(iso)


def parse_amount(value: str) -> Decimal:
    """Parse '16,11,944.26' / '1,23,456.00' / '' into Decimal rupees."""
    text = (value or "").strip()
    if not text:
        return Decimal("0")
    negative = text.startswith("(") and text.endswith(")")
    text = _AMOUNT_CLEAN.sub("", text)
    if text in ("", "-", "."):
        return Decimal("0")
    amount = Decimal(text)
    return -amount if negative else amount


def q2(value) -> Decimal:
    """Round a number to 2 decimals, half up (money rounding)."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money(value) -> float:
    return float(q2(value))


# --------------------------------------------------------------------------
# References (invoice / bill numbers)
# --------------------------------------------------------------------------

_REF_PATTERNS = (
    # INV-2113, INV 2113, Inv2113, and lists such as 'Inv 2129, 2144'
    re.compile(r"\bINV[\s\-/]?(\d{3,6})((?:\s*(?:,|and|&)\s*\d{3,6})+)?", re.IGNORECASE),
    # SBC/897/26-27, SLSA/798/26-27, IA/854/26-27
    re.compile(r"\b([A-Z]{2,5})[\s\-/]?(\d{2,5})[\s\-/]?(?:26[\s\-]?27)\b", re.IGNORECASE),
)


def reference_key(reference: str) -> str:
    """Canonical comparison key for an invoice/bill reference."""
    return re.sub(r"[^A-Z0-9]", "", (reference or "").upper())


def extract_references(text: str) -> list[str]:
    """Pull invoice/bill references out of free text, in standard form.

    'Recd ... against Inv 2111'            -> ['INV-2111']
    'Being payment ... bill no SBC/897/26-27' -> ['SBC/897/26-27']
    """
    found: list[str] = []
    text = text or ""
    for match in _REF_PATTERNS[0].finditer(text):
        found.append(f"INV-{match.group(1)}")
        for extra in re.findall(r"\d{3,6}", match.group(2) or ""):
            found.append(f"INV-{extra}")
    for match in _REF_PATTERNS[1].finditer(text):
        prefix = match.group(1).upper()
        if prefix == "INV":
            continue
        found.append(f"{prefix}/{match.group(2)}/26-27")
    # Keep first occurrence order, no duplicates.
    seen, unique = set(), []
    for ref in found:
        key = reference_key(ref)
        if key and key not in seen:
            seen.add(key)
            unique.append(ref)
    return unique


# --------------------------------------------------------------------------
# Party names
# --------------------------------------------------------------------------

_NAME_NOISE = {
    "pvt", "pvt.", "private", "ltd", "ltd.", "limited", "llp", "and", "&",
    "co", "co.", "company", "the", "inc", "corp", "corporation", "enterprises",
}


def normalize_name(name: str) -> str:
    """Lower-case, drop legal suffixes and punctuation, collapse spaces."""
    text = (name or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    tokens = [t for t in text.split() if t and t not in _NAME_NOISE]
    return " ".join(tokens)


def name_tokens(name: str) -> set[str]:
    return set(normalize_name(name).split())


def party_similarity(left: str, right: str) -> float:
    """Token-set similarity between two party names, 0.0 - 1.0."""
    a, b = name_tokens(left), name_tokens(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a < b or b < a:            # 'Balaji Cements Sri' vs 'Sri Balaji Cements'
        return 1.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / max(len(a), len(b))


def looks_like_charge(description: str) -> bool:
    """True for bank lines that look like recurring bank charges."""
    text = (description or "").upper()
    if any(word in text for word in ("RTN", "RETURN", "REVERSAL", "PENALTY", "FAIL")):
        return False
    return any(word in text for word in ("CHGS", "CHARGES", "CHARGE", "SMS ALERT", "AMC"))
