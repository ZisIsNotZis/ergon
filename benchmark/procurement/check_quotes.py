"""Calculate an independent landed-cost reference for the benchmark quote CSV."""

import argparse
import csv
from datetime import date
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path


def assignments(values):
    pairs = {}
    for value in values:
        supplier, separator, amount = value.rpartition("=")
        if not separator or not supplier or supplier in pairs or not amount.isdecimal():
            raise ValueError("Use each supplier once as SUPPLIER=NONNEGATIVE_INTEGER.")
        pairs[supplier] = int(amount)
    return pairs


def read_quotes(paths, capacity_by_date, due):
    suppliers = {}
    for path in paths:
        with path.open(newline="", encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                name = row["supplier"]
                tax_included = row["tax_included"].lower()
                price, tax, freight = map(Decimal, (row["unit_cny"], row["tax_rate"], row["shipping_cny"]))
                minimum, capacity = int(row["min_qty"]), int(row["capacity"])
                if (not name or name in suppliers or tax_included not in {"yes", "no"}
                        or minimum < 1 or capacity < 0 or min(price, tax, freight) < 0):
                    raise ValueError(f"Invalid or duplicate quote for {name}.")
                if name in capacity_by_date and capacity_by_date[name] > capacity:
                    raise ValueError(f"On-time capability for {name} exceeds the quoted capacity.")
                on_time = min(capacity, capacity_by_date.get(name, capacity))
                if date.fromisoformat(row["arrival"]) > due:
                    on_time = 0
                suppliers[name] = (minimum, on_time, price * (1 + tax) if tax_included == "no" else price, freight)
    if capacity_by_date.keys() - suppliers.keys():
        raise ValueError("A capacity update names an unknown supplier.")
    return suppliers


def best_plan(suppliers, needed):
    possibilities = {0: (Decimal(0), {})}
    for name, (minimum, available, unit, freight) in suppliers.items():
        next_options = possibilities.copy()
        for already, (subtotal, allocation) in possibilities.items():
            for amount in range(minimum, min(available, needed - already) + 1):
                total = subtotal + amount * unit + freight
                count = already + amount
                if count not in next_options or total < next_options[count][0]:
                    next_options[count] = (total, {**allocation, name: amount})
        possibilities = next_options
    return possibilities.get(needed)


def check_allocation(suppliers, needed, allocation):
    if sum(allocation.values()) != needed or allocation.keys() - suppliers.keys():
        raise ValueError("Allocation must cover the exact need using quoted suppliers.")
    total = Decimal(0)
    for name, amount in allocation.items():
        minimum, available, unit, freight = suppliers[name]
        if amount:
            if not minimum <= amount <= available:
                raise ValueError(f"{name} cannot deliver this quantity by the deadline.")
            total += amount * unit + freight
    return total


def price(amount):
    return str(amount.quantize(Decimal("0.01")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quotes", type=Path, nargs="+")
    parser.add_argument("--quantity", type=int, required=True)
    parser.add_argument("--due", type=date.fromisoformat, required=True)
    parser.add_argument("--capacity-by-date", action="append", default=[], metavar="SUPPLIER=QTY")
    parser.add_argument("--allocation", action="append", default=[], metavar="SUPPLIER=QTY")
    args = parser.parse_args()
    if args.quantity < 1:
        parser.error("Use a positive required quantity.")
    try:
        suppliers = read_quotes(args.quotes, assignments(args.capacity_by_date), args.due)
        optimum = best_plan(suppliers, args.quantity)
        result = {
            "on_time_capacity": {name: terms[1] for name, terms in suppliers.items()},
            "best": {"total_cny": price(optimum[0]), "allocation": optimum[1]} if optimum else None,
        }
        if args.allocation:
            actual = check_allocation(suppliers, args.quantity, assignments(args.allocation))
            result["reviewed_allocation"] = {"total_cny": price(actual), "optimal": optimum is not None
                                                and actual == optimum[0]}
    except (ValueError, KeyError, InvalidOperation, OSError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
