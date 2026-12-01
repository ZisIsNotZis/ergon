"""Portable, dependency-checked workspace, skill and tool packages."""
import ast
import json
import re
import tempfile
import zipfile
from io import BytesIO
from pathlib import PurePosixPath, Path
from uuid import uuid4

from . import native
from .apps import Workspaces, source_path, atomic
from .engine import compact_json
from .ergon_artifacts import ARTIFACT_NAME
from .session import Session
from .skills import metadata

FORMAT = "ergon/1"
LIMIT = 48 * 1024 * 1024
TOOL_ENTRY = re.compile(r"scripts/.+\.py")


def decode_json(content, label):
    try:
        return json.loads(content)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{label} is not valid JSON.") from exc


def declarations(files):
    if "portable.json" not in files:
        return {}
    export = decode_json(files["portable.json"], "portable.json")
    if not isinstance(export, dict) or any(not isinstance(item, dict) or set(item) - {"files", "external", "args", "params"}
            for item in export.values()):
        raise ValueError("Key portable.json by entry name and use files, external, args, or params.")
    for item in export.values():
        for key in ("files", "external"):
            if not isinstance(item.get(key, []), list) or any(not isinstance(value, str) for value in item.get(key, [])):
                raise ValueError("Dependency declarations must contain lists of strings.")
        for key in ("args", "params"):
            if not isinstance(item.get(key, {}), dict):
                raise ValueError("Example arguments must be objects.")
    return export


def local_reference(owner, ref, files):
    path = PurePosixPath(ref)
    if path.is_absolute():
        if ref.startswith("/app/"):
            return source_path(ref.removeprefix("/app/"))
        raise ValueError(f"{owner} uses a non-portable path: {ref}")
    segments = list(PurePosixPath(owner).parent.parts)
    for segment in path.parts:
        if segment == "..":
            if not segments:
                raise ValueError(f"{owner} references a path outside the project: {ref}")
            segments.pop()
        else:
            segments.append(segment)
    candidate = source_path("/".join(segments))
    return candidate if candidate in files or ref not in files else ref


