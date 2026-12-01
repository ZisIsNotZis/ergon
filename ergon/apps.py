"""Domain-neutral workspace runtime. Applications live outside this package."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import deque
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from threading import RLock
from urllib.parse import quote
from uuid import uuid4

from .engine import compact_json
from .ergon_artifacts import ARTIFACT, ARTIFACT_NAME, artifact_path
from . import native
from .journal import append, events
from .runtime import OperationFailure, execute, run_shell
from .session import Session
from .materials import unpack

ID = re.compile(r"[a-f0-9]{32}")
ACTIVE = "refs/ergon/active"
PREVIOUS = "refs/ergon/previous"
MAX_SOURCE_BYTES = 256_000


def preview_fields(value, fields, *, nested=False):
    selected = {}
    for field in fields:
        item = value
        for key in field.split(".") if nested else (field,):
            if not isinstance(item, dict) or key not in item:
                break
            item = item[key]
        else:
            if not isinstance(item, (dict, list)) and len(compact_json(item)) <= 256:
                selected[field] = item
    return selected

def atomic(path, value, *, preserve_mtime=False):
    atomic_bytes(path, compact_json(value).encode("utf-8"), preserve_mtime=preserve_mtime)


def atomic_bytes(path, content, *, preserve_mtime=False):
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        if preserve_mtime:
            stamp = path.stat()
            os.utime(temporary, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def source_path(filename):
    if (not isinstance(filename, str) or len(filename) > 240 or any(c in filename for c in "\\:\x00\r\n")
            or any(part.casefold() in {"", ".", "..", ".git"} for part in filename.split("/"))):
        raise ValueError("Use a relative workspace path.")
    return filename


class Workspace:
    def __init__(self, root):
        self.root = root
        self.repo = root / "app"
        self.traces = root / "trajectories"
        self.scratch = root / ".tmp"
        self.lock = RLock()
        self.session = Session(self.traces)
        self.compact_lock = RLock()
        self.previews = {}
        self._registries = {}

    def git(self, *args, optional=False, stdin=None, binary=False):
        env = {"PATH":os.environ["PATH"], "HOME":str(self.root), "GIT_CONFIG_NOSYSTEM":"1",
               "GIT_CONFIG_GLOBAL":os.devnull, "GIT_AUTHOR_NAME":"Ergon", "GIT_COMMITTER_NAME":"Ergon",
               "GIT_AUTHOR_EMAIL":"ergon@localhost", "GIT_COMMITTER_EMAIL":"ergon@localhost"}
        r = subprocess.run(["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", *args], cwd=self.repo, env=env, input=stdin, text=not binary,
                           capture_output=True, timeout=10)
        if r.returncode and not optional:
            raise ValueError((r.stderr.decode(errors="replace") if binary else r.stderr).strip() or "The Git command failed.")
        return (r.stdout if binary else r.stdout.strip()) if not r.returncode else ""

    def initialize(self, title, inputs):
        for path in (self.repo, self.traces, self.root/"inputs"):
            path.mkdir(parents=True, exist_ok=True)
        atomic(self.root/"data.json", {"revision":0,"state":None})
        self.git("init", "--template=", "-b", "draft")
        self.git("commit", "--allow-empty", "-m", "Initialize workspace")
        inventory = {}
        for key, (name, payload) in inputs.items():
            (self.root/"inputs"/key).write_bytes(payload)
            inventory[key] = name
        atomic(self.root/"inputs.json", inventory)
        atomic(self.root/"workspace.json", {"id":self.root.name,"title":title})

    def metadata(self):
        value = json.loads((self.root / "workspace.json").read_text())
        paths = [self.root / name for name in ("workspace.json", "inputs.json", "data.json")]
        paths.extend(self.repo / ".git" / name for name in ("logs/HEAD", ACTIVE, PREVIOUS))
        return {**value, "updated_at": max(path.stat().st_mtime for path in paths if path.exists())}

    def info(self):
        return {**self.metadata(),"active":self.git("rev-parse","--verify",ACTIVE,optional=True),
                "previous":self.git("rev-parse","--verify",PREVIOUS,optional=True),"draft":self.git("rev-parse","HEAD")}

    def change(self, path, *, content=None, old_text=None, new_text=None, delete=False, round_id=None):
        path = source_path(path)
        with self.lock:
            base = self.info()["draft"]
            exists = path in self.files(base)
            if delete:
                if exists:
                    self.stage({}, f"Remove {path}", [path])
            else:
                if old_text is not None:
                    if not exists or not old_text:
                        raise ValueError("Provide a non-empty fragment from an existing file.")
                    previous = self.get(base,path)
                    if previous.count(old_text) != 1:
                        raise ValueError("The old text must match one place. Read the file and try again.")
                    content = previous.replace(old_text,new_text,1)
                if not isinstance(content,str):
                    raise ValueError("Provide text content.")
                if len(content.encode()) > MAX_SOURCE_BYTES:
                    raise ValueError("This file is too large for a text edit.")
                # Source evolves through the normal test and publish cycle.
                self.stage({path:content.encode()}, f"Update {path}", validate_python=False)
            current = self.info()["draft"]
            if current != base:
                self.log("edit",filename=path, base=base, draft=current, round=round_id, deleted=delete)
            return {"path":path}

    def files(self, ref):
        names = self.git("ls-tree", "-rz", "--name-only", ref, binary=True).decode()
        return names.rstrip("\0").split("\0") if names else []

    def get(self, ref, filename):
        source_path(filename)
        if filename not in self.files(ref):
            raise ValueError("The project file was not found.")
        try:
            return self.git("show", f"{ref}:{filename}", binary=True).decode()
        except UnicodeDecodeError as exc:
            raise ValueError("The project file is binary.") from exc

    def stage(self, files, message, removed=(), *, validate_python=True):
        """Commit imported files together. A caller holds the workspace lock when merging."""
        affected = [*files, *removed]
        if not affected:
            return
        for filename, content in files.items():
            path = self.repo / source_path(filename)
            if path.is_symlink() or any(parent.is_symlink() for parent in path.parents if parent != self.repo):
                raise ValueError("A project path cannot pass through a symbolic link.")
            if path.is_dir() or any(parent.is_file() for parent in path.parents if parent != self.repo):
                raise ValueError(f"A file and directory conflict at {filename}.")
            if validate_python and filename.endswith(".py"):
                compile(content, filename, "exec")
        original = self.info()["draft"]
        existing = set(self.files(original))
        try:
            for filename, content in files.items():
                path = self.repo / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            for filename in removed:
                (self.repo / source_path(filename)).unlink()
            self.git("add", "--", *affected)
            if self.git("diff", "--cached", "--name-only", "--", *affected):
                self.git("commit", "-m", message, "--", *affected)
        except BaseException:
            self.git("reset", "--", *affected, optional=True)
            tracked = set(affected) & existing
            if tracked:
                self.git("restore", "--", *tracked, optional=True)
            for filename in files.keys() - existing:
                (self.repo / filename).unlink(missing_ok=True)
            raise

    def shell(self, command, timeout_seconds=75, round_id=None, *, shared_scratch=None):
        with self.lock:
            base = self.info()["draft"]
            original = self.snapshot(base)
        self.scratch.mkdir(exist_ok=True)
        result, updated, exports = run_shell(original, self.root, self.inventory(), command, timeout_seconds,
                                             scratch=self.scratch, shared_scratch=shared_scratch)
        changed = {source_path(name): content for name, content in updated.items() if original.get(name) != content}
        removed = original.keys() - updated.keys()
        if any(path.startswith("skills/") for path in (*changed, *removed)):
            raise ValueError("Use edit_skill to keep the skill catalog valid.")
        with self.lock:
            if self.info()["draft"] != base:
                raise ValueError("The draft changed while this command ran. Inspect it and try again.")
            self.stage(changed, "Update workspace files", removed, validate_python=False)
            refs = self.save_artifacts(exports)
            if refs:
                result["artifacts"] = refs
                output = next((item for item in refs if item["name"] == "shell-output.json"), None)
                if output:
                    result["output_path"] = output["path"]
            if changed or removed:
                self.log("edit", base=base, draft=self.info()["draft"], files=[*changed, *removed], round=round_id)
        return result

    def save_artifacts(self, exports, preview=None):
        if not exports:
            return []
        if any(not ARTIFACT.fullmatch(name) for name in exports):
            raise ValueError("Save a regular deliverable directly under /out with a readable file name.")
        with self.lock:
            folder = self.root / "artifacts"
            if preview:
                draft = self.previews[preview]
                if "artifact_folder" not in draft:
                    draft["artifact_folder"] = tempfile.TemporaryDirectory(prefix="preview-artifacts-", dir=self.scratch)
                folder = Path(draft["artifact_folder"].name)
            folder.mkdir(exist_ok=True)
            refs = []
            for name, content in exports.items():
                reference = artifact_path(name, content)
                identifier = reference.removeprefix("artifacts/")
                path = folder / identifier
                if not path.exists():
                    atomic_bytes(path, content)
                elif path.read_bytes() != content:
                    raise ValueError("An existing artifact has different content.")
                ref = {"name": name, "path": reference,
                       "url": f"/api/workspaces/{self.root.name}/artifacts/{quote(identifier)}"}
                if preview:
                    ref.update(preview=preview, url=ref["url"] + f"?preview={preview}")
                refs.append(ref)
            return refs

    def capture_preview_download(self, preview, file, name, digest):
        if not ARTIFACT.fullmatch(name):
            raise ValueError("Use a valid capture file name.")
        identifier = f"{digest[:32]}-{name}"
        with self.lock:
            draft = self.previews.get(preview)
            if draft is None:
                raise ValueError("This preview has expired.")
            if "download_folder" not in draft:
                self.scratch.mkdir(exist_ok=True)
                draft["download_folder"] = tempfile.TemporaryDirectory(prefix="preview-downloads-", dir=self.scratch)
            target = Path(draft["download_folder"].name) / identifier
            try:
                os.link(file, target)
            except FileExistsError:
                with target.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() != digest:
                        raise ValueError("The saved download has different bytes.")
        return f"artifacts/{identifier}"

    def artifact(self, identifier, preview=None, *, include_downloads=False):
        if not ARTIFACT_NAME.fullmatch(identifier):
            return None
        with self.lock:
            folders = [self.root / "artifacts"]
            if preview is not None:
                draft = self.previews.get(preview)
                if draft is None:
                    return None
                if temporary := draft.get("artifact_folder"):
                    folders.insert(0, Path(temporary.name))
                if include_downloads and (temporary := draft.get("download_folder")):
                    folders.insert(0, Path(temporary.name))
            for folder in folders:
                try:
                    return (folder / identifier).read_bytes()
                except FileNotFoundError:
                    continue
            return None

    def snapshot(self, ref):
        """Read a Git version once, with no checkout or executable links."""
        archive = self.git("archive", "--format=zip", ref, binary=True)
        with zipfile.ZipFile(BytesIO(archive)) as bundle:
            files = {}
            total = 0
            for item in bundle.infolist():
                if item.is_dir():
                    continue
                mode = (item.external_attr >> 16) & 0o170000
                total += item.file_size
                if mode == 0o120000 or total > 24 * 1024 * 1024 or len(files) >= 500:
                    raise ValueError("The Git snapshot contains a symbolic link or exceeds the project size limit.")
                files[source_path(item.filename)] = bundle.read(item)
            return files

    def execute(self, files, entry, method, arguments, artifacts=None, include_inputs=True, *, preview=None):
        if entry not in files:
            raise ValueError(f"Project entry point {entry} was not found.")
        self.scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="project-", dir=self.scratch) as folder:
            project = Path(folder)
            for filename, content in files.items():
                target = project / source_path(filename)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            inventory, input_directory = self.input_storage(preview)
            folder = self.previews[preview].get("artifact_folder") if preview else None
            return execute(project, self.root, inventory, entry, method, arguments, artifacts, include_inputs,
                           input_directory=input_directory, preview_artifacts=Path(folder.name) if folder else None)

    def data(self):
        return json.loads((self.root/"data.json").read_text())

    def release(self, ref, round_id=None):
        with self.lock:
            info=self.info()
            if ref != info["draft"]:
                raise ValueError("Publish the current draft.")
            record=self.data()
            files = self.snapshot(ref)
            state = self.check_files(files, record["state"])
            if info["active"]==ref:
                return info
            if record["state"] is None:
                atomic(self.root/"data.json", {**record, "state":state})
            previous = ""
            if info["active"] and native.WEB_ENTRY in self.files(info["active"]):
                previous = f'update {PREVIOUS} {info["active"]}\n'
            elif info["previous"]:
                previous = f"delete {PREVIOUS}\n"
            self.git("update-ref","--stdin",stdin=previous+f"update {ACTIVE} {ref}\n")
            commits = set(self.git("rev-list", f"{info['active']}..{ref}" if info["active"] else ref).splitlines())
            requests = list(dict.fromkeys(row["round"] for row in events(self.traces/"workspace.jsonl")
                                          if row["event"] == "edit" and row.get("draft") in commits
                                          and row.get("round")))
            if round_id and round_id not in requests:
                requests.append(round_id)
            self.log("release",version=ref,previous=info["active"], requests=requests,
                     saved_at=int(self.git("show","-s","--format=%ct",ref)))
            return self.info()

    def versions(self, offset=0, limit=20, full=True):
        if offset < 0 or not 1 <= limit <= 50:
            raise ValueError("Use a non-negative offset and a limit from 1 to 50.")
        rows = events(self.traces / "workspace.jsonl")
        archive_boundary = max((index for index, row in enumerate(rows)
                                if row["event"] == "import" and row.get("imported_history")), default=-1)
        versions = {}
        for index, row in enumerate(rows):
            if row["event"] != "release" or row["version"] in versions:
                continue
            requests = []
            for ident in row.get("requests", []):
                history = self.session.round(ident)
                if history:
                    item = {"round_id":ident}
                    if full:
                        item["text"] = history[0]["prompt"]
                    requests.append(item)
            versions[row["version"]] = {"version":row["version"], "saved_at":row.get("saved_at"),
                                         "published_at":row["time"], "requests":requests,
                                         "source":"conversation" if requests else "workspace",
                                         "archived":index < archive_boundary}
        values = list(reversed(versions.values()))
        return {"versions":values[offset:offset + limit],
                "next_offset":offset+limit if offset+limit<len(values) else None}

    def rollback(self, active):
        with self.lock:
            info=self.info()
            if active != info["active"] or not info["previous"] or active==info["previous"]:
                raise ValueError("The previous release is unavailable or the current version changed.")
            self.check_files(self.snapshot(info["previous"]), self.data()["state"])
            self.git("update-ref",ACTIVE,info["previous"],active)
            self.log("rollback",version=info["previous"],previous=active)
            return self.info()

    def view(self, preview=None):
        with self.lock:
            info = self.info()
            if preview is not None:
                if preview not in self.previews:
                    raise ValueError("This preview has expired.")
                view = {"workspace":info, "revision":self.previews[preview]["revision"], "rollback_available":False}
                version = preview
            else:
                version, previous = info["active"], info["previous"]
                view = {"workspace":info, "revision":self.data()["revision"], "rollback_available":False}
                if not version or native.WEB_ENTRY not in self.files(version):
                    return view
                view["rollback_available"] = bool(previous and previous != version
                                                  and native.WEB_ENTRY in self.files(previous))
            return {**view, "site": f"/api/workspaces/{self.root.name}/site/{version}/index.html"}

    def log(self,event,**fields):
        with self.lock:
            append(self.traces/"workspace.jsonl",event,**fields)

    def recent_saved_actions(self, limit=6):
        rows = [row for row in events(self.traces / "workspace.jsonl")
                if row["event"] == "action" and row.get("changed")]
        return [{"operation": row["action"], "revision": row["revision"], "time": row["time"],
                 "source": row.get("source") or ("assistant" if row.get("receipt") else "workspace"),
                 **({"artifacts": [item["path"] for item in row["artifacts"]]} if row.get("artifacts") else {})}
                for row in rows[-limit:]]

    def check_files(self, files, state=None, *, preview=None):
        if native.WEB_ENTRY not in files:
            raise ValueError("Create site/index.html before previewing or publishing the workspace.")
        if not files[native.WEB_ENTRY].decode().strip():
            raise ValueError("site/index.html is empty.")
        self.operation_registry(files)
        if "app.py" not in files:
            if state is not None and state != {}:
                raise ValueError("Existing business data needs a workspace backend.")
            return {}
        if state is None:
            state = self.execute(files, "app.py", "_seed", {})
        self.check_state(files, state, preview=preview)
        return state

    def check_state(self, files, state, *, preview=None):
        if "app.py" in files and self.execute(files, "app.py", "_check", {"state": state}, preview=preview) is not True:
            raise ValueError("validate_state did not accept the business data.")

    def operation_registry(self, files):
        operations = native.registry(self.execute(files, "app.py", "_tools", {})) if "app.py" in files else {}
        for name in native.portable_operations(files):
            _, source = native.operation_source(files, name)
            selected = self.execute(source, "app.py", "_tools", {}).get(name)
            if selected is None:
                raise ValueError(f"Tool module {name} must register {name}.")
            operations.update(native.registry({name: selected}))
        return operations

    def operations(self, ref):
        if not ref:
            return {}
        with self.lock:
            if ref not in self._registries:
                files = self.snapshot(ref)
                self._registries = {ref: self.operation_registry(files) if native.WEB_ENTRY in files else {}}
            return self._registries[ref]

    def current_preview(self, owner=None):
        with self.lock:
            return next((identifier for identifier, preview in self.previews.items()
                         if preview.get("owner") == owner), None)

    def preview_receipt(self, owner=None):
        with self.lock:
            if identifier := self.current_preview(owner):
                preview = self.previews[identifier]
                checkpoint = preview.get("browser_rehearsal")
                return {"preview_id": identifier, "draft_version": preview["ref"],
                        "rehearsal_round": checkpoint["arguments"].get("round") if checkpoint else None}
            return None

    def close_preview(self, owner=None):
        with self.lock:
            if identifier := self.current_preview(owner):
                preview = self.previews.pop(identifier)
                for key in ("artifact_folder", "input_folder", "download_folder"):
                    if folder := preview.get(key):
                        folder.cleanup()

    def preview(self, *, owner=None, fixtures=(), from_preview=None):
        with self.lock:
            previous = {}
            if from_preview is not None:
                if from_preview != self.current_preview(owner):
                    raise ValueError("Use the ID of your current preview.")
                previous = self.previews[from_preview]
            ref = self.info()["draft"]
            files = self.snapshot(ref)
            base = previous["state"] if previous else self.data()["state"]
            state = self.check_files(files, base, preview=from_preview)
            identifier = uuid4().hex
            draft = {"ref": ref, "state": state, "revision": 0, "owner": owner}
            result = {"preview_id": identifier, "draft_version": ref,
                      "url": f"/?preview={identifier}#{self.root.name}"}
            if fixtures:
                existing, input_directory = self.input_storage(from_preview)
                inventory = dict(existing)
                self.scratch.mkdir(exist_ok=True)
                folder = tempfile.TemporaryDirectory(prefix="preview-inputs-", dir=self.scratch)
                directory = Path(folder.name)
                try:
                    for input_id in inventory:
                        os.link(input_directory / input_id, directory / input_id)
                    first = max(map(int, inventory), default=0) + 1
                    additions = []
                    for index, (name, content) in enumerate(fixtures, first):
                        input_id = str(index)
                        (directory / input_id).write_bytes(content)
                        inventory[input_id] = name
                        additions.append({"name": name, "path": f"inputs/{input_id}"})
                except BaseException:
                    folder.cleanup()
                    raise
                draft.update(input_folder=folder, inventory=inventory)
                result["inputs"] = additions
            if previous:
                for key in ("input_folder", "inventory", "artifact_folder", "download_folder",
                            "project_fragment", "browser_rehearsal"):
                    if key in previous and key not in draft:
                        draft[key] = previous.pop(key)
            self.close_preview(owner)
            self.previews[identifier] = draft
            return result

    def fork_preview(self, preview_id, owner):
        """Start an independent review on the exact prepared draft and records."""
        with self.lock:
            if not preview_id or preview_id != self.current_preview() or owner is None:
                raise ValueError("Use the ID of your current preview.")
            source = self.previews[preview_id]
            copy = {key: deepcopy(value) for key, value in source.items()
                    if key in ("ref", "state", "revision", "inventory", "project_fragment")}
            copy["owner"] = owner
            folders = []
            try:
                for key in ("input_folder", "artifact_folder"):
                    if previous := source.get(key):
                        folder = tempfile.TemporaryDirectory(prefix="review-preview-", dir=self.scratch)
                        folders.append(folder)
                        shutil.copytree(previous.name, folder.name, dirs_exist_ok=True, copy_function=os.link)
                        copy[key] = folder
            except BaseException:
                for folder in folders:
                    folder.cleanup()
                raise
            identifier = uuid4().hex
            self.close_preview(owner)
            self.previews[identifier] = copy
            return {"preview_id": identifier, "draft_version": copy["ref"]}

    def replay_browser(self, preview_id):
        with self.lock, ExitStack() as cleanup:
            preview = self.previews.get(preview_id)
            if preview is None or "browser_rehearsal" not in preview:
                raise ValueError("Supply steps to record a browser rehearsal on this preview first.")
            if "browser_activity" in preview:
                raise ValueError("This preview already has a browser rehearsal in progress.")
            checkpoint = preview["browser_rehearsal"]
            ref = self.info()["draft"]
            new_id = uuid4().hex
            draft = {"ref": ref, "owner": preview["owner"], "state": checkpoint["state"],
                     "revision": checkpoint["revision"], "inventory": checkpoint["inventory"],
                     "project_fragment": checkpoint["project_fragment"]}
            _, input_directory = self.input_storage(preview_id)
            sources = [("input_folder", input_directory, checkpoint["inventory"])]
            if names := checkpoint["artifacts"]:
                sources.append(("artifact_folder", Path(preview["artifact_folder"].name), names))
            self.scratch.mkdir(exist_ok=True)
            for key, directory, names in sources:
                folder = tempfile.TemporaryDirectory(prefix="browser-replay-", dir=self.scratch)
                cleanup.callback(folder.cleanup)
                for name in names:
                    os.link(directory / name, Path(folder.name) / name)
                draft[key] = folder
            self.previews[new_id] = draft
            try:
                draft["state"] = self.check_files(self.snapshot(ref), draft["state"], preview=new_id)
            except BaseException:
                self.previews.pop(new_id)
                raise
            self.close_preview(preview["owner"])
            cleanup.pop_all()
            return new_id, checkpoint["arguments"]

    def site_file(self, version, path):
        with self.lock:
            if version in self.previews:
                ref = self.previews[version]["ref"]
            elif version == self.info()["active"]:
                ref = version
            else:
                raise ValueError("This application version is no longer open.")
            filename = source_path("site/" + path)
            names = self.files(ref)
            if native.WEB_ENTRY not in names or filename not in names:
                raise ValueError("Application asset not found.")
            return self.git("show", f"{ref}:{filename}", binary=True)

    @contextmanager
    def observe_preview_calls(self, identifier, fields=None, result_fields=None, *, rehearsal=None):
        activity = {"total": 0, "operations": deque(maxlen=24), "fields": fields or {},
                    "result_fields": result_fields or {}}
        with self.lock:
            preview = self.previews.get(identifier)
            if preview is None:
                raise ValueError("This preview has expired.")
            if "browser_activity" in preview:
                raise ValueError("This preview already has a browser rehearsal in progress.")
            activity["draft_version"] = preview["ref"]
            activity["project_fragment"] = preview.get("project_fragment")
            if rehearsal is not None:
                inventory, _ = self.input_storage(identifier)
                local_artifacts = preview.get("artifact_folder")
                preview["browser_rehearsal"] = {
                    # Preview operations replace the structured state and do not mutate the old value.
                    "state": preview["state"], "revision": preview["revision"],
                    "project_fragment": activity["project_fragment"], "inventory": dict(inventory),
                    "artifacts": tuple(item.name for item in Path(local_artifacts.name).iterdir()) if local_artifacts else (),
                    "arguments": deepcopy(rehearsal),
                }
            preview["browser_activity"] = activity
        try:
            yield activity
        finally:
            with self.lock:
                if preview := self.previews.get(identifier):
                    preview.pop("browser_activity", None)
                    preview["project_fragment"] = activity["project_fragment"]

    @staticmethod
    def operation_receipt(data, receipt):
        saved = data.get("receipt", {})
        if saved and saved.get("id") == receipt:
            return saved["output"]
        previous = data.get("receipts", {})
        if receipt in previous:
            return {"result": previous[receipt]}
        return None

    def call(self, name, arguments, *, version=None, revision=None, receipt=None, preview=None, teaching=False,
             source=None):
        with self.lock:
            info = self.info()
            data = self.previews.get(preview) if preview else self.data()
            if data is None:
                raise ValueError("This preview has expired.")
            ref = data["ref"] if preview else info["active"]
            if receipt and (cached := self.operation_receipt(data, receipt)) is not None:
                return {**cached, "revision": data["revision"]}
            if version is not None and version != (preview or ref):
                raise ValueError("The application or data changed. Refresh and try again.")
            operation = self.operations(ref).get(name)
            if operation is None:
                raise ValueError(f"Unknown workspace operation: {name}")
            if operation["effect"] == "write" and revision is not None and revision != data["revision"]:
                raise ValueError("The data changed. Refresh and try again.")
            if teaching and operation["effect"] == "write" and not preview:
                raise ValueError("Confirm this change yourself, or ask me to do it.")
            try:
                native.validate_input(name, operation["input_schema"], arguments)
                files = self.snapshot(ref)
                _, operation_files = native.operation_source(files, name)
                response, exports = self.execute(operation_files, "app.py", "_call",
                                                 {"name": name, "args": arguments, "state": data["state"]},
                                                 artifacts=True, preview=preview)
                output = native.result(response, operation["effect"])
            except ValueError as exc:
                if not preview:
                    self.log("action_error", version=ref, action=name, payload=arguments,
                             revision=data["revision"], receipt=receipt, teaching=teaching,
                             message=str(exc), diagnostic=exc.diagnostic if isinstance(exc, OperationFailure) else "")
                raise
            # Key order is irrelevant, but JSON booleans and numbers are distinct.
            changed = "state" in output and (
                output["state"] != data["state"]
                or json.dumps(output["state"], sort_keys=True) != json.dumps(data["state"], sort_keys=True)
            )
            if changed:
                self.check_state(files, output["state"], preview=preview)
                previous = info["previous"]
                if not preview and previous and previous != ref:
                    prior_files = self.snapshot(previous)
                    if native.WEB_ENTRY in prior_files:
                        self.check_state(prior_files, output["state"])
            result = {"result": output["result"]}
            if artifacts := self.save_artifacts(exports, preview):
                result["artifacts"] = artifacts
            if changed:
                data = {**data, "state": output["state"], "revision": data["revision"] + 1}
            if preview:
                if changed:
                    self.previews[preview] = data
                if source == "workbench" and (activity := data.get("browser_activity")):
                    activity["total"] += 1
                    entry = {"name": name, "effect": operation["effect"], "revision": data["revision"],
                             "changed": changed, "artifacts": [item["path"] for item in artifacts]}
                    if fields := activity["fields"].get(name):
                        entry["arguments"] = preview_fields(arguments, fields)
                    if fields := activity["result_fields"].get(name):
                        entry["result"] = preview_fields(output["result"], fields, nested=True)
                    activity["operations"].append(entry)
            else:
                record_receipt = receipt and "state" in output
                if record_receipt:
                    data.pop("receipts", None)
                    data["receipt"] = {"id": receipt, "output": result}
                if changed or record_receipt:
                    # A receipt may change without changing the business revision or its timestamp.
                    atomic(self.root / "data.json", data, preserve_mtime=not changed)
            if not preview:
                self.log("action", version=ref, action=name, payload=arguments, revision=data["revision"],
                         changed=changed, receipt=receipt, teaching=teaching,
                         source=source or ("assistant" if receipt else "workspace"),
                         **({"artifacts": artifacts} if artifacts else {}))
            return {**result, "revision": data["revision"]}

    def inventory(self):
        return json.loads((self.root/"inputs.json").read_text())

    def input_storage(self, preview=None):
        if preview:
            with self.lock:
                draft = self.previews.get(preview)
                if draft is None:
                    raise ValueError("This preview has expired.")
                if folder := draft.get("input_folder"):
                    return draft["inventory"], Path(folder.name)
        return self.inventory(), self.root / "inputs"

    def add_inputs(self, files):
        if not files:
            return []
        additions=unpack(files)
        with self.lock:
            inventory=self.inventory()
            next_id=max((int(key) for key in inventory),default=0)
            for index,(name,content) in enumerate(additions.values(),next_id+1):
                key=str(index)
                (self.root/"inputs"/key).write_bytes(content)
                inventory[key]=name
            atomic(self.root/"inputs.json",inventory)
            return [str(key) for key in range(next_id+1,next_id+1+len(additions))]

class Home:
    """A browser's temporary conversation and intake attachments."""
    def __init__(self, key):
        self.root = Path("home")
        self.key = key
        self.session = Session()
        self.lock = self.session.lock
        self.attachments = {}

    def add_inputs(self, files):
        uploaded = unpack(list(files))
        with self.session.lock:
            first = len(self.attachments) + 1
            ids = []
            for index, item in enumerate(uploaded.values(), first):
                identifier = str(index)
                self.attachments[identifier] = item
                ids.append(identifier)
            return ids

    def inventory(self):
        with self.lock:
            return {key:name for key,(name,_) in self.attachments.items()}


