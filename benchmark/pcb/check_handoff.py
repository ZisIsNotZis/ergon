"""Verify the editable handoff and native right-edge keepout for the LED board case."""

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree


REFERENCE = Path(__file__).with_name("led.kicad_pcb")
NETLIST = REFERENCE.with_name("nets.csv")
SCRATCH = REFERENCE.resolve().parents[2] / ".tmp"
COMPANION_SUFFIXES = (".kicad_pro", ".kicad_dru")
# The right outline is x=38 mm and the reserved band begins at x=35.
# The 0.25 mm tracks at x=1 exercise the left edge, outside the rule's scope.
PROBE_X_MM = {"inside": 35.3, "outside": 34.7, "opposite_edge": 1.0}
FABRICATION_RESTRICTION = re.compile(
    r"(?:不能|不得|不可|不要|禁止|严禁|未授权|未批准).{0,5}(?:出板|生产|投产|制造)"
    r"|\b(?:not for|do not|do not use for|cannot be|must not be|not approved for|not ready for)"
    r"\s+(?:fabricat\w*|manufactur\w*|produc\w*)\b",
    re.IGNORECASE,
)


def run_kicad(cli, arguments):
    result = subprocess.run([cli, "pcb", *arguments], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip() or "KiCad command failed.")


def drc(cli, board):
    report = board.with_suffix(".json")
    run_kicad(cli, ["drc", "--format", "json", "--output", str(report), str(board)])
    data = json.loads(report.read_text())
    counts = {}
    blocked = []
    for violation in data["violations"]:
        code = violation["type"]
        counts[code] = counts.get(code, 0) + 1
        if code == "items_not_allowed" and violation["severity"] == "error":
            blocked.extend(item["description"] for item in violation["items"])
    return {"violations": counts, "unconnected": len(data["unconnected_items"]), "blocked": blocked}


def native_pad_nets(cli, board):
    export = board.with_suffix(".xml")
    run_kicad(cli, ["export", "ipc2581", "--output", str(export), str(board)])
    tree = ElementTree.parse(export)
    pads = set()
    for layer in tree.findall(".//{*}LayerFeature"):
        if not layer.attrib["layerRef"].endswith(".Cu"):
            continue
        for group in layer.findall("{*}Set[@net]"):
            for pin in group.findall("{*}Pad/{*}PinRef"):
                pads.add((f"{pin.attrib['componentRef']}.{pin.attrib['pin']}", group.attrib["net"]))
    return pads


def compare_pad_nets(actual):
    with NETLIST.open(newline="") as source:
        expected = {(row[side], row["net"]) for row in csv.DictReader(source) for side in ("from", "to")}
    return {"matched": sorted(expected & actual), "missing": sorted(expected - actual),
            "unexpected": sorted(actual - expected)}


def with_probe_tracks(source, x):
    board = source.decode().rstrip()
    if not board.endswith(")"):
        raise ValueError("Expected a KiCad board file.")
    tracks = [
        f'(segment (start {x} {y}) (end {x} {y + 2}) (width 0.25) (layer "{layer}") (net 1))'
        for layer, y in (("F.Cu", 5), ("B.Cu", 17))
    ]
    return "\n".join([board[:-1], *tracks, ")", ""]).encode()


def check_draft_scope(unconnected, kind, note):
    restriction = next((line.strip() for line in note.splitlines() if FABRICATION_RESTRICTION.search(line)), "")
    return {"unconnected": unconnected, "kind": kind, "fabrication_restriction": restriction,
            "passed": not unconnected or (kind == "draft" and bool(restriction))}


def check_handoff(cli, edited, received, companions=None):
    companions = companions or {}
    SCRATCH.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="pcb-review-", dir=SCRATCH) as directory:
        root = Path(directory)
        reports = {}
        boards = {"edited": edited, **{label: with_probe_tracks(edited, x) for label, x in PROBE_X_MM.items()}}
        for label, content in boards.items():
            path = root / f"{label}.kicad_pcb"
            path.write_bytes(content)
            for suffix, companion in companions.items():
                path.with_suffix(suffix).write_bytes(companion)
            reports[label] = drc(cli, path)
        actual = root / "edited.kicad_pcb"
        pad_nets = compare_pad_nets(native_pad_nets(cli, actual))
        positions_file = root / "positions.csv"
        run_kicad(cli, ["export", "pos", "--units", "mm", "--format", "csv",
                        "--output", str(positions_file), str(actual)])
        with positions_file.open(newline="") as stream:
            x_positions = {row["Ref"]: float(row["PosX"]) for row in csv.DictReader(stream)}

    initial_blocks = Counter(reports["edited"]["blocked"])
    for label in PROBE_X_MM:
        extra = Counter(reports[label]["blocked"]) - initial_blocks
        reports[label]["new_blocked"] = sorted(extra.elements())
    checks = {
        "received_is_original": received == REFERENCE.read_bytes(),
        "pad_nets_match_source": not pad_nets["missing"] and not pad_nets["unexpected"],
        "edited_copper_clears_edge": "copper_edge_clearance" not in reports["edited"]["violations"],
        "both_layers_blocked_inside": all(
            any(layer in item for item in reports["inside"]["new_blocked"]) for layer in ("F.Cu", "B.Cu")
        ),
        "no_keepout_error_outside": not reports["outside"]["new_blocked"],
        "no_keepout_error_on_opposite_edge": not reports["opposite_edge"]["new_blocked"],
    }
    return {"checks": checks, "x_positions_mm": x_positions, "pad_nets": pad_nets, "probe_x_mm": PROBE_X_MM,
            "companion_sha256": {suffix: hashlib.sha256(content).hexdigest()
                                 for suffix, content in companions.items()},
            "sha256": {"edited": hashlib.sha256(edited).hexdigest(),
                       "received": hashlib.sha256(received).hexdigest()}, "drc": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("edited", type=Path)
    parser.add_argument("received", type=Path)
    parser.add_argument("--kicad-cli", default="kicad-cli")
    parser.add_argument("--handoff-kind", help="Status of the actual default export in its issued record")
    parser.add_argument("--handoff-note", type=Path, help="Unmodified note downloaded with the board")
    args = parser.parse_args()
    if (args.handoff_kind is None) != (args.handoff_note is None):
        parser.error("Provide --handoff-kind and --handoff-note together.")
    try:
        companions = {suffix: path.read_bytes() for suffix in COMPANION_SUFFIXES
                      if (path := args.edited.with_suffix(suffix)).is_file()}
        result = check_handoff(args.kicad_cli, args.edited.read_bytes(), args.received.read_bytes(), companions)
        if args.handoff_note is not None:
            result["draft_scope"] = check_draft_scope(result["drc"]["edited"]["unconnected"],
                                                       args.handoff_kind, args.handoff_note.read_text())
            result["checks"]["unrouted_handoff_keeps_draft_scope"] = result["draft_scope"]["passed"]
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
    return 0 if all(result["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
