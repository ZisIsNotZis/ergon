"""Rehearse actual browser interactions on a disposable draft preview."""
from contextlib import ExitStack
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from zipfile import BadZipFile, ZipFile
from uuid import uuid4

from .ergon_artifacts import ARTIFACT
from .screenshots import find_browser
from .preview_proxy import local_preview_proxy

FRAME = 'iframe[title="Workspace application"]'
REQUIRED = {
    "click": {"selector"}, "fill": {"selector", "value"}, "select": {"selector", "value"},
    "press": {"value"}, "wait": {"selector"}, "text": {"selector"}, "snapshot": set(), "screenshot": set(),
    "reload": set(), "download": {"selector"}, "drag": {"selector"}, "scroll_into_view": {"selector"},
    "resize": {"width", "height"}, "bounds": {"selector"},
}
PAGE_FIELDS = {"offset", "limit"}
VIEWPORT_FIELDS = {"width": (320, 3840), "height": (240, 2160)}
SEMANTIC_ACTIONS = {"click", "fill", "text", "download"}
REPLAY_ACTIONS = {"click", "drag", "download", "fill", "press", "select"}
SEMANTIC_FIELDS = {"role", "name"}
SEMANTIC_SCOPE = {"within"}
OPTIONAL = {"wait": {"state", "text"}, "snapshot": {"selector", *PAGE_FIELDS},
            "text": PAGE_FIELDS, "drag": {"target", "start", "end"}}
CENTER = [50, 50]
SNAPSHOT = ("snapshot", "--compact", "--depth", "5")
PAGE_SIZE = 4000
MAX_PAGE_SIZE = 8000
WAIT_SECONDS = 6
DOWNLOAD_NAMES = """window.addEventListener('click', event => {
    const link = event.composedPath().find(node => node instanceof HTMLAnchorElement && node.download);
    if (!link) return;
    const names = window.__ergonDownloadNames ||= [];
    names.push([Date.now(), link.download]);
    if (names.length > 20) names.shift();
}, true);"""
POINT = {"type": "array", "minItems": 2, "maxItems": 2,
         "items": {"type": "number", "minimum": 0, "maximum": 100}}
ACTION_FIELDS = ". ".join(
    f"{action}: "
    + (", ".join("selector or role and name" if field == "selector" and action in SEMANTIC_ACTIONS else field
                 for field in sorted(required)) or "no required fields")
    + (" (optionally within with role and name)" if action in SEMANTIC_ACTIONS else "")
    + (f" (optional: {', '.join(sorted(OPTIONAL[action]))})" if action in OPTIONAL else "")
    for action, required in REQUIRED.items()
)
STEP = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(REQUIRED), "description": ACTION_FIELDS},
        "selector": {"type": "string"},
        "role": {"type": "string", "description": "ARIA role for click, fill, text or download, paired with name."},
        "name": {"type": "string", "description": "Exact accessible name as shown in a snapshot."},
        "within": {"type": "string", "description": "Exact visible record label or heading. Use with role and name to locate a control in its nearest matching container."},
        "value": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0, "description": "Character offset for snapshot or text."},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_SIZE,
                  "description": f"Maximum characters for snapshot or text. Defaults to {PAGE_SIZE}."},
        "state": {"type": "string", "enum": ["visible", "hidden"]},
        "text": {"type": "string", "description": "Wait for this literal text inside a visible selector."},
        "target": {"type": "string", "description": "CSS drop target for drag only."},
        "start": POINT,
        "end": POINT,
        **{field: {"type": "integer", "minimum": low, "maximum": high}
           for field, (low, high) in VIEWPORT_FIELDS.items()},
    },
    "required": ["action"],
    "additionalProperties": False,
}


def find_driver():
    executable = shutil.which(os.environ.get("ERGON_BROWSER_DRIVER", "agent-browser"))
    if not executable and os.name == "nt":
        installed = Path(__file__).resolve().parent.parent / "windows/agent-browser.exe"
        executable = installed if installed.is_file() else None
    return str(Path(executable).resolve()) if executable else None


