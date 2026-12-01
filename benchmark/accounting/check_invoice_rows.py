"""Compare independently normalized invoice lines with the source sheets."""

import argparse
from collections import Counter
import csv
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path


FIELDS = ("invoice", "po", "line", "qty", "unit_net")


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if not set(FIELDS).issubset(reader.fieldnames or ()):
            raise ValueError(f"{path.name} must include {', '.join(FIELDS)}.")
        rows = Counter()
        for row in reader:
            invoice, order, line, quantity, unit_price = (row[key].strip() for key in FIELDS)
            quantity, unit_price = Decimal(quantity), Decimal(unit_price)
            if not invoice or not order or int(line) < 1 or not all(
                number.is_finite() for number in (quantity, unit_price)
            ):
                raise ValueError(f"Invalid invoice row ending at line {reader.line_num} of {path.name}.")
            rows[invoice, order, int(line), quantity, unit_price] += 1
        return rows


def describe(counts):
    return [
        {**dict(zip(FIELDS, (invoice, order, line, str(quantity), str(unit_price)))), "count": count}
        for (invoice, order, line, quantity, unit_price), count in sorted(counts.items())
    ]


def compare(source, imported):
    missing = source - imported
    extra = imported - source
    return {"source_count": source.total(), "imported_count": imported.total(),
            "missing": describe(missing), "unexpected": describe(extra), "passed": not (missing or extra)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("imported", type=Path, help="CSV with one row for each saved invoice line")
    args = parser.parse_args()
    try:
        report = compare(read_rows(args.source), read_rows(args.imported))
    except (OSError, ValueError, InvalidOperation, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
