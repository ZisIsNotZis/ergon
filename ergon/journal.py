"""Read and append JSONL records without rewriting completed rows."""
import json
import os
import time


def events(path):
    try:
        with path.open("rb") as stream:
            rows = []
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                try:
                    rows.append(json.loads(line))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
            return rows
    except FileNotFoundError:
        return []


def append(path, event, **fields):
    row = {"event": event, "time": time.time(), **fields}
    with path.open("ab+") as stream:
        stream.seek(0, 2)
        if stream.tell():
            stream.seek(-1, 2)
            if stream.read(1) != b"\n":
                # Finish an interrupted write without making it a replayable event.
                stream.write(b"\0\n")
        stream.write((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
        stream.flush()
        os.fsync(stream.fileno())
    return row