class Workspaces:
    def __init__(self,root):
        self.root=root.resolve()
        self.root.mkdir(parents=True,exist_ok=True)
        self.lock=RLock()
        self.instances={}

    def get(self,identifier):
        if identifier=="home":
            return self.home("default")
        if not isinstance(identifier,str) or not ID.fullmatch(identifier) or not (self.root/identifier/"workspace.json").is_file():
            raise ValueError("Workspace not found.")
        with self.lock:
            if identifier not in self.instances:
                self.instances[identifier]=Workspace(self.root/identifier)
            return self.instances[identifier]

    def home(self, key, reset=False):
        with self.lock:
            if reset or ("home",key) not in self.instances:
                if len([item for item in self.instances if isinstance(item, tuple)]) >= 32:
                    stale = next((item for item in self.instances if isinstance(item, tuple)
                                  and not self.instances[item].session.next_work()), None)
                    if stale:
                        self.instances.pop(stale)
                self.instances["home",key] = Home(key)
            return self.instances["home",key]

    def create(self,title,files=(),identifier=None,purpose=None):
        if not isinstance(title,str) or not title.strip() or len(title)>160:
            raise ValueError("Enter a workspace name.")
        inputs=unpack(list(files))
        with self.lock:
            identifier = identifier or uuid4().hex
            if (self.root / identifier / "workspace.json").is_file():
                return self.get(identifier)
            if purpose is not None:
                existing = self.match(title)
                if existing:
                    raise ValueError(f"A workspace named {existing['title']} already exists.")
            ws = Workspace(self.root / identifier)
            ws.initialize(title, inputs)
            if purpose is not None:
                ws.change("AGENTS.md", content="# Workspace purpose\n\n" + purpose.strip() + "\n",round_id=identifier)
            self.instances[identifier] = ws
        return ws

    def list(self):
        with self.lock:
            items = [self.get(path.parent.name).metadata() for path in self.root.glob("*/workspace.json")
                     if ID.fullmatch(path.parent.name)]
        return sorted(items,key=lambda item:item["updated_at"],reverse=True)

    def match(self, title):
        needle = title.strip().casefold()
        return next((item for item in self.list() if item["title"].strip().casefold()==needle), None)

    def rename(self, workspace, name):
        if not isinstance(name,str) or not name.strip() or len(name)>160:
            raise ValueError("Enter a name up to 160 characters.")
        with self.lock, workspace.lock:
            match = self.match(name)
            if match and match["id"] != workspace.root.name:
                raise ValueError(f"A workspace named {match['title']} already exists.")
            atomic(workspace.root/"workspace.json",{"id":workspace.root.name,"title":name.strip()})
            workspace.log("rename", name=name.strip())
            return workspace.metadata()

    def remove(self, workspace):
        with self.lock, workspace.lock:
            # Removing this exact workspace follows a confirmation in the assistant or the manager.
            trash = self.root / ".trash"
            trash.mkdir(exist_ok=True)
            shutil.move(str(workspace.root), str(trash / (workspace.root.name + "-" + uuid4().hex)))
            self.instances.pop(workspace.root.name,None)
