"""Create repeatable synthetic camera frames and separate reference labels."""

import argparse
import hashlib
import json
import random
import struct
import zlib
from pathlib import Path


WIDTH, HEIGHT = 352, 240
FRAMES_PER_BATCH = 11


def chunk(name, data):
    payload = name + data
    return struct.pack(">I", len(data)) + payload + struct.pack(">I", zlib.crc32(payload))


def render(path, seed, boxes):
    rng = random.Random(seed)
    scanlines = bytearray()
    for y in range(HEIGHT):
        scanlines.append(0)
        for x in range(WIDTH):
            shade = (x + y) // 25 + rng.randrange(-5, 6)
            color = (42 + shade, 48 + shade, 58 + shade)
            if 12 < x < 340 and 8 < y < 226:
                tone = 12 if y % 27 < 2 else 0
                color = tuple(c + 13 + tone for c in color)
            for left, top, right, bottom in boxes:
                if left <= x < right and top <= y < bottom:
                    seam = 18 if abs(y - (top + bottom) // 2) < 2 else 0
                    highlight = 18 if x - left < 5 or y - top < 5 else 0
                    delta = shade - seam + highlight
                    color = (140 + delta, 88 + delta, 45 + delta)
                    if left + 14 < x < left + 33 and top + 12 < y < top + 26:
                        color = (190 + shade, 186 + shade, 168 + shade)
            scanlines.extend(color)
    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                     + chunk(b"IDAT", zlib.compress(scanlines, 8)) + chunk(b"IEND", b""))


def batch(root, count, seed, first_frame=1):
    incoming = root / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    candidates, reference = [], []
    rng = random.Random(seed)
    for i in range(count):
        dx, dy = rng.randrange(-8, 9), rng.randrange(-8, 9)
        boxes = [(27 + dx, 33 + dy, 127 + dx, 112 + dy),
                 (152 - dx, 55 + dy, 251 - dx, 121 + dy)]
        if i % 3 == 1:
            boxes += [(60 - dx, 140, 167 - dx, 216), (295, 154, 383, 246)]
        if i % 5 == 2:
            boxes = []
        if i % 4 == 3:
            boxes = [(35, 35, 147, 125), (145, 130, 248, 227)]
        name = f"tray-shift-{first_frame + i:02d}.png"
        image = incoming / name
        render(image, seed + i, boxes)
        labels = []
        for left, top, right, bottom in boxes:
            bounds = (max(0, left), max(0, top), min(WIDTH, right), min(HEIGHT, bottom))
            x1, y1, x2, y2 = bounds
            labels.append({"xywh": [x1, y1, x2 - x1, y2 - y1],
                           "truncated": bounds != (left, top, right, bottom)})
        frames = [{**label, "xywh": [label["xywh"][0] + 2, *label["xywh"][1:]]} for label in labels[:2]]
        if not labels:
            frames.append({"xywh": [18, 20, 65, 58], "truncated": False})
        candidates.append({"image": name, "boxes": frames})
        reference.append({"image": name, "sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
                          "boxes": labels})
    (incoming / "candidate-batch.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2))
    (root / "reference-labels.json").write_text(json.dumps(reference, ensure_ascii=False, indent=2))
    return reference


def generate(root, count, seed):
    if count <= FRAMES_PER_BATCH:
        return batch(root, count, seed)
    reference = []
    for offset in range(0, count, FRAMES_PER_BATCH):
        number = offset // FRAMES_PER_BATCH + 1
        folder = root / f"batch-{number:03d}"
        reference.extend(batch(folder, min(count - offset, FRAMES_PER_BATCH), seed + offset, offset + 1))
    (root / "reference-labels.json").write_text(json.dumps(reference, ensure_ascii=False, indent=2))
    return reference


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--count", type=int, default=8)
    parser.add_argument("--seed", type=int, default=319)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("count must be positive")
    generate(args.directory, args.count, args.seed)


if __name__ == "__main__":
    main()
