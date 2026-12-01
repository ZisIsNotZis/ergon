"""Open real poster and lobby screen downloads and check the supplied event facts."""

import argparse
import json
from pathlib import Path
import re
from xml.etree import ElementTree

import pymupdf

SVG_DIMENSION = re.compile(r"^(\d+(?:\.\d+)?)(mm|cm|in|pt)$")
SVG_PIXEL = re.compile(r"^(\d+(?:\.\d+)?)(?:px)?$")
UNIT_MM = {"mm": 1, "cm": 10, "in": 25.4, "pt": 25.4 / 72}


def normalize(text):
    return re.sub(r"\s+", "", text).casefold()


def missing_text(text, expected):
    normalized = normalize(text)
    return [value for value in expected if normalize(value) not in normalized]


def inspect_export(path, expected, margin=0):
    with pymupdf.open(path) as document:
        if len(document) != 1:
            raise ValueError(f"{path.name} should contain one page or canvas.")
        page = document[0]
        bounds = page.rect
        text = page.get_text()
        result = {
            "file": path.name,
            "canvas": [bounds.width, bounds.height],
            "missing_visible_text": missing_text(text, expected),
            "text": text.strip(),
        }
        if margin:
            inset_x, inset_y = bounds.width * margin, bounds.height * margin
            safe_area = pymupdf.Rect(bounds.x0 + inset_x, bounds.y0 + inset_y,
                                     bounds.x1 - inset_x, bounds.y1 - inset_y)
            result["missing_from_safe_area"] = missing_text(page.get_text(clip=safe_area), expected)
        return result


def print_size_mm(path, canvas):
    if path.suffix.lower() == ".pdf":
        return [size * UNIT_MM["pt"] for size in canvas]
    if path.suffix.lower() != ".svg":
        return None
    root = ElementTree.parse(path).getroot()
    sizes = [SVG_DIMENSION.fullmatch(root.get(axis, "").strip()) for axis in ("width", "height")]
    if all(sizes):
        return [float(match[1]) * UNIT_MM[match[2]] for match in sizes]
    return None


def screen_size_px(path):
    if path.suffix.casefold() == ".svg":
        root = ElementTree.parse(path).getroot()
        sizes = [SVG_PIXEL.fullmatch(root.get(axis, "").strip()) for axis in ("width", "height")]
        if all(sizes):
            return [float(match[1]) for match in sizes]
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("poster", type=Path)
    parser.add_argument("screen", type=Path)
    parser.add_argument("--title", default="书页修补室")
    parser.add_argument("--date", default="12月12日")
    parser.add_argument("--time", default="14:00")
    parser.add_argument("--venue", default="南岸社区图书馆")
    parser.add_argument("--place", default="二楼工坊")
    parser.add_argument("--booking", default="报名免费")
    parser.add_argument("--print-mm", nargs=2, type=float, metavar=("WIDTH", "HEIGHT"),
                        help="Check physical print dimensions when confirmed.")
    parser.add_argument("--screen-safe-margin", type=float, default=0, metavar="FRACTION",
                        help="Fraction trimmed from each screen edge, for example 0.05.")
    parser.add_argument("--screen-px", nargs=2, type=int, metavar=("WIDTH", "HEIGHT"),
                        help="Verify the intrinsic pixel dimensions of an SVG intended for a specified display.")
    args = parser.parse_args()
    if not 0 <= args.screen_safe_margin < 0.5:
        parser.error("Use a screen margin between 0 and 0.5.")
    if args.screen_px and min(args.screen_px) < 1:
        parser.error("Screen dimensions must be positive.")
    expected = (args.title, args.date, args.time, args.venue, args.place, args.booking)
    try:
        poster = inspect_export(args.poster, expected)
        screen = inspect_export(args.screen, expected, args.screen_safe_margin)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    pw, ph = poster["canvas"]
    sw, sh = screen["canvas"]
    results = {
        "poster_portrait": ph > pw > 0,
        "screen_16_by_9": sh > 0 and abs(sw / sh - 16 / 9) < 0.005,
        "event_facts_in_both": all(not item["missing_visible_text"] for item in (poster, screen)),
    }
    if args.print_mm:
        size = print_size_mm(args.poster, poster["canvas"])
        poster["physical_mm"] = size
        results["confirmed_print_size"] = size is not None and all(
            abs(actual - expected) < 1 for actual, expected in zip(size, args.print_mm))
    if args.screen_safe_margin:
        results["screen_facts_in_safe_area"] = not screen["missing_from_safe_area"]
    if args.screen_px:
        screen["intrinsic_pixels"] = screen_size_px(args.screen)
        results["confirmed_screen_size"] = screen["intrinsic_pixels"] == args.screen_px
    print(json.dumps({"checks": results, "poster": poster, "screen": screen},
                     indent=2, ensure_ascii=False))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