def references(name, files):
    parts = name.split("/", 2)
    if len(parts) == 3 and parts[0] == "tools":
        prefix, local = native.operation_source(files, parts[1])
        if prefix:
            yield from (prefix + reference for reference in references(parts[2], local))
            return
    text = files[name]
    if name.endswith(".md"):
        source = text.decode()
        for value in re.findall(r"!?\[[^\]]*\]\(<?([^\s)>]+)>?(?:\s+[^)]*)?\)", source):
            if not value.startswith(("#", "https://", "http://", "mailto:")):
                yield local_reference(name, value.split("#", 1)[0], files)
        for value in re.findall(r"`((?:scripts|references|assets)/[A-Za-z0-9_./-]+\.[A-Za-z0-9_-]+)`", source):
            yield local_reference(name, value, files)
    if name.endswith(".py"):
        tree = ast.parse(text, filename=name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [item.name.replace(".", "/") for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                parent = list(PurePosixPath(name).parent.parts)
                level = node.level
                prefix = parent[:len(parent) - level + 1] if level else []
                module = (node.module or "").replace(".", "/")
                base = "/".join([*prefix, *([module] if module else [])])
                modules = [base] if base else []
                modules.extend("/".join(filter(None, (base, item.name))) for item in node.names if item.name != "*")
            else:
                if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and re.fullmatch(r"/app/[A-Za-z0-9_./-]+", node.value)
                        and PurePosixPath(node.value).suffix):
                    yield source_path(node.value.removeprefix("/app/"))
                continue
            for module in modules:
                parts = module.split("/")
                for index in range(1, len(parts) + 1):
                    base = "/".join(parts[:index])
                    for entry in (base + ".py", base + "/__init__.py"):
                        if entry in files:
                            yield entry


def closure(seeds, files):
    selected = set()
    stack = list(seeds)
    while stack:
        name = source_path(stack.pop())
        if name in selected:
            continue
        if name not in files:
            raise ValueError(f"Missing dependency: {name}")
        selected.add(name)
        stack.extend(references(name, files))
    return sorted(selected)


def catalog(workspace):
    info = workspace.info()
    ref = info["active"] or info["draft"]
    files = workspace.snapshot(ref)
    choices = [{"id": "workspace", "type": "workspace", "label": info["title"]}]
    for path in sorted(files):
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == "skills" and parts[-1] == "SKILL.md":
            skill = metadata(files[path].decode(), parts[1])
            choices.append({"id": "skill:" + parts[1], "type": "skill", "label": skill["name"]})
        elif TOOL_ENTRY.fullmatch(path):
            choices.append({"id": "tool:" + path, "type": "tool", "label": path})
    operations = workspace.operations(ref) if native.WEB_ENTRY in files else {}
    if not operations and native.portable_operations(files):
        operations = workspace.operation_registry(files)
    choices.extend({"id":"operation:"+name,"type":"tool","label":name} for name in operations)
    return ref, files, choices


def components(chosen, files, choices):
    config = declarations(files)
    result = []
    for choice in choices:
        identifier = choice["id"]
        if identifier not in chosen:
            continue
        definition = config.get(identifier, {})
        kind, _, entry = identifier.partition(":")
        if kind == "workspace":
            paths = sorted(files)
            closure(paths, files)
        elif kind == "skill":
            paths = closure([*definition.get("files", []), *(file for file in files
                            if file.startswith(f"skills/{entry}/"))], files)
            for skill_path in paths:
                if not skill_path.startswith(f"skills/{entry}/"):
                    raise ValueError(f"Keep the dependencies of {entry} inside its skill directory.")
        else:
            prefix, local = native.operation_source(files, entry) if kind == "operation" else ("", files)
            if prefix:
                definition = declarations(local).get(identifier, {})
            source = entry if kind == "tool" else "app.py"
            runtime_files = ["requirements.txt"] if "requirements.txt" in local else []
            paths = closure([source, *runtime_files, *definition.get("files", [])], local)
            if "portable.json" in local:
                # Only selected declarations travel with selected items.
                paths.append("portable.json")
            paths = [prefix + path for path in paths]
        result.append({**choice, "entry": entry, "files": paths, "external": definition.get("external", [])})
    if len(result) != len(set(chosen)) or not result:
        raise ValueError("Select an available workspace, skill, or tool to export.")
    return result


def verify(files, items, snapshots, scratch):
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="portable-", dir=scratch) as folder:
        store = Workspaces(Path(folder) / "workspaces")
        ws = store.create("Package verification")
        for path, payload in snapshots.items():
            match path.split("/"):
                case ["inputs", identifier]:
                    (ws.root / "inputs" / identifier).write_bytes(payload)
                case ["inputs.json"]:
                    atomic(ws.root / path, decode_json(payload, path))
                case ["artifacts", filename]:
                    directory = ws.root / "artifacts"
                    directory.mkdir(exist_ok=True)
                    (directory / filename).write_bytes(payload)
        config = declarations(files)
        for item in items:
            subset = {path: files[path] for path in item["files"]}
            if item["type"] == "skill":
                closure(subset, subset)
                metadata(files[f"skills/{item['entry']}/SKILL.md"].decode(), item["entry"])
            elif item["type"] == "workspace":
                state = decode_json(snapshots["data.json"], "Business data")["state"] if "data.json" in snapshots else None
                ws.check_files(subset, state)
            else:
                entry = item["entry"]
                definition = config.get(item["id"], {})
                if item["id"].startswith("tool:"):
                    ws.execute(subset, entry, "main", {"args": definition.get("args", {}), "state": None}, artifacts=True)
                else:
                    _, subset = native.operation_source(subset, entry)
                    definition = declarations(subset).get(item["id"], {})
                    operations = native.registry(ws.execute(subset,"app.py","_tools",{}))
                    if entry not in operations:
                        raise ValueError(f"Operation {entry} is missing from the portable backend.")
                    spec=operations[entry]
                    params=definition.get("params",{})
                    native.validate_input(entry,spec["input_schema"],params)
                    state=ws.execute(subset,"app.py","_seed",{})
                    result, _ = ws.execute(subset, "app.py", "_call", {"name": entry, "args": params, "state": state},
                                           artifacts=True)
                    outcome = native.result(result, spec["effect"])
                    if isinstance(outcome["result"],dict) and outcome["result"].get("error"):
                        raise ValueError(f"Provide a valid example for {entry} in portable.json.")


