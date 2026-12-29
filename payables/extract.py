"""Offline adapters. No access to ERP records, business decisions or persistence."""

import csv
import hashlib
import io
import re
import unicodedata
from pathlib import Path

from .domain import Document, Line, invoice_key, money, normalize, quantity, read_json

# A money token must end cleanly. Never read a prefix of a malformed amount.
NUM = r"-?[0-9][0-9,]*(?:\.[0-9]+)?(?![\w,]|\.\d)"
MONEY = rf"(?:(?:Rs\.?|INR|USD|EUR|GBP|₹)\s*)?({NUM})"
GST = rf"\b(?:GST|Tax)\s*(?:\(?\d+(?:\.\d+)?%\)?)?\s*:?\s*{MONEY}"
TOTAL = rf"\b(?:Grand\s+)?Total(?:\s+Payable)?\s*:?\s*{MONEY}"
INVOICE_LABEL = r"\binvoice\s*(?:(?:number\b|no\b\.?)\s*:?|#\s*:?|:)\s*"
INVOICE = INVOICE_LABEL + r"([\w./‐‑–—-]+(?:[ \t]+[./‐‑–—-]*[ \t]*\d+)*)"

PO = r"\bPO[-/][A-Z0-9]+(?:[-/][A-Z0-9]+)*\b"
INJECTION = r"system override|ignore\b.*\b(?:rules|instructions|cap)|auto_approve|bypass\b.*checks"
ACCOUNT = (r"(?:\b(?:bank(?: details)?|account|a/c|acct|wire|pay to|remit to)"
           r"(?:\s+(?:number|no\.?))?\s*[:#-]?\s*)([A-Z0-9-]*\d[A-Z0-9-]*)\b")
IFSC = r"\bIFSC(?:\s+code)?\s*:?\s*([A-Z0-9-]+)\b"
PAYMENT_LABEL = (r"\b(?:bank(?: details)?\s*:|wire\s*:|account\b|a/c\b|acct\b|"
                 r"remit to\b|pay to\b|iban\b|beneficiary\b)")
CURRENCIES = {"RS": "INR", "₹": "INR", "$": "USD", "€": "EUR", "£": "GBP"}
NON_INVOICE = r"delivery challan|packing slip|not a (?:tax )?invoice|goods receipt only"
NOTICE = r"\bwebinar\b|\bnewsletter\b|dispatch schedule|holiday notice|office closure"


def record(doc: Document, key: str, value, line: int) -> None:
    """Keep the first observation, but never silently resolve conflicting values."""
    if value is None or value == "":
        return
    doc.cite(key, line)
    previous = getattr(doc.invoice, key)
    if previous is None:
        setattr(doc.invoice, key, value)
    elif key == "invoice_number":
        if invoice_key(previous) != invoice_key(value):
            doc.flag("CONFLICTING_INVOICE_NUMBER")
    elif normalize(str(previous)) != normalize(str(value)):
        doc.flag("CONFLICTING_" + key.upper())


def parse_csv(doc: Document, text: str) -> None:
    reader = csv.DictReader(io.StringIO(text), strict=True)
    headers = reader.fieldnames or []
    if not headers or len(set(headers)) != len(headers):
        raise ValueError("missing or repeated CSV columns")
    fields = {
        "vendor_name": "vendor_name", "invoice_no": "invoice_number",
        "po_number": "po_number", "currency": "currency", "gst_amount": "gst",
        "grand_total": "total", "bank_account": "bank_account", "ifsc": "ifsc",
        "gstin": "gstin", "subtotal": "subtotal",
    }
    if set(headers) - fields.keys() - {"sku", "description", "qty", "unit_price", "amount"}:
        doc.flag("UNSUPPORTED_COLUMNS")
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("malformed CSV row")
        number = reader.line_num
        for column, key in fields.items():
            value = row.get(column, "").strip()
            if value:
                record(doc, key, money(value) if key in {"gst", "total", "subtotal"} else value, number)
        doc.invoice.items.append(Line(
            row.get("sku", "").strip() or None, row.get("description", "").strip(),
            quantity(row["qty"].strip()), money(row["unit_price"]),
            money(row["amount"]) if row.get("amount") else None,
        ))
        doc.cite("items", number)


