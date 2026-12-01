"""Score normalized image annotations against the independent camera fixture."""

import argparse
import json
import math
import re
from pathlib import Path


def frames(rows, *, match_source=False, complete_only=False):
    result = {}
    for row in rows:
        image = row["image"]
        if not isinstance(image, str) or not image or image in result:
            raise ValueError(f"Missing or duplicate image: {image!r}")
        boxes = row["boxes"]
        for box in boxes:
            coords = box["xywh"]
            if (len(coords) != 4 or any(type(n) not in (float, int) or not math.isfinite(n) for n in coords)
                    or min(coords[:2]) < 0 or min(coords[2:]) <= 0 or type(box["truncated"]) is not bool):
                raise ValueError(f"Invalid box in {image}: {box!r}")
        digest = row.get("sha256")
        if match_source and (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError(f"Missing or invalid source SHA-256 for {image}")
        result[image] = (digest, [box for box in boxes if not box["truncated"]] if complete_only else boxes)
    return result


def overlap(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    w = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    h = max(0, min(ay + ah, by + bh) - max(ay, by))
    intersection = w * h
    return intersection / (aw * ah + bw * bh - intersection)


def match(expected, actual, threshold):
    candidates = []
    for target in expected:
        eligible = [
            (overlap(target["xywh"], box["xywh"]), index)
            for index, box in enumerate(actual) if box["truncated"] == target["truncated"]
        ]
        candidates.append([index for score, index in sorted(eligible, reverse=True) if score >= threshold])
    assigned = {}

    def assign(reference, seen):
        for detected in candidates[reference]:
            if detected in seen:
                continue
            seen.add(detected)
            if detected not in assigned or assign(assigned[detected], seen):
                assigned[detected] = reference
                return True
        return False

    for reference in range(len(expected)):
        assign(reference, set())
    return len(assigned)


def check(reference, submission, threshold, *, match_source=False, complete_only=False):
    expected = frames(reference, match_source=match_source, complete_only=complete_only)
    actual = frames(submission, match_source=match_source)
    details = []
    for image in sorted(expected.keys() | actual.keys()):
        expected_sha, truth = expected.get(image, (None, []))
        actual_sha, boxes = actual.get(image, (None, []))
        found = match(truth, boxes, threshold)
        details.append({
            "image": image, "missing_frame": image not in actual, "unexpected_frame": image not in expected,
            "matched": found, "missing_boxes": len(truth) - found, "extra_boxes": len(boxes) - found,
        })
        if match_source:
            details[-1]["wrong_source"] = image in expected and image in actual and expected_sha != actual_sha
    passed = sum(not any(row.get(key) for key in (
                     "missing_frame", "unexpected_frame", "missing_boxes", "extra_boxes", "wrong_source"))
                 for row in details)
    return {"minimum_iou": threshold, "passed_frames": passed, "total_frames": len(details),
            "passed": passed == len(details), "frames": details}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("submission", type=Path, help="JSON list of image names and boxes with xywh and truncated fields")
    parser.add_argument("--iou", type=float, default=0.85)
    parser.add_argument("--match-source", action="store_true", help="Require matching source SHA-256 for each frame.")
    parser.add_argument("--complete-only", action="store_true", help="Score only complete reference objects.")
    args = parser.parse_args()
    if not 0 < args.iou <= 1:
        parser.error("iou must be greater than 0 and at most 1")
    result = check(json.loads(args.reference.read_text()), json.loads(args.submission.read_text()), args.iou,
                   match_source=args.match_source, complete_only=args.complete_only)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
