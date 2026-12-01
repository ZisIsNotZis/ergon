"""Independently check an exported line route against the benchmark enclosure."""

import argparse
import json
import math
from pathlib import Path


def clips_box(start, end, low, high):
    entry, exit_ = 0.0, 1.0
    for first, last, lower, upper in zip(start, end, low, high):
        change = last - first
        if change == 0:
            if not lower <= first <= upper:
                return False
            continue
        inbound, outbound = sorted(((lower - first) / change, (upper - first) / change))
        entry, exit_ = max(entry, inbound), min(exit_, outbound)
        if entry > exit_:
            return False
    return True


def distance_to_segment(point, start, end):
    direction = tuple(last - first for first, last in zip(start, end))
    length_squared = sum(delta ** 2 for delta in direction)
    if length_squared == 0:
        return math.dist(point, start)
    projection = sum((value - first) * delta for value, first, delta in zip(point, start, direction))
    fraction = min(1.0, max(0.0, projection / length_squared))
    return math.dist(point, [first + fraction * delta for first, delta in zip(start, direction)])


def check_route(scene, reference, points, disabled, tolerance):
    if (not isinstance(points, list) or len(points) < 2
            or any(not isinstance(point, list) or len(point) != 3
                   or any(type(value) not in {int, float} or not math.isfinite(value) for value in point)
                   for point in points)):
        raise ValueError("Provide at least two finite points with three coordinates each.")
    segments = list(zip(points, points[1:]))
    enclosure = scene["enclosure"]
    end_positions = [scene["ports"][name] for name in reference["net"].split("-")]
    actual_ends = [points[0], points[-1]]
    length = sum(math.dist(start, end) for start, end in segments)
    obstacles = [
        {"segment": index, "volume": box["id"]}
        for index, (start, end) in enumerate(segments, 1)
        for box in scene["keepouts"] if clips_box(start, end, box["min"], box["max"])
    ]
    touched = [
        name for name, position in scene["clips"].items()
        if any(distance_to_segment(position, start, end) <= tolerance for start, end in segments)
    ]
    checks = {
        "ports": any(all(math.dist(actual, expected) <= tolerance
                         for actual, expected in zip(actual_ends, orientation))
                     for orientation in (end_positions, end_positions[::-1])),
        "enclosure": all(all(low <= value <= high
                             for value, low, high in zip(point, enclosure["min"], enclosure["max"]))
                         for point in points),
        "max_length": length <= reference["maxLength"],
        "no_service_interference": not obstacles,
        "has_active_clip": any(name not in disabled for name in touched),
        "no_disabled_clips": not any(name in disabled for name in touched),
    }
    return {"checks": checks, "length_mm": round(length, 3),
            "clips": touched, "keepout_crossings": obstacles}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("route", type=Path, help="JSON point list or object containing points.")
    parser.add_argument("--scene", type=Path, default=Path(__file__).with_name("scene.json"))
    parser.add_argument("--route-id", default="H1")
    parser.add_argument("--disabled", action="append", default=[], help="Clip unavailable in this stage.")
    parser.add_argument("--tolerance", type=float, default=0.1, help="Port and clip matching tolerance in mm.")
    args = parser.parse_args()
    try:
        if not math.isfinite(args.tolerance) or args.tolerance < 0:
            raise ValueError("Use a nonnegative finite tolerance.")
        scene = json.loads(args.scene.read_text())
        reference = next((row for row in scene["routes"] if row["id"] == args.route_id), None)
        if reference is None:
            raise ValueError("The reference route was not found in the scene.")
        if set(args.disabled) - scene["clips"].keys():
            raise ValueError("A disabled clip is not in the scene.")
        data = json.loads(args.route.read_text())
        points = data["points"] if isinstance(data, dict) else data
        result = check_route(scene, reference, points, set(args.disabled), args.tolerance)
    except (KeyError, OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
    return 0 if all(result["checks"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