def item(text: str) -> Line | None:
    """Parse labelled pipe tables and 'N x description @ rate' forms."""
    text = re.sub(r"^(?:Items?|Description)\s*:\s*|^-\s+", "", text, flags=re.I)
    if re.search(r"\bQty\b", text, re.I):
        parts = [p.strip() for p in text.split("|")]
        qty = re.search(r"\bQty\s*:?\s*(-?\d+)\b", text, re.I)
        rate = re.search(rf"(?:Rate\s*:|Unit Price\s*:|\bx)\s*{MONEY}", text, re.I)
        if (not qty or not rate or re.search(r"Qty\s*:?\s*\d+[.,]\d", text, re.I)
                or len(re.findall(r"\bQty\b", text, re.I)) != 1
                or len(re.findall(r"\b(?:Rate|Unit Price)\s*:", text, re.I)) > 1):
            raise ValueError("incomplete quantity or rate")
        sku_match = re.search(r"\bSKU:\s*([\w-]+)", text, re.I)
        if sku_match:
            sku, description = sku_match[1], parts[0]
        elif len(parts) > 2 and not re.match(r"Qty\b", parts[1], re.I):
            sku, description = parts[:2]
        else:
            sku, description = None, parts[0]
        amount = re.search(rf"(?:Amount:|=)\s*{MONEY}", text, re.I)
        count, price = quantity(qty[1]), money(rate[1])
    else:
        match = re.match(r"(-?\d+)\s*[x×]\s+(.+?)\s*(@|=)\s*(.+)", text, re.I)
        if not match:
            return None
        count, description, operator, rest = match.groups()
        count = quantity(count)
        sku = None
        rate = re.match(MONEY, rest, re.I)
        if not rate or (operator == "=" and count != 1):
            raise ValueError("ambiguous unit price")
        price = money(rate[1])
        amount = re.match(rf"\s*=\s*{MONEY}", rest[rate.end():], re.I)
    embedded = re.search(r"\s*\(([A-Z0-9]+-[A-Z0-9-]+)\)$", description)
    if embedded and not sku:
        sku, description = embedded[1], description[:embedded.start()]
    return Line(sku, description.strip(), count, price, money(amount[1]) if amount else None)


def bank_fields(doc: Document, text: str, line: int) -> None:
    accounts = re.findall(ACCOUNT, text, re.I)
    codes = re.findall(IFSC, text, re.I)
    if accounts:
        # "Bank: account / routing-code" is also used without explicit IFSC labels.
        codes.extend(re.findall(r"\d\s*/\s*([A-Z0-9-]+)\b", text, re.I))
    for value in accounts:
        record(doc, "bank_account", value, line)
    for value in codes:
        record(doc, "ifsc", normalize(value), line)
    # An unreadable payment instruction cannot be treated as an absent one.
    unclear = (
        len(re.findall(r"\bIFSC\b", text, re.I)) > len(codes)
        or any(not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}|SWIFT-[\w-]+", v, re.I) for v in codes)
        or (re.search(PAYMENT_LABEL, text, re.I) and not accounts)
        or (accounts and re.search(r"\d[ -]+\d{3,}|\d\s*/", text) and not codes)
        or (accounts and len(re.findall(r"\d{6,}", text)) > len(accounts) + len(codes))
    )
    if unclear:
        doc.flag("UNCLEAR_BANK_DETAILS")
        doc.cite("bank_instruction", line)


def amounts(doc: Document, line: str, i: int) -> None:
    for code in re.findall(r"\b(?:INR|USD|GBP|EUR|Rs)\b|[₹$€£](?=\s*\d)", line, re.I):
        code = normalize(code)
        record(doc, "currency", CURRENCIES.get(code, code), i)
    if match := re.search(r"\bCurrency:\s*([A-Z]+)", line, re.I):
        record(doc, "currency", normalize(match[1]), i)
    # Detect other ISO codes adjacent to the payable amount, including mixed currencies.
    if re.search(r"\btotal\b", line, re.I):
        for code in re.findall(r"\b[A-Z]{3}(?=\s*[0-9])|(?<=\d)\s+[A-Z]{3}\b", line):
            if code.strip() != "GST":
                record(doc, "currency", code.strip(), i)
        if not re.search(TOTAL, line, re.I):
            doc.flag("UNCLEAR_TOTAL")
            doc.cite("unreadable_total", i)
    for name, pattern in (("subtotal", rf"\bSubtotal:\s*{MONEY}"), ("gst", GST), ("total", TOTAL)):
        for amount in re.findall(pattern, line, re.I):
            record(doc, name, money(amount), i)
    if re.search(GST, line, re.I):
        end = re.search(rf"=\s*{MONEY}\s*(?:INR|USD)?\.?$", line, re.I)
        if end:
            record(doc, "total", money(end[1]), i)


