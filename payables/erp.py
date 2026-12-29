"""Load the entire trusted snapshot before processing any untrusted documents."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .domain import Line, invoice_key, money, normalize, quantity, read_json


@dataclass(frozen=True)
class Vendor:
    vendor_id: str
    name: str
    status: str
    gstin: str | None
    email_domain: str
    bank_account: str
    ifsc: str


@dataclass(frozen=True)
class Order:
    po_number: str
    vendor_id: str
    status: str
    currency: str
    gst_rate: Decimal
    items: tuple[Line, ...]
    total: Decimal


def required(row: dict, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid ERP field {key}")
    return value.strip()


def records(path: Path) -> list[dict]:
    rows = read_json(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ValueError(f"expected an array of records in {path.name}")
    return rows


@dataclass(frozen=True)
class ERP:
    vendors: dict[str, Vendor]
    orders: dict[str, Order]
    paid: dict[tuple[str, str], str]
    paid_orders: set[str]

    @classmethod
    def load(cls, root: Path) -> "ERP":
        vendors, orders, paid = {}, {}, {}
        for row in records(root / "vendors.json"):
            vid = required(row, "vendor_id")
            if vid in vendors:
                raise ValueError(f"duplicate vendor {vid}")
            vendors[vid] = Vendor(
                vid, required(row, "name"), required(row, "status"),
                required(row, "gstin") if row.get("gstin") is not None else None,
                required(row, "email_domain"), required(row, "bank_account"),
                required(row, "ifsc"),
            )

        for row in records(root / "purchase_orders.json"):
            po = normalize(required(row, "po_number"))
            vid = required(row, "vendor_id")
            items = tuple(
                Line(normalize(required(i, "sku")), required(i, "description"),
                     quantity(i["qty"]), money(i["unit_price"]))
                for i in row["items"]
            )
            if po in orders or vid not in vendors or not items:
                raise ValueError(f"invalid order {po}")
            if len({i.sku for i in items}) != len(items) or any(
                i.qty <= 0 or i.unit_price <= 0 for i in items
            ):
                raise ValueError(f"invalid lines on {po}")
            rate = Decimal(str(row["gst_rate"]))
            total = money(row["total"])
            if not 0 <= rate <= 1 or total <= 0:
                raise ValueError(f"invalid GST rate or total on {po}")
            orders[po] = Order(po, vid, required(row, "status"),
                               required(row, "currency"), rate, items, total)

        paid_orders = set()
        for row in records(root / "past_payouts.json"):
            key = required(row, "vendor_id"), invoice_key(required(row, "invoice_number"))
            paid[key] = required(row, "payout_id")
            paid_orders.add(normalize(required(row, "po_number")))
        if not vendors or not orders:
            raise ValueError("empty ERP snapshot")
        return cls(vendors, orders, paid, paid_orders)
