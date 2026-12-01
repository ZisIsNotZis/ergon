"""Local HTTP host for independent workspaces."""
import base64
import json
import math
import mimetypes
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import bundles
from .apps import Workspaces, ID
from .engine import check_paid_trial
from .harness import Harness
from .materials import attachment_list, attachment_references, attachment_rows
from .services import transcribe
from .session import exchange, round_view, TERMINAL
from .trial_budget import BUDGET_YUAN
from .ui import Browser, annotations

WEB = Path(__file__).resolve().parents[1] / "web"
STATIC = {"": "workspace.html", "workspace.js": "workspace.js", "workspace.css": "workspace.css",
          "voice.js": "voice.js", "pcm-processor.js": "pcm-processor.js", "vendor/marked.js": "vendor/marked.js",
          "vendor/purify.js": "vendor/purify.js", "semantic-ui.js": "semantic-ui.js",
          "project-bridge.js": "project-bridge.js", "project-host.js": "project-host.js"}

ARTIFACT_SANDBOX = "allow-scripts allow-downloads"
APPLICATION_SANDBOX = ARTIFACT_SANDBOX + " allow-forms"
SITE_POLICY = ("default-src 'none'; script-src 'self' 'unsafe-inline'; "
               "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; "
               "frame-ancestors 'self'; base-uri 'none'; form-action 'none'; object-src 'none'")


class Queue:
    def __init__(self, harness):
        self.harness = harness
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.running = set()
        self.lock = Lock()

    def wake(self, workspace):
        key = workspace.session
        with self.lock:
            if key not in self.running:
                self.running.add(key)
                self.pool.submit(self.drain, workspace)

    def drain(self, workspace):
        key = workspace.session
        while True:
            with self.lock:
                rows = workspace.session.next_work()
                if not rows or rows[-1]["event"] == "waiting_input":
                    self.running.remove(key)
                    return
            identifier = rows[0]["round"]
            try:
                outcome = self.harness.execute(workspace, identifier)
                handoff = outcome.get("handoff", {}) if outcome else {}
                if handoff.get("run") and (target := handoff.get("workspace")):
                    self.wake(self.harness.store.get(target))
            except Exception as exc:
                if workspace.session.round(identifier)[-1]["event"] not in TERMINAL:
                    workspace.session.record("error", identifier, message=str(exc))


def answer(workspace, identifier, card_id, choice=None, text=None, values=None, action_id=None, files=()):
    session = workspace.session
    with workspace.lock, session.lock:
        rows = session.round(identifier)
        job = round_view(rows)
        if job.get("pending") != card_id or not card_id:
            raise ValueError("This question has already been answered.")
        card = next(card for card in job["cards"] if card["id"] == card_id)
        actions = card.get("actions", [])
        if action_id is not None:
            choice=next((index for index,item in enumerate(actions) if item.get("id")==action_id),None)
        selections = []
        if type(choice) is int and 0 <= choice < len(actions):
            selected = actions[choice]
            text = selected["prompt"]
            fields = {field["key"]: field for field in selected.get("fields", [])}
            if fields:
                values = {} if values is None else values
                required = {key for key, field in fields.items() if field.get("required")}
                if not isinstance(values, dict) or not required <= values.keys() <= fields.keys():
                    raise ValueError("Complete the required fields.")
                for key, value in values.items():
                    field = fields[key]
                    options = dict((option["value"], option.get("label", option["value"]))
                                   if isinstance(option, dict) else (str(option), str(option))
                                   for option in field.get("options") or ())
                    if (field["type"] == "number" and (
                                type(value) not in (float, int)
                                or type(value) is float and not math.isfinite(value))
                            or field["type"] == "text" and (
                                not isinstance(value, str) or key in required and not value.strip())
                            or field["type"] == "select" and (
                                not isinstance(value, str) or value not in options)):
                        raise ValueError(f"Invalid field: {field['label']}")
                    if field["type"] == "select":
                        selections.append({"field": field["label"], "label": options[value]})
                if values:
                    text += "\n" + json.dumps(values, ensure_ascii=False)
        elif card.get("confirmation") or not isinstance(text,str) or not text.strip():
            raise ValueError("Select one of the available options.")
        question = [card.get("title"), *(block["text"] for block in card.get("blocks", ())
                                        if block["kind"] == "markdown")]
        question.extend(f"{index}. {action['label']}" for index, action in enumerate(actions, 1)
                        if action.get("label"))
        input_ids=workspace.add_inputs(list(files))
        session.record("user_answer",identifier,answer=text,card=card_id,choice=choice,values=values,input_ids=input_ids,
                       attachments=attachment_references(workspace.inventory(), input_ids) if input_ids else [],
                       question="\n\n".join(part for part in question if part),
                       **({"selections": selections} if selections else {}))
        return card.get("confirmation")=="delete_workspace" and choice==0