def commands(steps):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 20:
        raise ValueError("Supply 1 to 20 browser steps.")
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or step.get("action") not in REQUIRED:
            raise ValueError("Choose a browser action from the tool schema.")
        action = step["action"]
        arguments = set(step) - {"action"}
        required = REQUIRED[action]
        semantic = action in SEMANTIC_ACTIONS and bool(arguments & SEMANTIC_FIELDS)
        if semantic:
            required = (required - {"selector"}) | SEMANTIC_FIELDS
        missing = required - arguments
        unexpected = arguments - required - OPTIONAL.get(action, set()) - (SEMANTIC_SCOPE if semantic else set())
        if missing or unexpected:
            details = [f"missing {', '.join(sorted(missing))}"] if missing else []
            if unexpected:
                details.append(f"unsupported {', '.join(sorted(unexpected))}")
            raise ValueError(f"Step {index} ({action}): {', '.join(details)}.")
        points = arguments & {"start", "end"}
        for field in points:
            point = step[field]
            if not (isinstance(point, list) and len(point) == 2
                    and all(type(value) in (int, float) and 0 <= value <= 100 for value in point)):
                raise ValueError("Use [x, y] percentages from 0 to 100.")
        if any(not isinstance(step[key], str) for key in arguments - points - PAGE_FIELDS - VIEWPORT_FIELDS.keys()):
            raise ValueError(f"Use string fields for {action}.")
        for field in arguments & VIEWPORT_FIELDS.keys():
            value = step[field]
            low, high = VIEWPORT_FIELDS[field]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Viewport {field} must be an integer from {low} to {high}.")
        for key, minimum, maximum in (("offset", 0, None), ("limit", 1, MAX_PAGE_SIZE)):
            if key in arguments and (type(step[key]) is not int or step[key] < minimum
                                     or maximum is not None and step[key] > maximum):
                raise ValueError(f"Invalid {key} for {action}.")
        selector, value = step.get("selector"), step.get("value")
        if semantic:
            role, name = step["role"], step["name"]
            if not role.isascii() or not role.isalpha() or not name.strip() or name.startswith("-"):
                raise ValueError("Use an ARIA role and nonempty accessible name.")
            if value is not None and (value.startswith("--") or value in {"-h", "-V"}):
                raise ValueError("Use a CSS selector to fill text that starts with a command option.")
            if "within" in step:
                if not step["within"].strip():
                    raise ValueError("Use a nonempty visible label for within.")
                yield ["within", role, name, step["within"], value]
            elif action == "download":
                yield ["download_by_role", role, name]
            else:
                yield ["find", "role", role, action, "--name", name, "--exact", *([] if value is None else [value])]
            continue
        for target in (selector, step.get("target")):
            if target is not None and (not target.strip() or target.startswith(("-", "@"))):
                raise ValueError("Use a nonempty CSS selector.")
        if action == "press" and (not value.strip() or value.startswith("-")):
            raise ValueError("Use a keyboard key or a combination such as Shift+Tab.")
        if action == "wait" and step.get("state", "visible") not in ("visible", "hidden"):
            raise ValueError("Choose visible or hidden.")
        if action == "resize":
            yield ["set", "viewport", str(step["width"]), str(step["height"])]
        elif action == "snapshot":
            yield [*SNAPSHOT, *([] if selector is None else ["--selector", selector])]
        elif action == "wait":
            state = step.get("state", "visible")
            if "text" in step:
                if not step["text"].strip() or state != "visible":
                    raise ValueError("Text waits need nonempty text and a visible element.")
                expected = json.dumps(step["text"])
                scope = json.dumps(selector)
                condition = (
                    f"Array.from(document.querySelectorAll({scope})).some(el => "
                    "el.getClientRects().length && getComputedStyle(el).visibility === 'visible' && "
                    f"(el.innerText ?? el.textContent ?? '').includes({expected}))"
                )
                yield ["wait_text", condition]
            else:
                yield ["wait", selector, "--state", state, "--timeout", str(WAIT_SECONDS * 1000)]
        elif action == "fill":
            yield ["fill", selector, "--", value]
        elif action == "select":
            yield ["select", selector, "--", value]
        elif action == "press":
            yield ["press", value]
        elif action == "text":
            yield ["get", "text", selector]
        elif action == "bounds":
            yield ["bounds", selector]
        elif action == "scroll_into_view":
            yield ["scrollintoview", selector]
        elif action == "drag":
            target = step.get("target", selector)
            if not points and target == selector:
                raise ValueError("Choose a target or points on the element to drag between.")
            yield ["drag", selector, target, step.get("start"), step.get("end")]
        else:
            yield [action] if selector is None else [action, selector]


