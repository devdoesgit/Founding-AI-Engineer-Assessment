"""Shared data contracts. Monetary values stay decimal until serialization."""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal


def normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).upper().split())


def invoice_key(number: str) -> str:
    """Collapse cosmetic separators but preserve letters and leading zeroes."""
    value = re.sub(r"[ ./_‐‑–—-]", "", normalize(number))
    if not re.fullmatch(r"[A-Z0-9]+", value) or value in {"NA", "UNKNOWN", "UNREADABLE", "NULL"}:
        raise ValueError("invalid invoice number")
    return value


def money(value: object) -> Decimal:
    # Disallow exponents, malformed grouping, fractional paise and non-finite values.
    text = str(value).strip()
    grouped = r"[0-9]{1,3}(?:,[0-9]{3})+"
    indian = r"[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3}"
    if not re.fullmatch(rf"-?(?:[0-9]+|{grouped}|{indian})(?:\.[0-9]{{1,2}})?", text):
        raise ValueError("invalid amount")
    result = Decimal(text.replace(",", ""))
    if abs(result) >= 10**12:
        raise ValueError("amount out of range")
    return result.quantize(Decimal("0.01"))


def quantity(value: object) -> int:
    if not re.fullmatch(r"-?[0-9]{1,9}", str(value)):
        raise ValueError("expected whole units")
    return int(value)


def read_json(text: str):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    def invalid(token):
        raise ValueError(f"invalid JSON number {token}")

    return json.loads(text, parse_float=Decimal, parse_constant=invalid, object_pairs_hook=unique)


def masked(value: str | None) -> str | None:
    if not value:
        return None
    return "****" + (value[-4:] if len(value) > 4 else "")


@dataclass(frozen=True)
class Line:
    sku: str | None
    description: str
    qty: int
    unit_price: Decimal
    amount: Decimal | None = None


@dataclass
class Invoice:
    vendor_name: str | None = None
    gstin: str | None = None
    sender_domain: str | None = None
    invoice_number: str | None = None
    po_number: str | None = None
    currency: str | None = None
    subtotal: Decimal | None = None
    gst: Decimal | None = None
    total: Decimal | None = None
    bank_account: str | None = None
    ifsc: str | None = None
    items: list[Line] = field(default_factory=list)


@dataclass
class Document:
    source: str
    sha256: str
    format: str
    kind: str = "invoice"
    invoice: Invoice = field(default_factory=Invoice)
    evidence: dict[str, list[int]] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)

    def cite(self, name: str, line: int) -> None:
        lines = self.evidence.setdefault(name, [])
        if not lines or lines[-1] != line:
            lines.append(line)

    def flag(self, code: str) -> None:
        if code not in self.issues:
            self.issues.append(code)
