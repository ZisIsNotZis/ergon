"""Generate a deterministic payables batch with split receipts and mixed invoices."""

import argparse
import csv
import json
from pathlib import Path


def build_batch(directory, invoice_count):
    directory.mkdir(parents=True, exist_ok=True)
    orders, receipts, invoices = [], [], []
    expected = {}
    for index in range(1, invoice_count + 1):
        po = f"PO-S{index:04d}"
        invoice = f"INV-S{index:04d}"
        lines = (1, 2) if index % 4 == 0 else (1,)
        outcomes = {}
        for line in lines:
            ordered = 6 + (3 * index + line) % 12
            price_cents = 230 + (29 * index + 17 * line) % 2700
            price = f"{price_cents // 100}.{price_cents % 100:02d}"
            short = 3 if line == 1 and index % 10 == 0 else 0
            difference = 1 if line == 2 and index % 6 == 0 else 0
            invoice_cents = price_cents + difference
            invoice_price = f"{invoice_cents // 100}.{invoice_cents % 100:02d}"
            received = ordered - short
            first_receipt = received // 2
            orders.append((po, line, f"SKU-{(index + line) % 40:02d}", ordered, price))
            receipts.extend([
                (f"GR-{index}-{line}-1", po, line, first_receipt),
                (f"GR-{index}-{line}-2", po, line, received - first_receipt),
            ])
            invoices.append((invoice, po, line, ordered, invoice_price))
            outcomes[str(line)] = {"short_quantity": short, "unit_difference_cents": difference}
        expected[invoice] = outcomes

    files = {
        "purchase_orders.csv": (("po", "line", "sku", "qty", "unit_net"), orders),
        "receipts.csv": (("receipt", "po", "line", "qty"), receipts),
        "invoices.csv": (("invoice", "po", "line", "qty", "unit_net"), invoices),
    }
    incoming = directory / "incoming"
    incoming.mkdir(exist_ok=True)
    for name, (fields, rows) in files.items():
        with (incoming / name).open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(fields)
            writer.writerows(rows)
    (directory / "expected.json").write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--invoices", type=int, default=240)
    args = parser.parse_args()
    if args.invoices < 1:
        parser.error("Use at least one invoice.")
    build_batch(args.directory, args.invoices)


if __name__ == "__main__":
    main()
