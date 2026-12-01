"""Check payable amounts and, optionally, full line coverage of a handoff."""

import argparse
from collections import Counter, defaultdict
import csv
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

from .check_invoice_rows import read_rows


def sheet(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if not set(fields).issubset(reader.fieldnames or ()):
            raise ValueError(f"{path.name} must include {', '.join(fields)}.")
        return [tuple(row[key].strip() for key in fields) for row in reader]


def unique_amounts(rows, name):
    amounts = {}
    for *keys, raw in rows:
        key = tuple(keys)
        value = Decimal(raw)
        if not all(key) or not value.is_finite() or value < 0:
            raise ValueError(f"Invalid {name} row: {key!r}.")
        if key in amounts and amounts[key] != value:
            raise ValueError(f"Conflicting {name} rows: {key!r}.")
        amounts[key] = value
    return amounts


def expected_payable(orders, receipts, invoices, confirmed, *, previously_issued=()):
    unit_prices = unique_amounts(sheet(orders, ("po", "line", "unit_net")), "purchase order")
    deliveries = unique_amounts(
        (row for path in receipts for row in sheet(path, ("receipt", "po", "line", "qty"))),
        "receipt",
    )
    received = defaultdict(Decimal)
    for (_, po, line), amount in deliveries.items():
        received[po, int(line)] += amount
    invoices = read_rows(invoices)
    invoice_ids = {row[0] for row in invoices}
    confirmed = set(confirmed)
    previously_issued = set(previously_issued)
    if unknown := (confirmed | previously_issued) - invoice_ids:
        raise ValueError("Confirmed or previously issued invoice not in the reference: " + ", ".join(sorted(unknown)))
    if repeated := confirmed & previously_issued:
        raise ValueError("A previously issued invoice cannot be confirmed again: " + ", ".join(sorted(repeated)))
    for (invoice, po, line, qty, _), count in invoices.items():
        if invoice in previously_issued:
            received[po, line] -= qty * count
    if overdrawn := sorted(key for key, amount in received.items() if amount < 0):
        raise ValueError(f"Previously issued invoices exceed the reference receipts: {overdrawn!r}.")
    blocked = defaultdict(list)
    for invoice, po, line, qty, unit in invoices:
        if invoice in previously_issued:
            continue
        reasons = []
        if qty > received[po, line]:
            reasons.append("short receipt")
        price = unit_prices.get((po, str(line)))
        if price is None:
            reasons.append("purchase line missing")
        elif unit != price:
            reasons.append("unit price mismatch")
        if reasons:
            blocked[invoice].append({"po": po, "line": line, "reasons": reasons})
    claims = defaultdict(Counter)
    eligible = confirmed - blocked.keys()
    for (invoice, po, line, qty, _), count in invoices.items():
        if invoice in eligible:
            claims[po, line][invoice] += qty * count
    for (po, line), by_invoice in claims.items():
        if sum(by_invoice.values()) > received[po, line]:
            for invoice in by_invoice:
                blocked[invoice].append({"po": po, "line": line,
                                         "reasons": ["confirmed claims exceed shared receipt quantity"]})
    payable = Counter()
    for (invoice, po, line, qty, unit), count in invoices.items():
        if invoice in confirmed and invoice not in blocked:
            payable[invoice, po, line, qty * unit] += count
    return payable, dict(blocked)


def describe(rows):
    return [
        {"invoice": invoice, "po": po, "line": line, "amount": str(amount), "count": count}
        for (invoice, po, line, amount), count in sorted(rows.items())
    ]


def line_key(invoice, po, raw_line):
    line = int(raw_line)
    if not invoice or not po or line < 1:
        raise ValueError(f"Invalid invoice line: {invoice} / {po} / {raw_line}.")
    return invoice, po, line


def line_coverage(invoices, included, previously_issued=()):
    expected = Counter()
    for (invoice, po, line, _, _), count in read_rows(invoices).items():
        if invoice not in previously_issued:
            expected[invoice, po, line] += count
    actual = Counter(line_key(*row) for row in sheet(included, ("invoice", "po", "line")))
    return {
        "passed": actual == expected,
        "missing": [
            {"invoice": invoice, "po": po, "line": line, "count": count}
            for (invoice, po, line), count in sorted((expected - actual).items())
        ],
        "unexpected": [
            {"invoice": invoice, "po": po, "line": line, "count": count}
            for (invoice, po, line), count in sorted((actual - expected).items())
        ],
    }


def check(orders, receipts, invoices, handoff, confirmed, *, included=None, previously_issued=()):
    previously_issued = set(previously_issued)
    expected, blocked = expected_payable(orders, receipts, invoices, confirmed,
                                        previously_issued=previously_issued)
    actual = Counter()
    for invoice, po, line, raw in sheet(handoff, ("invoice", "po", "line", "amount")):
        amount = Decimal(raw)
        if not amount.is_finite() or amount < 0:
            raise ValueError(f"Invalid payable row: {invoice} / {po} / {line}.")
        actual[(*line_key(invoice, po, line), amount)] += 1
    report = {"passed": actual == expected, "blocked": blocked, "expected": describe(expected),
              "missing": describe(expected - actual), "unexpected": describe(actual - expected)}
    if previously_issued:
        report["previously_issued"] = sorted(previously_issued)
    if included is not None:
        coverage = line_coverage(invoices, included, previously_issued)
        report["coverage"] = coverage
        report["passed"] = report["passed"] and coverage["passed"]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("orders", type=Path)
    parser.add_argument("invoices", type=Path)
    parser.add_argument("handoff", type=Path, help="CSV with independently normalized payable lines")
    parser.add_argument("--receipts", type=Path, action="append", required=True)
    parser.add_argument("--confirmed", action="append", default=[])
    parser.add_argument("--previously-issued", action="append", default=[],
                        help="Invoice verified in an earlier handoff, whose quantities are already committed")
    parser.add_argument("--included", type=Path,
                        help="CSV with every line of the reference batch in the same downloaded handoff")
    args = parser.parse_args()
    try:
        report = check(args.orders, args.receipts, args.invoices, args.handoff, args.confirmed,
                       included=args.included, previously_issued=args.previously_issued)
    except (OSError, ValueError, InvalidOperation, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
