"""Artifact references shared by Ergon and workspace Python."""

import hashlib
import os
import re
from pathlib import Path

ARTIFACT = re.compile(r"\w[\w .()+-]{0,150}")
ARTIFACT_NAME = re.compile(r"[a-f0-9]{32}-" + ARTIFACT.pattern)


def artifact_path(name: str, content: bytes) -> str:
    """Return the reference for the exact bytes written to /out/name."""
    if not ARTIFACT.fullmatch(name):
        raise ValueError("Save a regular deliverable directly under /out with a readable file name.")
    digest = hashlib.sha256(content).hexdigest()[:32]
    return f"artifacts/{digest}-{name}"


def write_artifact(name: str, content: bytes) -> str:
    """Write exact deliverable bytes to /out and return their record reference."""
    reference = artifact_path(name, content)
    (Path(os.environ.get("ERGON_OUT", "/out")) / name).write_bytes(content)
    return reference