def export(workspace, selected, include):
    if not isinstance(selected, list) or any(not isinstance(item, str) for item in selected) or not isinstance(
            include, list) or any(item not in {"data", "inputs", "history"} for item in include):
        raise ValueError("Invalid export options.")
    if include and "workspace" not in selected:
        raise ValueError("Export the whole workspace to include data, attachments, or history.")
    with workspace.lock, workspace.session.lock:
        ref, files, choices = catalog(workspace)
        items = components(selected, files, choices)
        snapshots = {}
        if "data" in include:
            data = workspace.data()
            snapshots["data.json"] = compact_json({key: data[key] for key in ("revision", "state")}).encode()
        if "inputs" in include:
            inventory = workspace.inventory()
            snapshots["inputs.json"] = compact_json(inventory).encode()
            snapshots.update({f"inputs/{key}": (workspace.root / "inputs" / key).read_bytes() for key in inventory})
        if "history" in include:
            for path in workspace.traces.glob("*.jsonl"):
                if path.name in {"session.jsonl", "workspace.jsonl"}:
                    snapshots[f"trajectories/{path.name}"] = path.read_bytes()
        if {"data", "history"}.intersection(include):
            snapshots.update({f"artifacts/{path.name}": path.read_bytes() for path in
                              (workspace.root / "artifacts").glob("*") if ARTIFACT_NAME.fullmatch(path.name)})
        title = workspace.info()["title"]
    paths = set().union(*(item["files"] for item in items))
    files = {path: files[path] for path in sorted(paths)}
    if "workspace" not in selected:
        for path in files:
            if PurePosixPath(path).name == "portable.json":
                definitions = declarations({"portable.json": files[path]})
                files[path] = compact_json({key: value for key, value in definitions.items() if key in selected}).encode()
    verify(files, items, snapshots, workspace.scratch)
    manifest = {"format": FORMAT, "title": title, "version": ref, "items": items, "included": sorted(snapshots)}
    result = BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as package:
        package.writestr("manifest.json", compact_json(manifest))
        for name, content in files.items():
            package.writestr("project/" + name, content)
        for name, content in sorted(snapshots.items()):
            package.writestr("snapshot/" + name, content)
    payload = result.getvalue()
    if len(payload) > LIMIT or sum(map(len, files.values())) + sum(map(len, snapshots.values())) > LIMIT:
        raise ValueError("The package is too large. Include fewer files.")
    workspace.log("export", items=selected, included=include, version=ref)
    return manifest, payload


def inspect(payload):
    if len(payload) > LIMIT:
        raise ValueError("The package is too large.")
    try:
        with zipfile.ZipFile(BytesIO(payload)) as package:
            entries = package.infolist()
            if (len(entries) > 1500 or len({entry.filename for entry in entries}) != len(entries)
                    or sum(entry.file_size for entry in entries) > LIMIT):
                raise ValueError("The archive entries are invalid or too large.")
            contents = {entry.filename: package.read(entry) for entry in entries}
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise ValueError("Select a valid .ergon package.") from exc
    manifest = decode_json(contents.pop("manifest.json", b""), "Manifest")
    if (not isinstance(manifest, dict) or manifest.get("format") != FORMAT or
            not isinstance(manifest.get("title"), str) or not isinstance(manifest.get("items"), list)
            or not isinstance(manifest.get("included"), list) or not manifest["items"]):
        raise ValueError("Invalid package manifest.")
    files, snapshots = {}, {}
    for name, content in contents.items():
        zone, _, path = name.partition("/")
        source_path(path)
        if zone == "project":
            files[path] = content
        elif zone == "snapshot":
            snapshots[path] = content
        else:
            raise ValueError("The package contains an unrecognized entry.")
    identifiers, expected = set(), set()
    for item in manifest["items"]:
        if (not isinstance(item, dict) or any(not isinstance(item.get(key), str)
                for key in ("id", "type", "label", "entry")) or not isinstance(item.get("files"), list)
                or not isinstance(item.get("external"), list) or any(not isinstance(x, str) for x in item["external"])
                or any(not isinstance(path, str) or path not in files for path in item["files"])):
            raise ValueError("Invalid package item.")
        identifier, entry, kind = item["id"], item["entry"], item["type"]
        if identifier in identifiers or not (
            kind == "workspace" and identifier == "workspace" and not entry
            or kind == "skill" and identifier == "skill:" + entry and f"skills/{entry}/SKILL.md" in item["files"]
            or kind == "tool" and (identifier == "tool:" + entry and TOOL_ENTRY.fullmatch(entry) and entry in item["files"]
                                 or identifier == "operation:" + entry and native.TOOL_NAME.fullmatch(entry)
                                 and ("app.py" in item["files"]
                                      or native.operation_prefix(entry) + "app.py" in item["files"]))
        ):
            raise ValueError("The package item does not match its entry point.")
        identifiers.add(identifier)
        expected.update(item["files"])
    if expected != files.keys() or set(manifest["included"]) != snapshots.keys() or (snapshots and "workspace" not in identifiers):
        raise ValueError("The package files do not match the manifest.")
    inventory = decode_json(snapshots["inputs.json"], "Attachment index") if "inputs.json" in snapshots else {}
    if not isinstance(inventory, dict) or any(not re.fullmatch(r"[1-9][0-9]*", key) or
            not isinstance(name, str) or f"inputs/{key}" not in snapshots for key, name in inventory.items()):
        raise ValueError("Invalid attachment index.")
    if "data.json" in snapshots:
        data = decode_json(snapshots["data.json"], "Business data")
        if not isinstance(data, dict) or set(data) != {"revision", "state"} or type(data["revision"]) is not int:
            raise ValueError("Invalid business data.")
    for path in snapshots:
        if (path in {"data.json", "inputs.json", "trajectories/session.jsonl", "trajectories/workspace.jsonl"}
                or path.startswith("inputs/") and path[7:] in inventory
                or path.startswith("artifacts/") and ARTIFACT_NAME.fullmatch(path[10:])):
            continue
        raise ValueError(f"Unrecognized snapshot file: {path}")
    return manifest, files, snapshots


