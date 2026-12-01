"""Check a normalized export from a scheduling app against independent input fixtures."""

import argparse
import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path


def read_rows(path):
    rows = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            identifier = row["id"]
            if not identifier or identifier in rows:
                raise ValueError(f"Missing or duplicate id in {path}: {identifier!r}")
            rows[identifier] = row
    return rows


def minutes(row, minute_key, hour_key):
    value = Decimal(row[minute_key]) if minute_key in row else Decimal(row[hour_key]) * 60
    if not value.is_finite() or value < 0:
        raise ValueError(f"Invalid time in {row['id']}: {value}")
    return value


def unavailable_intervals(equipment, blackouts):
    by_machine = defaultdict(list)
    for row in blackouts.values():
        start = minutes(row, "start_minutes", "start")
        end = minutes(row, "end_minutes", "end")
        machine = row["machine"]
        if machine not in equipment or start >= end:
            raise ValueError(f"Invalid unavailable interval: {row['id']}")
        by_machine[machine].append((start, end))
    return by_machine


def check(equipment, routes, plan, *, shift=None, pending=None, blackouts=None):
    if shift is not None and not 0 <= shift[0] < shift[1] <= 1440:
        raise ValueError("Use a same-day shift range in minutes from midnight.")
    pending = pending or {}
    unavailable = unavailable_intervals(equipment, blackouts or {})
    errors = [f"Unknown operation {identifier}" for identifier in (plan.keys() | pending.keys()) - routes.keys()]
    errors.extend(f"Assigned and pending: {identifier}" for identifier in plan.keys() & pending.keys())
    intervals = {}
    for identifier, row in plan.items():
        start = minutes(row, "start_minutes", "start")
        end = minutes(row, "end_minutes", "end")
        intervals[identifier] = (row["machine"], start, end)
    busy = defaultdict(list)
    late = set()
    pending_orders = set()
    for identifier, operation in routes.items():
        assignment = intervals.get(identifier)
        if assignment is None:
            if identifier not in pending:
                errors.append(f"Missing {identifier}")
            else:
                pending_orders.add(operation["job"])
                if not (pending[identifier].get("reason") or "").strip():
                    errors.append(f"Pending without a reason: {identifier}")
                if operation["machine"]:
                    errors.append(f"Changed a committed assignment: {identifier}")
            continue
        machine, start, end = assignment
        resource = equipment.get(machine)
        if resource is None or resource["status"] != "可用" or resource["kind"] != operation["capability"]:
            errors.append(f"{identifier} uses an unavailable or incompatible machine: {machine}")
        if any(start < until and since < end for since, until in unavailable.get(machine, ())):
            errors.append(f"{identifier} overlaps an unavailable interval on {machine}")
        if end <= start or end - start != minutes(operation, "duration_minutes", "hours"):
            errors.append(f"Incorrect duration for {identifier}")
        if shift is not None:
            day = start // 1440 * 1440
            if start < day + shift[0] or end > day + shift[1]:
                errors.append(f"{identifier} is outside the shift window")
        if operation["machine"] and (machine, start) != (
                operation["machine"], minutes(operation, "start_minutes", "start")):
            errors.append(f"Changed a committed assignment: {identifier}")
        for predecessor in filter(None, operation["after"].split("|")):
            if predecessor not in routes or predecessor not in intervals or intervals[predecessor][2] > start:
                errors.append(f"{identifier} starts before {predecessor} is complete")
        if end > minutes(operation, "due_minutes", "due"):
            late.add(operation["job"])
        busy[machine].append((start, end, identifier))
    for machine, assignments in busy.items():
        previous = None
        for start, end, identifier in sorted(assignments):
            if previous and previous[0] > start:
                errors.append(f"{machine} has overlapping operations: {previous[1]} and {identifier}")
            if not previous or end > previous[0]:
                previous = end, identifier
    return {"operations": len(routes), "assigned": len(routes.keys() & plan.keys()),
            "pending": len((routes.keys() & pending.keys()) - plan.keys()),
            "pending_orders": sorted(pending_orders), "late_orders": sorted(late), "errors": sorted(errors)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("equipment", "routes", "plan"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--shift-minutes", nargs=2, type=int, metavar=("START", "END"),
                        help="Same-day shift bounds, repeated each day from midnight.")
    parser.add_argument("--pending", type=Path, help="Explicit pending operations as id,reason CSV.")
    parser.add_argument("--blackouts", type=Path,
                        help="Unavailable intervals as id,machine,start_minutes,end_minutes CSV.")
    args = parser.parse_args()
    report = check(read_rows(args.equipment), read_rows(args.routes), read_rows(args.plan),
                   shift=args.shift_minutes, pending=read_rows(args.pending) if args.pending else None,
                   blackouts=read_rows(args.blackouts) if args.blackouts else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(bool(report["errors"]))