def serve_apps(root, port, provider=None):
    store = Workspaces(root)
    browser = Browser()
    harness = Harness(store, browser, **({"provider": provider} if provider else {}))
    queue = Queue(harness)

    class Handler(BaseHTTPRequestHandler):
        def send(self, status, body, mime="application/json", *, sandbox=None, attachment=None):
            payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime + ("; charset=utf-8" if mime.startswith("text/") or mime in {
                "application/json", "application/javascript"} else ""))
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if attachment is not None:
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(attachment, safe=""))
            policy = f"sandbox {sandbox}; {SITE_POLICY}" if sandbox else (
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
            self.send_header("Content-Security-Policy", policy)
            if sandbox:
                self.send_header("Access-Control-Allow-Origin", "null")
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def read(self, content_type, limit):
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get_content_type() != content_type or not 0 < length <= limit:
                raise ValueError("Invalid request format or size.")
            return self.rfile.read(length)

        def handle_request(self, post):
            host = self.headers.get("Host")
            if host not in {f"localhost:{self.server.server_port}", f"127.0.0.1:{self.server.server_port}"}:
                return self.send(403, {"error": "Invalid request origin."})
            if post and self.headers.get("Origin") not in {None, "http://" + host}:
                return self.send(403, {"error": "Invalid request origin."})
            path = urlsplit(self.path).path.strip("/")
            route = path.split("/")
            tab_header = self.headers.get("X-Ergon-Tab", "")
            if tab_header and not ID.fullmatch(tab_header):
                return self.send(400, {"error":"Invalid browser session."})
            try:
                if not post and path == "api/trial-budget":
                    try:
                        check_paid_trial()
                    except (RuntimeError, ValueError) as exc:
                        return self.send(409, {"error": str(exc)})
                    return self.send(200, {"off_peak": True, "budget_yuan": BUDGET_YUAN})
                if post and path == "api/transcribe":
                    return self.send(200, transcribe(self.read("audio/wav", 8 * 1024 * 1024)))
                if post and path == "api/import/inspect":
                    manifest, _, _ = bundles.inspect(self.read("application/octet-stream", bundles.LIMIT))
                    return self.send(200, manifest)
                body = {}
                if post:
                    limit = (2 * bundles.LIMIT if path=="api/import" else 128 * 1024 * 1024
                             if path=="api/messages" or path.endswith("/answer") else 2 * 1024 * 1024)
                    body = json.loads(self.read("application/json", limit))
                    if not isinstance(body, dict):
                        raise ValueError("Send a JSON object.")
                if not post and path in STATIC:
                    name = STATIC[path]
                    return self.send(200, (WEB / name).read_bytes(), mimetypes.guess_type(name)[0])
                if not post and path == "api/workspaces":
                    return self.send(200, store.list())
                if post and path == "api/home/reset":
                    store.home(tab_header or "default",reset=True)
                    return self.send(200,{})
                if len(route) == 4 and route[:2] == ["api", "ui"] and ID.fullmatch(route[2]):
                    tab, verb = route[2:]
                    if post and verb == "snapshot":
                        workspace = store.get(body["workspace"])
                        return self.send(200, browser.update(tab, workspace.root.name, body["view"],body["elements"],
                                                             body.get("surface","live")))
                    if post and verb == "reply":
                        return self.send(200, browser.reply(tab, body["id"], body["result"]))
                    if not post and verb == "commands":
                        return self.send(200, browser.poll(tab))
                if post and path == "api/messages":
                    ws = store.get(body["workspace"]) if body.get("workspace") else store.home(
                        tab_header or body.get("tab") or "default")
                    prompt = body.get("prompt")
                    tab = body.get("tab", "")
                    if not isinstance(prompt, str) or not prompt.strip():
                        raise ValueError("Describe what you want to do.")
                    if tab and (not isinstance(tab, str) or not ID.fullmatch(tab)):
                        raise ValueError("Invalid browser session.")
                    identifier = harness.submit(ws, prompt, body.get("files", []),
                                                annotations(body.get("annotations", [])), tab)
                    queue.wake(ws)
                    return self.send(202, {"id": identifier})
                if post and path == "api/import":
                    payload = base64.b64decode(body.pop("package"), validate=True)
                    return self.send(200, bundles.install(store, payload, **body))
                if len(route) < 3 or route[:2] != ["api", "workspaces"]:
                    return self.send(404, {"error": "Endpoint not found."})
                ws = store.home(tab_header or "default") if route[2]=="home" else store.get(route[2])
                action = route[3] if len(route) > 3 else "view"
                if not post and action == "history":
                    return self.send(200, ws.session.history())
                if not post and action == "current":
                    rows = ws.session.next_work()
                    return self.send(200, {"id": rows[0]["round"] if rows else None})
                if not post and action == "job" and len(route) == 5 and ID.fullmatch(route[4]):
                    rows = ws.session.round(route[4])
                    after = parse_qs(urlsplit(self.path).query).get("after", [""])[0]
                    return self.send(200, {"same": True} if after == str(len(rows)) else round_view(rows))
                if (not post and action == "job" and len(route) == 7 and ID.fullmatch(route[4])
                        and route[5] == "calls"):
                    result = exchange(ws.session.round(route[4]), unquote(route[6]))
                    return self.send(200 if result else 404, result or {"error": "Tool exchange not found."})
                if post and action == "answer":
                    identifier = body.pop("run")
                    delete=answer(ws, identifier, body.pop("card"), **body)
                    if delete:
                        ws.session.record("workspace_exited",identifier,workspace="")
                        ws.session.record("complete",identifier)
                        store.remove(ws)
                        return self.send(200,{"deleted":True})
                    queue.wake(ws)
                    return self.send(202, {"id": identifier})
                if post and action == "compact":
                    return self.send(200, harness.compact(ws))
                if post and action == "interaction":
                    if set(body) - {"event", "target", "point"} or body.get("event") not in {"navigate", "annotate"}:
                        raise ValueError("Invalid activity record.")
                    if not isinstance(body.get("target"), str) or len(body["target"]) > 1200:
                        raise ValueError("Invalid activity target.")
                    ws.log(body.pop("event"), **body)
                    return self.send(200, {})
                if ws.root.name != "home":
                    if not post and action == "site" and len(route) >= 6:
                        name = "/".join(map(unquote, route[5:]))
                        contents = ws.site_file(route[4], name)
                        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                        if mime == "text/html":
                            bridge = b'<script src="/project-bridge.js"></script>'
                            position = contents.lower().find(b">") + 1 if contents.lower().startswith(b"<!doctype") else 0
                            contents = contents[:position] + bridge + contents[position:]
                        return self.send(200, contents, mime, sandbox=APPLICATION_SANDBOX)
                    if post and action == "call":
                        return self.send(200, ws.call(body["name"], body["args"], version=body.get("version"),
                                                     revision=body.get("revision"), preview=body.get("preview"),
                                                     teaching=body.get("teaching", False), source="workbench"))
                    if post and action == "preview":
                        return self.send(200, ws.preview())
                    if not post and action == "versions":
                        return self.send(200,ws.versions())
                    if post and action == "rename":
                        return self.send(200,store.rename(ws,body["name"]))
                    if post and action == "delete":
                        if body.get("confirmed_name") != ws.metadata()["title"]:
                            return self.send(409,{"error":"Confirm the current workspace name before deleting it."})
                        if ws.session.next_work():
                            return self.send(409,{"error":"There is still work running in this workspace."})
                        store.remove(ws)
                        return self.send(200,{"deleted":True})
                    if not post and action == "view":
                        params = parse_qs(urlsplit(self.path).query)
                        return self.send(200, ws.view(params.get("preview", [None])[0]))
                    if not post and action == "inputs" and len(route) == 4:
                        params = parse_qs(urlsplit(self.path).query)
                        return self.send(200, attachment_list(ws, offset=int(params.get("offset", ["0"])[0]),
                            limit=int(params.get("limit", ["20"])[0]), query=params.get("query", [""])[0],
                            preview=params.get("preview", [None])[0]))
                    if not post and action == "inputs" and len(route) == 5:
                        input_id = route[4]
                        params = parse_qs(urlsplit(self.path).query)
                        inventory, directory = ws.input_storage(params.get("preview", [None])[0])
                        name = inventory.get(input_id) if input_id.isascii() and input_id.isdecimal() else None
                        mime = mimetypes.guess_type(name)[0] if name else None
                        if name and params.get("download") == ["1"]:
                            return self.send(200, (directory / input_id).read_bytes(),
                                             "application/octet-stream", attachment=name)
                        if name and params.get("view") == ["rows"]:
                            content = (directory / input_id).read_bytes()
                            return self.send(200, attachment_rows(name, content,
                                start_line=int(params.get("start_line", ["1"])[0]),
                                line_count=int(params.get("line_count", ["1"])[0]),
                                sheet=params.get("sheet", [None])[0]))
                        if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                            return self.send(404, {"error": "Image not found."})
                        return self.send(200, (directory / input_id).read_bytes(), mime)
                    if not post and action == "exports":
                        return self.send(200, bundles.catalog(ws)[2])
                    if not post and action == "artifacts" and len(route) == 5:
                        identifier = unquote(route[4])
                        params = parse_qs(urlsplit(self.path).query)
                        content = ws.artifact(identifier, params.get("preview", [None])[0])
                        if content is None:
                            return self.send(404, {"error": "Artifact not found."})
                        mime=mimetypes.guess_type(identifier)[0]
                        if mime not in {"image/png","image/jpeg","image/webp","image/gif","image/svg+xml",
                                        "text/html","text/plain","text/csv","text/markdown","application/pdf",
                                        "application/json"}:
                            mime="application/octet-stream"
                        sandbox = ARTIFACT_SANDBOX if mime in {"text/html", "image/svg+xml"} else None
                        return self.send(200, content, mime, sandbox=sandbox)
                    if post and action == "export":
                        manifest, package = bundles.export(ws, **body)
                        return self.send(200, {"manifest": manifest, "package": base64.b64encode(package).decode()})
                    if post and action == "publish":
                        return self.send(200, ws.release(body["draft"]))
                    if post and action == "rollback":
                        return self.send(200, ws.rollback(body["active"]))
                return self.send(404, {"error": "Endpoint not found."})
            except (ValueError, KeyError, TypeError, OSError, RuntimeError, SyntaxError) as exc:
                return self.send(400, {"error": str(exc)})

        def do_GET(self):
            self.handle_request(False)

        def do_POST(self):
            self.handle_request(True)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        harness.origin=f"http://127.0.0.1:{server.server_port}"
        for identifier in [item["id"] for item in store.list()]:
            ws = store.get(identifier)
            if ws.session.next_work():
                queue.wake(ws)
        print(f"Ergon http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