def output_page(result, key, output, *, offset=0, limit=PAGE_SIZE):
    total = len(output)
    end = min(offset + limit, total)
    result[key] = output[offset:end]
    if offset or end < total:
        result[f"{key}_page"] = {"offset": offset, "total_characters": total,
                                 "next_offset": end if end < total else None}


def preview_address(origin, workspace, preview, link=None):
    query = {"preview": preview}
    if link is not None:
        error = "Use a project fragment starting with # or a link created by ergon.link for this workspace."
        if link.startswith("#"):
            location = link
        else:
            address = urlsplit(link)
            locations = parse_qs(address.query).get("project", [])
            web_address = address.scheme in {"http", "https"} and address.netloc
            local_path = not address.scheme and not address.netloc
            if (not (web_address or local_path) or address.path != "/"
                    or address.fragment != workspace or len(locations) != 1):
                raise ValueError(error)
            location = locations[0]
        if not location.startswith("#") or len(location) > 2048:
            raise ValueError(error)
        query["project"] = location
    return f"{origin}/?{urlencode(query)}#{workspace}"


def published_path(address):
    path = urlsplit(address)
    project = parse_qs(path.query).get("project")
    query = "?" + urlencode({"project": project[0]}) if project else ""
    return f"/{query}#{path.fragment}"


def browser_rehearsal(row):
    if row["event"] != "tool_result" or row.get("name") != "browser_preview":
        return None
    result = row.get("output")
    if (isinstance(result, dict) and not ({"failed", "error"} & result.keys())
            and any(step.get("action") in REPLAY_ACTIONS for step in result.get("steps", ()))):
        return result
    return None


def saved_operations(rehearsal):
    return (operation["name"] for operation in rehearsal.get("operations", ())
            if operation.get("effect") == "write" and operation.get("changed"))


def workflow_evidence(rows):
    """Summarize what an independent review actually exercised."""
    reads, runs = {}, {}
    artifacts = set()
    opened = set()
    captured = set()
    opened_downloads = set()
    writes = Counter()
    calls = direct_calls = downloads = 0
    for row in rows:
        if row["event"] == "tool_call" and row.get("name") in {"read", "browser_preview"}:
            try:
                arguments = json.loads(row["arguments"])
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(arguments, dict) and isinstance(preview := arguments.get("preview_id"), str):
                if row["name"] == "browser_preview":
                    runs[row["call_id"]] = preview
                elif isinstance(arguments.get("path"), str):
                    reads[row["call_id"]] = (preview, arguments["path"])
        if row["event"] != "tool_result" or not isinstance(output := row.get("output"), dict):
            continue
        name = row.get("name")
        if name == "browser_preview" and "steps" in output:
            calls += 1
            downloads += sum(step["action"] == "download" and bool(step.get("sha256")) for step in output["steps"])
            preview = output.get("preview_id") or runs.get(row["call_id"])
            if preview:
                captured.update((preview, step["path"]) for step in output["steps"]
                                if step["action"] == "download" and step.get("path"))
            writes.update(saved_operations(output))
            for operation in output.get("operations", []):
                if preview:
                    artifacts.update((preview, path) for path in operation.get("artifacts", ()))
        elif name == "call_preview" and "result" in output:
            direct_calls += 1
        elif name == "read" and output.get("content") and "error" not in output:
            artifact = reads.get(row.get("call_id"))
            if artifact in artifacts:
                opened.add(artifact)
            if artifact in captured:
                opened_downloads.add(artifact)
    if not (calls or direct_calls):
        return {}
    return {"browser_runs": calls, "page_writes": dict(sorted(writes.items())), "direct_calls": direct_calls,
            "downloads": downloads, "exported_files_opened": len(opened),
            **({"downloaded_files_opened": len(opened_downloads)} if captured else {})}