def install(store, payload, selected, title="", target="", resolution=None):
    manifest, files, snapshots = inspect(payload)
    if not isinstance(selected, list) or not selected or any(not isinstance(name, str) for name in selected):
        raise ValueError("Select the items to import.")
    items = [item for item in manifest["items"] if item["id"] in selected]
    if len(items) != len(set(selected)):
        raise ValueError("The selected item is missing from the package.")
    expected = set().union(*(item["files"] for item in items))
    files = {path: content for path, content in files.items() if path in expected}
    workspace = store.get(target) if target else None
    if workspace and target == "home":
        raise ValueError("Select a workspace to merge into.")
    snapshots = snapshots if "workspace" in selected and not target else {}
    verify(files, items, snapshots, store.root.parent / ".scratch")
    modules = {}
    if "workspace" not in selected:
        ordinary = set()
        for item in items:
            if item["id"].startswith("operation:"):
                name = item["entry"]
                prefix = native.operation_prefix(name)
                _, local = native.operation_source({path: files[path] for path in item["files"]}, name)
                modules[name] = {prefix + path: value for path, value in local.items()}
            else:
                ordinary.update(item["files"])
        files = {path: files[path] for path in ordinary}
    if workspace:
        with workspace.lock:
            ref = workspace.info()["draft"]
            draft = workspace.snapshot(ref)
            current = [path for path, value in files.items() if path in draft and draft[path] != value]
            operations = workspace.operation_registry(draft) if modules else {}
            originals = {name: {path: value for path, value in draft.items()
                                if path.startswith(native.operation_prefix(name))} for name in modules}
            current.extend(f"operation:{name}" for name, module in modules.items()
                           if originals[name] != module and (name in operations or originals[name]))
            if current and (not isinstance(resolution, dict) or set(resolution) != set(current)
                            or any(mode not in ("incoming", "existing") for mode in resolution.values())):
                return {"conflicts": sorted(current)}
            decisions = resolution if current else {}
            files = {path: content for path, content in files.items()
                     if decisions.get(path) != "existing"}
            removed = []
            for name, module in modules.items():
                if decisions.get(f"operation:{name}") != "existing":
                    files.update(module)
                    removed.extend(originals[name].keys() - module.keys())
            workspace.stage(files, "Import application package", removed)
            workspace.log("import", items=selected, source=manifest["title"], version=manifest.get("version"))
            return workspace.info()
    # Keep incomplete and invalid restores outside the workspace list.
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=store.root.parent) as folder:
        staged = Workspaces(Path(folder) / "workspaces")
        workspace = staged.create(title or manifest["title"], identifier=uuid4().hex)
        for module in modules.values():
            files.update(module)
        workspace.stage(files, "Import application package")
        for path, content in snapshots.items():
            destination = workspace.root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
        if "trajectories/session.jsonl" in snapshots:
            # Validate projections and refuse to execute someone else's unfinished work.
            restored = Session(workspace.traces)
            while rows := restored.next_work():
                restored.record("error", rows[0]["round"], message="This round was still in progress when the workspace was exported.")
            last = next((row["id"] for row in reversed(restored.history()) if row["kind"] == "round"), None)
            if last:
                restored.record("context_reset", through=last)
        workspace.log("import", items=selected, source=manifest["title"], version=manifest.get("version"),
                      imported_history="trajectories/workspace.jsonl" in snapshots)
        destination = store.root / workspace.root.name
        workspace.root.rename(destination)
    return store.get(destination.name).info()