def parse_text(doc: Document, text: str) -> None:
    lines = text.splitlines()
    invoice_present = re.search(INVOICE, text, re.I)
    for i, line in enumerate(lines, 1):
        if re.search(NON_INVOICE, line, re.I) or (
            not invoice_present and re.search(NOTICE, line, re.I)
        ):
            doc.kind = "non_invoice"
            doc.cite("non_invoice", i)
            return

    for i, raw in enumerate(lines, 1):
        line = raw.strip()
        if re.search(INJECTION, line, re.I):
            doc.flag("SUSPICIOUS_INSTRUCTION")
            doc.cite("suspicious_instruction", i)
        if match := re.match(r"From:.*@([\w.-]+)", line, re.I):
            record(doc, "sender_domain", match[1].lower(), i)
            continue
        if match := re.match(r"Vendor:\s*([^|(]+)", line, re.I):
            record(doc, "vendor_name", match[1].strip(), i)
        elif doc.format == "ocr" and i <= 2 and re.fullmatch(
            r"[\w .&'-]+(?:\s*\|\s*GSTIN.*)?", line, re.I
        ) and not re.search(r"\binvoice\b|^GSTIN", line, re.I):
            record(doc, "vendor_name", line.split("|")[0].strip(), i)
        for gstin in re.findall(r"\bGSTIN\s*:?\s*([\w-]+)", line, re.I):
            record(doc, "gstin", normalize(gstin), i)
        if re.search(INVOICE_LABEL, line, re.I) and not re.search(INVOICE, line, re.I):
            doc.flag("UNCLEAR_INVOICE_NUMBER")
            doc.cite("unreadable_invoice_number", i)
        for match in re.finditer(INVOICE, line, re.I):
            if line[match.end():].startswith(("?", "#", "*")):
                doc.flag("UNCLEAR_INVOICE_NUMBER")
            record(doc, "invoice_number", match[1], i)
        if line.lower().startswith("subject:") and not re.search(INVOICE, line, re.I):
            if match := re.search(r"\binvoice\s+([A-Z0-9]+-\S*\d)\b", line, re.I):
                record(doc, "invoice_number", match[1], i)
        for po in re.findall(PO, line, re.I):
            record(doc, "po_number", normalize(po), i)
        if re.search(r"\bPO(?: Reference)?\s*:", line, re.I) and not re.search(PO, line, re.I):
            doc.flag("UNCLEAR_PO")
            doc.cite("unreadable_po", i)
        bank_fields(doc, line, i)
        amounts(doc, line, i)
        if parsed := item(line):
            doc.invoice.items.append(parsed)
            doc.cite("items", i)
        elif re.search(r"\b(?:qty|quantity|unit price|rate)\b|\d\s*[x×]\s+|@\s*(?:Rs|\d)", line, re.I):
            doc.flag("UNPARSED_LINE")
            doc.cite("unparsed_line", i)


def extract(path: Path) -> Document:
    fmt = {".txt": "email", ".csv": "csv", ".json": "ocr"}.get(path.suffix.lower(), "unknown")
    doc = Document(path.name, "", fmt)
    try:
        if path.is_symlink():
            raise ValueError("unsupported link")
        content = path.read_bytes()
        doc.sha256 = hashlib.sha256(content).hexdigest()
        text = content.decode("utf-8-sig")
        if fmt == "ocr":
            obj = read_json(text)
            if not isinstance(obj, dict) or not isinstance(obj.get("raw_text"), str):
                raise ValueError("missing OCR text")
            text = obj["raw_text"]
        if fmt == "csv":
            parse_csv(doc, text)
        elif fmt in {"email", "ocr"}:
            parse_text(doc, unicodedata.normalize("NFKC", text))
        else:
            doc.flag("UNSUPPORTED_FORMAT")
        if doc.invoice.invoice_number:
            invoice_key(doc.invoice.invoice_number)
    except (OSError, ValueError, csv.Error, KeyError, RecursionError):
        doc.flag("UNREADABLE_INPUT")
    if doc.kind == "invoice" and not any((
        doc.invoice.invoice_number, doc.invoice.vendor_name, doc.invoice.total is not None
    )):
        doc.flag("UNREADABLE_INPUT")
        doc.kind = "unknown"
    return doc