def download_name(file, suggested, index):
    if suggested and ARTIFACT.fullmatch(suggested):
        return suggested
    extension = Path(suggested).suffix.lower() if suggested else ""
    if not (extension.isascii() and extension[1:].isalnum() and len(extension) < 12):
        with file.open("rb") as stream:
            header = stream.read(8)
        extension = next((ext for magic, ext in ((b"%PDF-", ".pdf"), (b"\x89PNG\r\n\x1a\n", ".png"),
                                                   (b"\xff\xd8\xff", ".jpg"), (b"GIF8", ".gif"))
                          if header.startswith(magic)), ".bin")
        if header.startswith(b"PK"):
            extension = ".zip"
            try:
                with ZipFile(file) as wrapper:
                    entries = set(wrapper.namelist())
                for member, ext in (("xl/workbook.xml", ".xlsx"), ("word/document.xml", ".docx"),
                                    ("ppt/presentation.xml", ".pptx")):
                    if member in entries:
                        extension = ext
                        break
            except BadZipFile:
                pass
    return f"browser-download-{index}{extension}"


def rehearse(driver, url, steps, *, scratch=None, save_screenshot=None, save_download=None):
    prepared = list(commands(steps))
    with ExitStack() as stack:
        folder = stack.enter_context(tempfile.TemporaryDirectory(
            prefix="ergon-browser-", dir=scratch, ignore_cleanup_errors=os.name == "nt"))
        root = Path(folder).absolute()
        env = {"PATH": os.defpath, "HOME": str(root), "TMPDIR": ".", "LANG": "C.UTF-8",
               "AGENT_BROWSER_SOCKET_DIR": "."}
        if os.name == "nt":
            env.update({key: os.environ[key] for key in ("SystemRoot", "LOCALAPPDATA", "APPDATA", "USERPROFILE")})
            env.update(TEMP=str(root), TMP=str(root))
        if executable := find_browser():
            env["AGENT_BROWSER_EXECUTABLE_PATH"] = str(executable)
        # Each subprocess uses the same private working directory. Relative sockets
        # let a workspace live under paths longer than the Unix socket limit.
        if os.name == "nt":
            proxy = stack.enter_context(local_preview_proxy(url))
            cli = [driver, "--session", "preview-" + uuid4().hex,
                   "--proxy", proxy, "--args", "--proxy-bypass-list=<-loopback>"]
        else:
            cli = [driver, "--session", "preview", "--allowed-domains", "127.0.0.1"]
        if save_download is not None and any(step["action"] == "download" for step in steps):
            init_file = root / "download-names.js"
            init_file.write_text(DOWNLOAD_NAMES)
            cli += ["--init-script", str(init_file)]

        def run(*arguments, timeout=16):
            try:
                result = subprocess.run(cli + list(arguments), cwd=root, env=env, capture_output=True,
                                        timeout=timeout, text=True, errors="replace")
            except subprocess.TimeoutExpired as exc:
                raise ValueError("The browser action timed out.") from exc
            if result.returncode:
                raise ValueError(result.stderr.strip() or result.stdout.strip() or "The browser action failed.")
            return result.stdout.strip()

        def box(selector):
            return json.loads(run("--json", "get", "box", selector))["data"]

        def fill(command, arguments, step):
            try:
                return run(command, *arguments)
            except ValueError as error:
                # A fresh sandboxed frame can reject programmatic focus until a real click.
                if "not_editable:" not in str(error) or "focusing it does not move focus" not in str(error):
                    raise
                if command == "find":
                    run("find", "role", step["role"], "click", "--name", step["name"], "--exact")
                else:
                    run("click", arguments[0])
                return run(command, *arguments)

        def suggested_download_name(started):
            expression = f"(window.__ergonDownloadNames || []).filter(entry => entry[0] >= {started}).map(entry => entry[1])"
            names = set(json.loads(run("eval", expression)))
            run("frame", "main")
            try:
                names.update(json.loads(run("eval", expression)))
            finally:
                run("frame", FRAME)
            return names.pop() if len(names) == 1 else None

        def matching_ref(role, name, *, label=None, interactive=False):
            flags = ["--interactive"] if interactive else []
            snapshot = json.loads(run("--json", "snapshot", *flags))["data"]
            refs = ["@" + ref for ref, entry in snapshot.get("refs", {}).items()
                    if (entry["role"].lower(), entry.get("name")) == (role.lower(), name)]
            if refs and label is not None:
                refs = refs_near_label(refs, label)
            if len(refs) > 1:
                raise ValueError("More than one element matches that role and name. Use a distinct visible label with within, or CSS.")
            if not refs:
                raise ValueError("No element matches that role and exact name in the selected scope.")
            return refs[0]

        def refs_near_label(refs, label):
            # The driver's scoped AX snapshot queries the host document even after frame selection.
            # Ref boxes and in-frame DOM rectangles both use the same viewport coordinates.
            fields = ("x", "y", "width", "height")
            rects = {ref: [rect[key] for key in fields] for ref in refs if (rect := box(ref))}
            search = f"""(() => {{
                const normalize = text => text.replace(/\\s+/g, ' ').trim();
                const label = normalize({json.dumps(label)});
                const entries = Object.entries({json.dumps(rects)});
                const anchors = Array.from(document.body.querySelectorAll('*')).filter(el =>
                    normalize(el.textContent) === label && el.getClientRects().length &&
                    getComputedStyle(el).visibility === 'visible' &&
                    normalize(el.innerText || el.textContent) === label);
                const leaves = anchors.filter(el => !anchors.some(other => el !== other && el.contains(other)));
                if (leaves.length !== 1) return {{matches: [], anchors: leaves.length}};
                let scope = leaves[0];
                const boundary = scope.closest('tr, li, article, fieldset, section, [role="row"], [role="listitem"], [role="article"]');
                const candidates = new Map(entries.map(([ref]) => [ref, new Set()]));
                for (const el of document.body.querySelectorAll('*')) {{
                    if (!el.getClientRects().length) continue;
                    const r = el.getBoundingClientRect();
                    for (const [ref, box] of entries) {{
                        if ([r.x, r.y, r.width, r.height].every((v, i) => Math.abs(v - box[i]) < 0.05)) {{
                            candidates.get(ref).add(el);
                        }}
                    }}
                }}
                for (; scope && scope !== document.body; scope = scope.parentElement) {{
                    const matches = [];
                    for (const [ref, nodes] of candidates) {{
                        if (nodes.size && Array.from(nodes).every(node => scope.contains(node))) matches.push(ref);
                    }}
                    if (matches.length || scope === boundary) return {{matches, anchors: 1}};
                }}
                return {{matches: [], anchors: 1}};
            }})()"""
            found = json.loads(run("eval", search))
            if found["anchors"] != 1:
                raise ValueError("Within needs one visible label with that exact text.")
            return found["matches"]

        def wait_text(condition):
            deadline = time.monotonic() + WAIT_SECONDS
            while (remaining := deadline - time.monotonic()) > 0:
                # eval honors the selected iframe. The driver's JS wait runs in the main frame.
                if run("eval", condition, timeout=remaining) == "true":
                    return "Expected text is visible."
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
            raise ValueError(f"The expected text did not appear within {WAIT_SECONDS} seconds.")

        def frame():
            run("frame", "main")
            run("wait", FRAME, "--timeout", "6000")
            frame_box = box(FRAME)
            run("frame", FRAME)
            return frame_box

        def drag(source, target, start, end, boundary):
            if start is None and end is None:
                return run("drag", source, target)
            points = []
            for selector, percentages in ((source, start), (target, end)):
                rect = box(selector)
                x, y = percentages if percentages is not None else CENTER
                point = (boundary["x"] + rect["x"] + rect["width"] * x / 100,
                         boundary["y"] + rect["y"] + rect["height"] * y / 100)
                if not (boundary["x"] <= point[0] < boundary["x"] + boundary["width"]
                        and boundary["y"] <= point[1] < boundary["y"] + boundary["height"]):
                    raise ValueError("Scroll both points into the application viewport before dragging.")
                points.append(tuple(map(str, point)))
            run("mouse", "move", *points[0])
            run("mouse", "down")
            try:
                run("mouse", "move", *points[1], "--steps", "12", "--duration", "150")
            finally:
                run("mouse", "up")
            return "Dragged between the selected points."

        results = []

        def observed(**extra):
            outcome = {"steps": results, **extra}
            try:
                fragment = json.loads(run("eval", "location.hash", timeout=3))
                if isinstance(fragment, str) and (not fragment or fragment.startswith("#")) and len(fragment) <= 2048:
                    outcome["project_fragment"] = fragment
            except (OSError, ValueError):
                pass
            return outcome

        try:
            run("open", url)
            boundary = frame()
            for index, (command, *arguments) in enumerate(prepared, 1):
                step = steps[index - 1]
                action = step["action"]
                result = {"step": index, "action": action}
                try:
                    if command == "within":
                        role, name, label, value = arguments
                        ref = matching_ref(role, name, label=label, interactive=action != "text")
                        command, arguments = {
                            "click": ("click", [ref]), "fill": ("fill", [ref, "--", value]),
                            "text": ("get", ["text", ref]), "download": ("download", [ref]),
                        }[action]
                    if command == "screenshot":
                        if save_screenshot is None:
                            raise ValueError("Screenshots are available through a workspace preview.")
                        path = root / f"preview-step-{index}.png"
                        run(command, str(path))
                        result["image"] = save_screenshot(path.name, path.read_bytes())
                    elif action == "download":
                        path = root / f"download-{index}"
                        selector = (matching_ref(*arguments, interactive=True)
                                    if command == "download_by_role" else arguments[0])
                        started = time.time_ns() // 1_000_000
                        run("download", selector, str(path))
                        with path.open("rb") as file:
                            result["sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
                        result["bytes"] = path.stat().st_size
                        if save_download is not None:
                            try:
                                suggested = suggested_download_name(started)
                            except ValueError:
                                suggested = None
                            result["path"] = save_download(path, download_name(path, suggested, index), result["sha256"])
                            if suggested:
                                result["filename"] = suggested
                    elif command == "drag":
                        result["output"] = drag(*arguments, boundary)
                    elif command == "bounds":
                        bounds = box(arguments[0])
                        result["bounds"] = {key: bounds[key] for key in ("x", "y", "width", "height")}
                    elif command == "wait_text":
                        result["output"] = wait_text(*arguments)
                    elif action == "fill":
                        result["output"] = fill(command, arguments, step)
                    elif action in {"snapshot", "text"}:
                        try:
                            output = run(command, *arguments)
                        except ValueError:
                            if action != "snapshot" or not (selector := step.get("selector")):
                                raise
                            output = run("get", "text", selector)
                            result["format"] = "text"
                        output_page(result, "output", output, offset=step.get("offset", 0),
                                    limit=step.get("limit", PAGE_SIZE))
                    else:
                        result["output"] = run(command, *arguments)
                        if action in {"reload", "resize"}:
                            boundary = frame()
                except (OSError, ValueError) as exc:
                    failure = {**result, "error": str(exc)}
                    if "selector" in step:
                        failure["selector"] = step["selector"]
                    if "role" in step:
                        failure.update(role=step["role"], name=step["name"])
                    if "within" in step:
                        failure["within"] = step["within"]
                    if action == "wait" and "text" in step:
                        failure["expected_text"] = step["text"]
                    if command != "snapshot":
                        try:
                            if snapshot := run(*SNAPSHOT, timeout=3):
                                output_page(failure, "snapshot", snapshot)
                                if "snapshot_page" in failure:
                                    failure["hint"] = "Replay to this state and request a scoped or paged snapshot."
                        except (OSError, ValueError):
                            pass
                    try:
                        messages = json.loads(run("--json", "errors", timeout=3))["data"]["errors"]
                        if messages:
                            output_page(failure, "page_errors", "\n".join(error["text"] for error in messages))
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                    return observed(failed=failure)
                results.append(result)
            return observed()
        finally:
            try:
                run("close")
            except (OSError, ValueError):
                pass
