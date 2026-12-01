"""Discover Agent Skills from Ergon and the project, then load them on demand."""
import re
from pathlib import Path

import yaml

from .apps import source_path

BUNDLE = Path(__file__).resolve().parents[1] / ".agents" / "skills"
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def metadata(source, expected=None):
    frontmatter = re.match(r"\A---\r?\n(.+?)\r?\n---(?:\r?\n|$)", source, re.S)
    if not frontmatter:
        raise ValueError("SKILL.md is missing YAML frontmatter.")
    try:
        values = yaml.safe_load(frontmatter[1])
    except yaml.YAMLError as exc:
        raise ValueError("Invalid YAML in SKILL.md.") from exc
    if not isinstance(values, dict):
        raise ValueError("SKILL.md frontmatter must be a mapping.")
    name, description = values.get("name"), values.get("description")
    if (not isinstance(name, str) or not NAME.fullmatch(name) or len(name) > 64
            or (expected is not None and name != expected) or not isinstance(description, str)
            or not description.strip() or len(description) > 1024):
        raise ValueError("The skill needs a name matching its directory and a short description.")
    return {"name": name, "description": description.strip()}


class Skills:
    def __init__(self, workspace, ref):
        self.workspace, self.ref = workspace, ref
        self.entries = {}
        for path in sorted(BUNDLE.glob("*/SKILL.md")):
            self.add(path.read_text(), path.parent.name, path.parent)
        if workspace:
            for filename in workspace.files(ref):
                parts = filename.split("/")
                if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
                    self.add(workspace.get(ref, filename), parts[1], None)

    def add(self, source, name, folder):
        try:
            info = metadata(source, name)
        except ValueError:
            return
        self.entries[name] = (info, folder)

    def catalog(self):
        return [self.entries[name][0] for name in sorted(self.entries)]

    def read(self, name, resource="SKILL.md"):
        if name not in self.entries:
            raise ValueError("Skill not found.")
        resource = source_path(resource)
        folder = self.entries[name][1]
        if folder:
            base = folder.resolve()
            path = (base / resource).resolve()
            if not path.is_relative_to(base) or not path.is_file():
                raise ValueError("Resource not found. Read SKILL.md for the available resource links.")
            try:
                content = path.read_text()
            except UnicodeDecodeError as exc:
                raise ValueError("This skill resource is binary.") from exc
        else:
            content = self.workspace.get(self.ref, f"skills/{name}/{resource}")
        return {"name": name, "resource": resource, "content": content}
