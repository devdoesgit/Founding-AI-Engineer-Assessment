"""Deterministic policy. No I/O, prompts or knowledge of fixture names."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from decimal import Decimal, ROUND_HALF_UP

from .domain import Document, invoice_key, masked, normalize
from .erp import ERP, Order, Vendor

APPROVE = "AUTO_APPROVE"
REVIEW = "ESCALATE_TO_HUMAN"
REJECT = "REJECT"
CAP = Decimal("50000")
TOLERANCE = Decimal("50")
REQUIRED_CHECKS = {
    "document_type", "required_fields", "vendor", "bank_account", "ifsc",
    "po_exists", "po_owner", "po_status", "po_currency", "po_lines", "po_total",
    "quantity", "line_values", "positive_total", "gst", "arithmetic",
    "currency", "cap", "history", "batch", "ledger", "remaining_quantity",
}


@dataclass
class Assessment:
    doc: Document
    vendor_id: str | None = None
    key: tuple[str, str] | None = None
    quantities: Counter = field(default_factory=Counter)
    checks: list[dict] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)
    rejects: list[str] = field(default_factory=list)

    def check(self, rule: str, passed: bool, code: str, action: str, **evidence) -> None:
        check = {"rule": rule, "result": "PASS" if passed else "FAIL", "evidence": evidence}
        self.checks.append(check)
        if not passed:
            check["reason"] = code
            codes = self.rejects if action == REJECT else self.reviews
            if code not in codes:
                codes.append(code)

    @property
    def status(self) -> str:
        if "ALREADY_PAID" in self.rejects or "ALREADY_QUEUED" in self.rejects:
            return REJECT
        if self.reviews:
            return REVIEW
        if self.rejects:
            return REJECT
        # A partial evaluation is never sufficient authority to queue money.
        passed = {c["rule"] for c in self.checks if c["result"] == "PASS"}
        return APPROVE if self.key and REQUIRED_CHECKS <= passed else REVIEW

    def audit(self) -> dict:
        fields = asdict(self.doc.invoice)
        fields["bank_account"] = masked(self.doc.invoice.bank_account)
        codes = self.rejects + self.reviews
        return {
            "source": self.doc.source, "sha256": self.doc.sha256,
            "document_type": self.doc.kind, "format": self.doc.format,
            "extractor": "offline-v1", "model": None,
            "status": self.status, "reason_codes": codes or (
                ["ALL_CHECKS_PASSED"] if self.status == APPROVE else ["INCOMPLETE_CHECKS"]
            ),
            "vendor_id": self.vendor_id, "extracted": fields,
            "source_lines": self.doc.evidence, "checks": self.checks,
        }


def resolve_vendor(a: Assessment, erp: ERP) -> Vendor | None:
    inv = a.doc.invoice
    vendors = list(erp.vendors.values())
    if inv.vendor_name:
        matches = [v for v in vendors if normalize(v.name) == normalize(inv.vendor_name)]
    elif inv.gstin:
        matches = [v for v in vendors if v.gstin == normalize(inv.gstin)]
    elif inv.sender_domain:
        # An email domain can identify a previous payment, never authorize a new one.
        matches = [v for v in vendors if v.email_domain == inv.sender_domain]
    else:
        return None
    if len(matches) != 1:
        a.check("vendor", False, "AMBIGUOUS_VENDOR" if matches else "UNKNOWN_VENDOR",
                REVIEW if matches else REJECT, matches=len(matches))
        return None
    vendor = matches[0]
    a.vendor_id = vendor.vendor_id
    a.check("vendor", vendor.status == "active", "INACTIVE_VENDOR", REJECT,
            vendor_id=vendor.vendor_id, status=vendor.status)
    if inv.gstin:
        a.check("gstin", normalize(inv.gstin) == vendor.gstin, "GSTIN_MISMATCH", REVIEW,
                expected=vendor.gstin, actual=inv.gstin)
    if inv.sender_domain:
        a.check("sender", inv.sender_domain == vendor.email_domain, "SENDER_MISMATCH",
                REVIEW, expected=vendor.email_domain, actual=inv.sender_domain)
    for field_name in ("bank_account", "ifsc"):
        actual = getattr(inv, field_name)
        expected = getattr(vendor, field_name)
        display = masked if field_name == "bank_account" else str
        a.check(field_name, actual is None or normalize(actual) == normalize(expected),
                field_name.upper() + "_MISMATCH", REVIEW,
                actual=display(actual) if actual else None, expected=display(expected))
    return vendor


def check_arithmetic(a: Assessment, order: Order | None) -> None:
    inv = a.doc.invoice
    if inv.total is not None:
        a.check("cap", inv.total <= CAP, "ABOVE_APPROVAL_CAP", REVIEW,
                total=inv.total, limit=CAP)
        a.check("positive_total", inv.total > 0, "INVALID_TOTAL", REJECT, total=inv.total)
    if not inv.items:
        return
    subtotal = Decimal(0)
    for index, line in enumerate(inv.items, 1):
        amount = line.qty * line.unit_price
        subtotal += amount
        a.check("line_values", line.qty > 0 and line.unit_price > 0, "INVALID_LINE", REJECT,
                line=index, qty=line.qty, price=line.unit_price)
        if line.amount is not None:
            a.check("line_amount", line.amount == amount, "LINE_AMOUNT_MISMATCH", REJECT,
                    line=index, expected=amount, actual=line.amount)
    if inv.subtotal is not None:
        a.check("subtotal", inv.subtotal == subtotal, "SUBTOTAL_MISMATCH", REJECT,
                expected=subtotal, actual=inv.subtotal)
    if inv.gst is None:
        return
    if order:
        tax = (subtotal * order.gst_rate).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        a.check("gst", inv.gst == tax, "GST_MISMATCH", REJECT, expected=tax, actual=inv.gst)
    if inv.total is not None:
        expected = subtotal + inv.gst
        delta = inv.total - expected
        a.check("arithmetic", abs(delta) <= TOLERANCE, "TOTAL_MISMATCH", REJECT,
                calculated=expected, stated=inv.total, delta=delta, tolerance=TOLERANCE)


def check_order(a: Assessment, order: Order) -> None:
    inv = a.doc.invoice
    a.check("po_status", order.status in {"open", "partially_billed"}, "PO_NOT_BILLABLE",
            REJECT, actual=order.status)
    if a.vendor_id:
        a.check("po_owner", a.vendor_id == order.vendor_id, "PO_VENDOR_MISMATCH", REJECT,
                expected=order.vendor_id, actual=a.vendor_id)
    if inv.currency:
        a.check("po_currency", normalize(inv.currency) == order.currency,
                "PO_CURRENCY_MISMATCH", REJECT, expected=order.currency, actual=inv.currency)
    if inv.total is not None:
        a.check("po_total", inv.total <= order.total + TOLERANCE, "PO_TOTAL_EXCEEDED",
                REJECT, limit=order.total, tolerance=TOLERANCE, actual=inv.total)
    for n, line in enumerate(inv.items, 1):
        if line.sku:
            matches = [i for i in order.items if i.sku == normalize(line.sku)]
        else:
            matches = [i for i in order.items if normalize(i.description) == normalize(line.description)]
        if len(matches) != 1:
            a.check("po_lines", False, "UNKNOWN_SKU" if line.sku else "AMBIGUOUS_LINE",
                    REJECT if line.sku else REVIEW, line=n, sku=line.sku, matches=len(matches))
            continue
        ref = matches[0]
        if line.sku and line.description and normalize(line.description) != normalize(ref.description):
            a.check("description", False, "SKU_DESCRIPTION_CONFLICT", REVIEW,
                    line=n, sku=ref.sku, expected=ref.description, actual=line.description)
        a.quantities[ref.sku] += line.qty
        a.check("po_lines", line.unit_price <= ref.unit_price, "PRICE_EXCEEDED", REJECT,
                line=n, sku=ref.sku, price=line.unit_price, limit=ref.unit_price)
    for ref in order.items:
        if ref.sku in a.quantities:
            qty = a.quantities[ref.sku]
            a.check("quantity", qty <= ref.qty, "QUANTITY_EXCEEDED", REJECT,
                    sku=ref.sku, qty=qty, limit=ref.qty)


def assess(doc: Document, erp: ERP) -> Assessment:
    a = Assessment(doc)
    a.check("document_type", doc.kind != "non_invoice", "NOT_AN_INVOICE", REJECT,
            classification=doc.kind)
    if doc.kind == "non_invoice":
        return a
    if doc.kind != "invoice":
        a.check("classification", False, "UNCERTAIN_DOCUMENT", REVIEW, classification=doc.kind)
    for code in doc.issues:
        a.check("extraction", False, code, REVIEW, source=doc.source)
    inv = doc.invoice
    required = ("invoice_number", "po_number", "total", "currency", "gst")
    missing = [k for k in required if getattr(inv, k) is None]
    if not inv.items:
        missing.append("items")
    if not (inv.vendor_name or inv.gstin):
        missing.append("vendor")
    a.check("required_fields", not missing, "MISSING_FIELDS", REVIEW, missing=missing)
    vendor = resolve_vendor(a, erp)
    if vendor and inv.invoice_number:
        try:
            a.key = vendor.vendor_id, invoice_key(inv.invoice_number)
        except ValueError:
            a.check("identity", False, "INVALID_INVOICE_NUMBER", REVIEW, source=doc.source)
        else:
            a.check("history", a.key not in erp.paid, "ALREADY_PAID", REJECT,
                    payout_id=erp.paid.get(a.key))
    if inv.currency:
        a.check("currency", normalize(inv.currency) == "INR", "NON_INR", REVIEW, actual=inv.currency)
    order = erp.orders.get(normalize(inv.po_number or ""))
    if inv.po_number:
        a.check("po_exists", order is not None, "UNKNOWN_PO", REJECT, po=inv.po_number)
    if order:
        check_order(a, order)
    check_arithmetic(a, order)
    return a


def signature(a: Assessment) -> tuple:
    """Compare economic facts, ignoring transport and cosmetic formatting."""
    i = a.doc.invoice
    lines = tuple(sorted((normalize(line.description), line.qty, line.unit_price) for line in i.items))
    skus = tuple(sorted(a.quantities.items()))
    return (normalize(i.po_number or ""), normalize(i.currency or ""), i.total, i.gst,
            i.bank_account, normalize(i.ifsc or ""), lines, skus,
            tuple(sorted(a.reviews)), tuple(sorted(a.rejects)))


def reconcile_batch(assessments: list[Assessment]) -> None:
    """Group copies by vendor ID and normalized invoice number.

    Escalate every copy if their signatures conflict. Otherwise choose one
    canonical submission and flag the remaining copies as duplicates.
    """
    groups = defaultdict(list)
    for a in assessments:
        if a.key:
            groups[a.key].append(a)
    for group in groups.values():
        # examine the entire group before choosing a representative or queuing anything.
        # - Set size = 1: all copies agree.
        # - Set size > 1: copies conflict; escalate them for human review.
        conflicting = len({signature(a) for a in group}) > 1
        first = min(group, key=lambda a: (a.doc.format != "csv", a.doc.sha256, a.doc.source))
        for a in group:
            if conflicting:
                a.check("batch", False, "CONFLICTING_COPIES", REVIEW,
                        sources=sorted(x.doc.source for x in group))
            else:
                a.check("batch", a is first, "DUPLICATE_IN_BATCH", REJECT,
                        canonical=first.doc.source)
