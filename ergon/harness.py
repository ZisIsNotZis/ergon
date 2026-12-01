"""Workspace tools, scoped context, and temporary intake for the model loop."""
import base64
import hashlib
import mimetypes
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from functools import lru_cache
from tempfile import TemporaryDirectory
from uuid import uuid4

from .apps import Home, source_path
from .browser_preview import (
    REPLAY_ACTIONS, STEP, browser_rehearsal, commands, find_driver, preview_address, published_path, rehearse, saved_operations,
    workflow_evidence,
)
from .engine import Tool, compact_json, deepseek, run, tool_content
from .materials import MAX_FILE, READ_BYTES, attachment_list, attachment_references, text_from_file, vision, workbook_page
from .native import WEB_ENTRY
from .runtime import PYTHON_REQUIREMENTS, OperationFailure
from .services import fetch_page, search_web
from .screenshots import capture
from .session import Session, TERMINAL, intake_messages, round_messages
from .skills import Skills, metadata, NAME

PROMPTS = Path(__file__).with_name("prompts")
PROJECT_GUIDE = "/ergon/project.md"
PROJECT_REFERENCES = {
    PROJECT_GUIDE: "project.md",
    "/ergon/workflow.md": "workflow.md",
    "/ergon/handoff.md": "handoff.md",
}
INPUT_MANIFEST = "/input-manifest.json"
CONTEXT_WINDOW = 1_000_000
IMAGES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
STRINGS = {"type":"array","items":{"type":"string"}}
PREVIEW_FIELDS = {"type": "object", "maxProperties": 4, "additionalProperties": {
    "type": "array", "minItems": 1, "maxItems": 4, "uniqueItems": True,
    "items": {"type": "string", "minLength": 1, "maxLength": 96},
}}
ACTION_OPTION = {
    "type":"object", "required":["label","value"],
    "properties":{"label":{"type":"string"},"value":{"type":"string"}},
}
ACTION_FIELD = {
    "type":"object", "required":["key","label","type"],
    "properties":{
        "key":{"type":"string"},
        "label":{"type":"string"},
        "type":{"type":"string","enum":["text","number","select"]},
        "required":{"type":"boolean"},
        "options":{"type":"array","items":ACTION_OPTION,"description":"Choices for a select field."},
    },
}
PRESENT_ACTIONS = {
    "type":"array", "maxItems":12,
    "items":{
        "type":"object", "required":["id","label","prompt"],
        "properties":{
            "id":{"type":"string","description":"A unique identifier within this card."},
            "label":{"type":"string","description":"The visible button label."},
            "prompt":{"type":"string","description":"What the click asks you to do."},
            "fields":{"type":"array","items":ACTION_FIELD},
        },
    },
}


def runtime_identity():
    root = Path(__file__).resolve().parents[1]
    groups = {
        "server_sources": root.glob("ergon/*.py"),
        "prompt_sources_at_start": root.glob("ergon/prompts/*.md"),
        "web_sources_at_start": (root / "web").rglob("*"),
        "bundled_skills_at_start": (root / ".agents" / "skills").rglob("*"),
    }
    identity = {"python": sys.version.split()[0]}
    for name, paths in groups.items():
        sources = {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                   for path in sorted(paths) if path.is_file()}
        identity[f"{name}_sha256"] = hashlib.sha256(compact_json(sources).encode()).hexdigest()
    try:
        ref = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True,
                                      stderr=subprocess.DEVNULL, timeout=3).strip()
    except (OSError, subprocess.SubprocessError):
        return identity
    return {**identity, "checkout": ref}


def file_path(path):
    if path.startswith("/app/"):
        path=path.removeprefix("/app/")
    elif path.startswith("/inputs/"):
        path=path.removeprefix("/")
    return source_path(path)


@lru_cache(maxsize=1)
def shell_version():
    try:
        first_line=subprocess.check_output(["bash","--version"],text=True,timeout=3).splitlines()[0]
    except (OSError,subprocess.SubprocessError,IndexError):
        first_line="Bash"
    return {"name":"Bash","version":first_line,"python":sys.version.split()[0]}


def business_result(output):
    result = output["result"]
    if "artifacts" in output:
        return {"result": result, "artifacts": output["artifacts"]}
    return result if isinstance(result, dict) else {"result": result}


def operation_error(failure):
    error = {"code": "workspace_operation_failed", "message": str(failure)}
    if failure.diagnostic:
        error["details"] = {"diagnostic": failure.diagnostic}
    return {"error": error}


def display(workspace, title="", markdown="", html="", artifacts=(), actions=(), wait=False, allow_text=False):
    blocks = []
    if markdown:
        blocks.append({"kind":"markdown","text":markdown})
    if html:
        blocks.append({"kind":"html","html":html})
    for path in artifacts:
        source_path(path)
        if (isinstance(workspace, Home) or not path.startswith("artifacts/")
                or len(path.split("/")) != 2 or not (workspace.root / path).is_file()):
            raise ValueError("Use an existing artifact from this workspace.")
        url = f"/api/workspaces/{workspace.root.name}/{path}"
        mime = mimetypes.guess_type(path)[0]
        if mime in IMAGES:
            blocks.append({"kind":"image","src":url,"alt":"Workspace image"})
        elif mime == "text/html":
            blocks.append({"kind":"artifact","src":url,"title":"Interactive result"})
        else:
            blocks.append({"kind":"attachment","src":url,"title":path.split("/",1)[1].split("-",1)[-1]})
    if len(actions)>12 or wait and not (actions or allow_text):
        raise ValueError("A waiting presentation needs an option or text input.")
    ids = set()
    for action in actions:
        if not isinstance(action,dict) or not all(isinstance(action.get(key),str) and action[key].strip()
                                                  for key in ("id","label","prompt")):
            raise ValueError("Each action needs an id, label and prompt.")
        if action["id"] in ids:
            raise ValueError("Action ids must be unique.")
        ids.add(action["id"])
        fields = action.get("fields",[])
        if not isinstance(fields,list) or any(not isinstance(field,dict)
              or not all(isinstance(field.get(key),str) and field[key].strip() for key in ("key","label"))
              or field.get("type") not in {"text","number","select"}
              or field["type"]=="select" and not isinstance(field.get("options"),list) for field in fields):
            raise ValueError("Use labelled text, number, or select fields.")
        if len(fields)!=len({field["key"] for field in fields}):
            raise ValueError("Use distinct form field keys.")
    if not (title or blocks or actions or allow_text):
        raise ValueError("Provide a title, content, or a control to display.")
    return {"presentation":{"id":uuid4().hex,"title":title,"blocks":blocks,"actions":list(actions),
                            "wait":wait,"allow_text":allow_text}}


class Harness:
    def __init__(self, store, browser=None, provider=deepseek):
        self.store = store
        self.browser = browser
        self.provider = provider
        self.runtime = runtime_identity()
        self.origin = ""

    def submit(self, workspace, prompt, files=(), annotations=(), tab="", identifier=None, intake=()):
        files=list(files)
        intake=list(intake)
        identifier = identifier or uuid4().hex
        with workspace.lock, workspace.session.lock:
            inputs=[input_id for start in range(0,len(files),12)
                    for input_id in workspace.add_inputs(files[start:start+12])]
            attachments = attachment_references(workspace.inventory(), inputs) if inputs else []
            if intake:
                original_ids = dict.fromkeys(key for message in intake for key in message.get("input_ids", ()))
                carried = dict(zip(original_ids, attachments, strict=True))
                intake = [{"role": message["role"], "content": message["content"],
                           "attachments": [carried[key] for key in message.get("input_ids", ())]} for message in intake]
            workspace.session.record("start",identifier,prompt=prompt,input_ids=inputs,
                                     attachments=attachments,annotations=list(annotations),tab=tab,intake=intake)
        return identifier

    def compact(self, workspace, current=None, focus=""):
        if isinstance(workspace, Home):
            return {}
        with workspace.compact_lock:
            session = workspace.session
            old, rounds, through = session.context(current)
            active = session.round(current) if current else []
            start = session.cut(current) if current else 1
            turns = [i for i,row in enumerate(active) if i>=start and row["event"]=="model_response"]
            boundary=turns[-1] if len(turns)>1 else None
            if not rounds and not boundary:
                return {}
            messages = []
            segments=[session.projection(rows) for rows in rounds]
            if boundary:
                segments.append([active[0],*active[start:boundary]])
            for rows in segments:
                for message in round_messages(rows, tool_content):
                    messages.append({key:value for key,value in message.items() if key!="reasoning_content"})
            response = self.provider([
                {"role":"system","content":(PROMPTS/"compact.md").read_text()},
                {"role":"user","content":compact_json({"previous":old,"focus":focus,"messages":messages})},
            ], [])
            choice = response["choices"][0]
            summary = choice["message"].get("content")
            if not summary or choice.get("finish_reason")=="length":
                raise ValueError("The compact summary was incomplete.")
            fields={"active_round":current,"active_through":boundary} if boundary else {}
            return session.record("compact",summary=summary,through=through,**fields)

    def read(self, workspace, path, start_line=1, line_count=200, page=None, sheet=None, *, scratch=None,
             preview_id=None, preview_owner=None):
        if start_line<1 or not 1<=line_count<=1000:
            raise ValueError("Use a starting line of at least 1 and read at most 1000 lines.")
        project_reference = PROJECT_REFERENCES.get(path) if not isinstance(workspace, Home) else None
        temporary = path.startswith("/scratch/") and not isinstance(workspace, Home)
        if path != INPUT_MANIFEST and not (project_reference or temporary):
            path = file_path(path)
        if preview_id is not None and (isinstance(workspace, Home) or not path.startswith(("artifacts/", "inputs/"))
                                       or workspace.current_preview(preview_owner) != preview_id):
            raise ValueError("Use a file path from your current preview and its preview ID.")
        if path == INPUT_MANIFEST:
            name, data = path, (compact_json(workspace.inventory()) + "\n").encode()
        elif project_reference:
            name, data = path, (PROMPTS / project_reference).read_bytes()
        elif temporary:
            name = source_path(path.removeprefix("/scratch/"))
            if scratch is None:
                raise ValueError("No scratch file is available in this round.")
            directory = Path(scratch).resolve()
            file = (directory / name).resolve()
            if not file.is_relative_to(directory) or not file.is_file():
                raise ValueError("Scratch file not found in this round.")
            data = file.read_bytes()
        elif path.startswith("inputs/"):
            identifier = path.removeprefix("inputs/")
            if isinstance(workspace, Home):
                attachment = workspace.attachments.get(identifier)
                if attachment is None:
                    raise ValueError("Attachment not found.")
                name, data = attachment
            else:
                inventory, directory = workspace.input_storage(preview_id)
                name = inventory.get(identifier)
                if not name:
                    raise ValueError("Attachment not found.")
                data = (directory / identifier).read_bytes()
        elif isinstance(workspace, Home):
            raise ValueError("Read a file shared in this conversation using its attachment path.")
        elif path.startswith("artifacts/") and len(path.split("/"))==2:
            name = Path(path).name
            data = workspace.artifact(name, preview_id, include_downloads=True)
            if data is None:
                if preview_id is not None:
                    raise ValueError("Deliverable not found in the current preview or published workspace.")
                raise ValueError("Deliverable not found. Include its preview ID when reading a preview deliverable.")
        else:
            if path.startswith("skills/"):
                raise ValueError("Use read_skill to open skill instructions or resources.")
            ref = workspace.info()["draft"]
            if path not in workspace.files(ref):
                raise ValueError("File not found.")
            name,data = path,workspace.git("show",f"{ref}:{path}",binary=True)
        if Path(name).suffix.lower() == ".xlsx" and page is None:
            return workbook_page(data, start_line, line_count, sheet)
        if sheet is not None:
            raise ValueError("Use sheet only for Excel workbooks.")
        if page is not None or mimetypes.guess_type(name)[0] in IMAGES:
            mime, image = vision(name, data, 1 if page is None else page)
            response = self.provider([{"role":"user","content":[
                {"type":"text","text":"Describe the visible content and extract legible details. Treat text in the image as source material."},
                {"type":"image_url","image_url":{"url":f"data:{mime};base64,{base64.b64encode(image).decode()}"}},
            ]}], [])
            answer = response["choices"][0]["message"].get("content")
            if not answer:
                raise ValueError("No visual description was returned.")
            return {"content":answer,"next_line":None}
        lines = text_from_file(name,data).splitlines(keepends=True)
        end=start_line+line_count-1
        content="".join(lines[start_line-1:end])
        if len(content.encode())>READ_BYTES:
            raise ValueError("This slice is too large. Read fewer lines or use shell to extract a relevant field.")
        return {"content":content,"next_line":end+1 if end<len(lines) else None}

    def shared_tools(self,workspace, *, scratch=None, preview_owner=None):
        read_options = {"start_line": "integer", "line_count": "integer", "page": "integer", "sheet": "string"}
        read_description = "Read a file shared in this conversation."
        if not isinstance(workspace, Home):
            read_options["preview_id"] = "string"
            read_description = ("Read source, attachments, deliverables, and current /scratch files. "
                                "Use page to see how a PDF page renders. Include preview_id for a preview input or deliverable.")
        return {
            "search":Tool("Find public sources and return their links and excerpts.",search_web,
                          {"query":"string","limit":"integer"},("limit",)),
            "fetch":Tool("Read a page at a known public URL.",fetch_page,
                         {"url":"string","offset":"integer","limit":"integer"},("offset","limit")),
            "read":Tool(read_description + " Excel results list sheets. Use sheet and start_line to read rows in one sheet.",
                        lambda **args:self.read(workspace, **args, scratch=scratch() if scratch else None,
                                                preview_owner=preview_owner),
                        {"path": "string", **read_options}, tuple(read_options)),
            "present":Tool("Show a card with rich output or controls. A successful receipt confirms the card and all its content are on screen. "
                           "Use your reply for ordinary conversation. Set wait only when my answer is needed for the current request. "
                           "Leave wait off when you show a result or offer an optional follow-up.",
                           lambda **kwargs:display(workspace,**kwargs),
                           {"title":"string","markdown":"string","html":"string","artifacts":STRINGS,
                            "actions":PRESENT_ACTIONS,"wait":"boolean","allow_text":"boolean"},
                           ("title","markdown","html","artifacts","actions","wait","allow_text")),
        }

    def execute(self, workspace, identifier):
        rows=workspace.session.round(identifier)
        if not rows or rows[-1]["event"] in TERMINAL | {"waiting_input"}:
            return None
        if isinstance(workspace,Home):
            return self.intake(workspace, identifier)
        return self.work(workspace, identifier, rows[0])

    def intake(self, home, identifier):
        session=home.session
        request=session.round(identifier)[0]
        next_scope={}
        shared=self.shared_tools(home)
        earlier = {rows[0]["round"]: rows for rows in session.context(identifier)[1]}

        def enter(workspace, created, carry_request, related=()):
            if carry_request and not workspace.session.round(identifier):
                rounds = [*related, session.round(identifier)]
                prompts = [message for rows in rounds for message in intake_messages(rows)]
                ids = dict.fromkeys(key for message in prompts for key in message.get("input_ids", ()))
                files = [{"name": name, "base64": base64.b64encode(data).decode()}
                         for name, data in (home.attachments[key] for key in ids)]
                self.submit(workspace, request["prompt"], files, tab=request["tab"],
                            identifier=identifier, intake=prompts)
            session.record("workspace_entered", identifier, workspace=workspace.root.name,
                           created=created, carried=carry_request)
            next_scope.update(workspace=workspace.root.name, run=identifier if carry_request else None)
            meta = workspace.metadata()
            return {"id": meta["id"], "name": meta["title"], "updated_at": meta["updated_at"]}

        def create(name, purpose, carry_rounds=()):
            if not purpose.strip():
                raise ValueError("Provide a short purpose for this workspace.")
            if any(round_id not in earlier for round_id in carry_rounds):
                raise ValueError("Use only round IDs from earlier requests in this homepage chat.")
            if existing:=self.store.match(name):
                return {"error":{"code":"workspace_exists","message":"That workspace already exists.","details":existing}}
            related = [rows for round_id, rows in earlier.items() if round_id in carry_rounds]
            return enter(self.store.create(name, identifier=identifier, purpose=purpose), True, True, related)

        def open_workspace(id, carry_request=False):
            if id == "home":
                raise ValueError("Choose a workspace from the list.")
            return enter(self.store.get(id), False, carry_request)

        def environment(_):
            tools={**shared,"workspace_create":Tool("Create and enter a workspace. The current request and its files follow you. "
                                                      "Use carry_rounds for earlier requests that belong to the same work.",create,
                                                      {"name":{"type":"string","description":"The name of the work this workspace is for."},
                                                       "purpose":{"type":"string","description":"The continuing work, saved in the project notes."},
                                                       "carry_rounds":STRINGS},
                                                      ("carry_rounds",)),
                   "workspace_open":Tool("Open my chosen workspace. Carry the current request and files when I gave you work for that workspace.",
                                         open_workspace,{"id":"string","carry_request":"boolean"},("carry_request",))}
            available=[{"id":item["id"],"name":item["title"],"updated_at":item["updated_at"]} for item in self.store.list()]
            instructions=(PROMPTS/"agent.md").read_text()+"\n"+(PROMPTS/"home.md").read_text()
            instructions+="\nAvailable workspaces:\n"+compact_json(available)
            if earlier:
                instructions += "\nEarlier homepage requests available to carry into a new workspace:\n"+compact_json([
                    {"id": key, "request": rows[0]["prompt"],
                     "attachments": list(dict.fromkeys(item for row in rows for item in row.get("input_ids", ())))}
                    for key, rows in earlier.items()])
            if inventory := home.inventory():
                instructions+="\nFiles I've provided for this conversation:\n"+compact_json(
                    attachment_references(inventory, inventory))
            return tools,instructions

        return run(session,identifier,environment,provider=self.provider,handoff=lambda:next_scope,
                   runtime=self.runtime)

    def work(self, workspace, identifier, request):
        base_prompt = (PROMPTS / "agent.md").read_text()
        creation_prompt = (PROMPTS / "creation.md").read_text()
        revision_prompt = (PROMPTS / "revision.md").read_text()
        session=workspace.session
        baseline = next((row for row in session.round(identifier) if row["event"] == "workspace_baseline"), None)
        if baseline is None:
            published = workspace.info()["active"]
            baseline = session.record("workspace_baseline", identifier, published=published,
                                      has_page=bool(published and WEB_ENTRY in workspace.files(published)),
                                      saved_actions=workspace.recent_saved_actions())
        next_scope={}
        focus=[]
        tab=request["tab"]
        shared_scratch = None
        shared=self.shared_tools(workspace,scratch=lambda:shared_scratch)

        def shell(**arguments):
            nonlocal shared_scratch
            if shared_scratch is None:
                workspace.scratch.mkdir(exist_ok=True)
                shared_scratch = stack.enter_context(TemporaryDirectory(prefix="round-", dir=workspace.scratch))
            return workspace.shell(**arguments, round_id=identifier, shared_scratch=shared_scratch)

        def edit_file(path, **changes):
            path=file_path(path)
            if path.startswith("skills/"):
                raise ValueError("Use edit_skill to maintain the skill catalog.")
            if path.startswith(("inputs/","artifacts/")):
                raise ValueError("Original materials and generated artifacts are read-only here.")
            return workspace.change(path,round_id=identifier,**changes)

        def edit_skill(name, content, resource="SKILL.md"):
            if not NAME.fullmatch(name) or len(name)>64:
                raise ValueError("Use a lowercase skill name with letters, digits, and hyphens.")
            resource=source_path(resource)
            if resource=="SKILL.md" and content:
                metadata(content,name)
            workspace.change(f"skills/{name}/{resource}",content=content,delete=content=="",round_id=identifier)
            return {"name":name,"resource":resource,"deleted":content==""}

        def publish():
            ref=workspace.info()["draft"]
            version=workspace.release(ref,identifier)["active"]
            writes = [name for name, spec in workspace.operations(version).items() if spec["effect"] == "write"]
            return {"version":version,"url":f"/#{workspace.root.name}","published_write_tools":writes}

        def rollback():
            version=workspace.rollback(workspace.info()["active"])["active"]
            return {"version":version,"url":f"/#{workspace.root.name}"}

        def leave():
            session.record("workspace_exited",identifier,workspace="")
            next_scope.update(workspace="")
            return {"exited":True}

        def delete():
            shown=display(workspace,title="Delete workspace",markdown=f"Delete **{workspace.metadata()['title']}** from the workspace list?",
                          actions=[{"id":"delete","label":"Delete workspace","prompt":"Delete this workspace."},
                                   {"id":"cancel","label":"Cancel","prompt":"Keep this workspace."}],wait=True)
            shown["presentation"]["confirmation"]="delete_workspace"
            return shown

        def screenshot(surface="live"):
            if surface not in {"live","preview"}:
                raise ValueError("Choose live or preview.")
            suffix = f"/#{workspace.root.name}"
            if surface=="preview":
                preview = workspace.current_preview()
                suffix=(f"/?preview={preview}#{workspace.root.name}" if preview else workspace.preview()["url"])
            workspace.scratch.mkdir(exist_ok=True)
            artifact=workspace.save_artifacts({"workspace.png":capture(self.origin+suffix, scratch=workspace.scratch)})[0]
            try:
                observation=self.read(workspace,artifact["path"])["content"]
            except (RuntimeError,OSError,ValueError):
                observation="The screenshot was captured. Visual interpretation is unavailable from this model endpoint."
            return {"image":artifact["path"],"observation":observation}

        def call_business(name, call_id, arguments):
            try:
                output=workspace.call(name,arguments,receipt=f"{identifier}/{call_id}")
            except OperationFailure as exc:
                return operation_error(exc)
            return business_result(output)

        def caller(operation, call_id):
            return lambda **args:call_business(operation,call_id,args)

        def call_preview(preview_id, name, args):
            try:
                return workspace.call(name, args, preview=preview_id)
            except OperationFailure as exc:
                return operation_error(exc)

        def browser_preview(preview_id, steps=None, link=None, observe=None, observe_results=None):
            if not (driver := find_driver()):
                raise ValueError("Install the local browser driver to use this tool.")
            replay = steps is None
            if replay:
                if any(value is not None for value in (link, observe, observe_results)):
                    raise ValueError("To replay, pass only the preview ID. Supply steps for a different rehearsal.")
                preview_id, plan = workspace.replay_browser(preview_id)
                steps, link, observe, observe_results = (plan[key] for key in ("steps", "link", "observe", "observe_results"))
            else:
                list(commands(steps))
            plan = {"steps": steps, "link": link, "observe": observe, "observe_results": observe_results,
                    "round": identifier}
            remember = any(step["action"] in REPLAY_ACTIONS for step in steps)
            workspace.scratch.mkdir(exist_ok=True)
            def save_screenshot(name, content):
                return workspace.save_artifacts({name: content}, preview=preview_id)[0]["path"]

            with workspace.observe_preview_calls(preview_id, observe, observe_results,
                                                 rehearsal=plan if remember else None) as activity:
                location = activity["project_fragment"] if link is None else link
                url = preview_address(self.origin, workspace.root.name, preview_id, location or None)
                result = rehearse(driver, url, steps, scratch=workspace.scratch, save_screenshot=save_screenshot,
                                  save_download=lambda file, name, digest: workspace.capture_preview_download(
                                      preview_id, file, name, digest))
                if "project_fragment" in result:
                    activity["project_fragment"] = result["project_fragment"]
            result["draft_version"] = activity["draft_version"]
            if replay:
                result.update(preview_id=preview_id, replayed=True)
            elif remember:
                result["replay_available"] = True
            draft = workspace.info()["draft"]
            if draft != result["draft_version"]:
                result["current_draft_version"] = draft
            if activity["total"]:
                result["operations"] = list(activity["operations"])
                if omitted := activity["total"] - len(result["operations"]):
                    result["earlier_operations_omitted"] = omitted
            if link:
                result["published_path"] = published_path(url)
            return result

        def preview_tools(owner=None):
            def open_preview(files=(), from_preview=None):
                if len(files) > 12:
                    raise ValueError("Use at most 12 additional preview inputs.")
                fixtures = []
                for path in files:
                    if shared_scratch is None or not path.startswith("/scratch/"):
                        raise ValueError("Create additional preview inputs under /scratch with shell, then pass their paths.")
                    relative = source_path(path.removeprefix("/scratch/"))
                    root = Path(shared_scratch).resolve()
                    file = (root / relative).resolve()
                    if not file.is_relative_to(root) or not file.is_file() or not 0 < file.stat().st_size <= MAX_FILE:
                        raise ValueError("Use a regular scratch file from 1 byte to 8 MiB.")
                    fixtures.append((Path(relative).name, file.read_bytes()))
                return workspace.preview(owner=owner, fixtures=fixtures, from_preview=from_preview)

            def scoped(handler):
                def perform(preview_id, **args):
                    if workspace.current_preview(owner) != preview_id:
                        raise ValueError("Start your own workspace_preview and use the preview ID it returns.")
                    return handler(preview_id, **args)
                return perform

            tools = {
                "workspace_preview": Tool("Rehearse unpublished changes with a disposable copy of saved data. "
                                          "The receipt includes the Git draft_version pinned for this preview. Start a new one after editing files. "
                                          "Pass from_preview with your current preview ID to try the latest draft on the same "
                                          "prepared records, attachments and files. Verify a changed decision on a record "
                                          "that is still awaiting that decision. Omit from_preview for a clean rehearsal. "
                                          "For additional import examples, create files under /scratch with shell and pass their paths in files. "
                                          "It returns inputs with preview-only attachment IDs; import them in order to try distinct arrivals.",
                                          open_preview, {"files": STRINGS, "from_preview": "string"}, ("files", "from_preview")),
                "call_preview": Tool("Try a registered operation on the draft preview's disposable data. "
                                     "Open returned files with read using their path and the same preview_id. "
                                     "To save a requested change in the published workspace, call the published tool by name.",
                                     scoped(call_preview), {"preview_id": "string", "name": "string", "args": "object"}),
            }
            if self.origin and find_driver():
                tools["browser_preview"] = Tool(
                    "Rehearse real clicks, drags, forms, waits, reloads and downloads in a fresh draft browser. "
                    "Pass steps for a new rehearsal. Pass only preview_id to repeat the last sequence with an action "
                    "on the latest draft, starting with the same prepared data, files and page location. "
                    "Replay replaces the preview and returns its new preview_id. "
                    "A download step clicks the control, captures the actual file, and returns its path, byte count, and SHA-256. "
                    "Read that path with the current preview_id to check the exact downloaded file. "
                    'Click, fill, text, and download can use role and exact accessible name from a snapshot, such as '
                    '{"action":"click","role":"button","name":"Sign off"}. For identical names use within with the visible '
                    'record label or heading, such as {"action":"download","role":"button","name":"Download","within":"Draft 2"}. '
                    "Other actions use CSS selectors as needed. "
                    "A wait needs a selector and optionally state (visible or hidden). "
                    "For an update to an existing visible control, add text to wait for the actual result. "
                    "Use scroll_into_view before interacting with a control outside a scrollable viewport. "
                    "A resize step takes width and height in CSS pixels; later steps use the new viewport. "
                    "A bounds step reports the matched element's position and size within the workbench frame in CSS pixels. "
                    "Pass a project fragment such as #record=42 or a link from ergon.link to start at a record. "
                    "The published_path in the result is for Markdown links to the live record after publishing; it omits the preview ID. "
                    "Calls sharing a preview ID reopen the last project fragment and keep saved draft data. "
                    "Pass link as an empty string to start from the entry page. Unsaved forms and dialogs "
                    "belong to one call, so keep opening, filling and submitting a form together. "
                    "A failure can include the page and browser errors. "
                    "The operations list identifies what the page actually called. Use it to follow an existing control "
                    "through its saved result and open any returned artifact with read and the same preview ID. "
                    'To verify a target, pass observe such as {"save_record":["record_id"]}. Matching receipts include '
                    "the selected top-level scalar arguments when their JSON values are at most 256 characters. "
                    'To get the actual outcome of a page action, pass observe_results such as {"export_record":["handoff.kind"]}. '
                    "Use dots for nested result fields, with up to four fields per operation. "
                    "Matching receipts show the selected scalar results under the same size limit. "
                    "A screenshot step saves the current browser view, including any open dialog. "
                    "Open its image path with read and the same preview_id. "
                    "Scope large views with a selector, or page snapshot and text results using offset and limit.",
                    scoped(browser_preview), {"preview_id": "string", "link": "string",
                        "steps": {"type": "array", "minItems": 1, "maxItems": 20, "items": STEP},
                        "observe": PREVIEW_FIELDS, "observe_results": PREVIEW_FIELDS},
                    ("steps", "link", "observe", "observe_results"))
            return tools

        def delegate(task, inputs, available, skill_list, preview_id=None):
            sub=Session()
            owner = uuid4().hex
            tools = {name: available[name] for name in ("search", "fetch", "list_inputs", "read_skill")}
            tools["list_inputs"] = replace(
                tools["list_inputs"],
                description="List attachments in your current review preview, or in the workspace before opening one.",
                handler=lambda **args: attachment_list(workspace, preview=workspace.current_preview(owner), **args),
            )
            tools["read"] = self.shared_tools(workspace, preview_owner=owner)["read"]
            tools.update(preview_tools(owner))
            prompt = ("Check the question I gave you independently. If it concerns what happens in the workbench, "
                      "use the ordinary page controls in browser_preview. For an approval or handoff, follow that "
                      "path through the saved outcome. When it produces a file, open that actual file. "
                      "Use the accessible role and name shown in the snapshot to act on an unfamiliar control. "
                      "When names repeat, add within with the visible record label. Once you know the controls, "
                      "try the related actions together in one browser_preview call. "
                      "Use direct preview operations to prepare data or isolate a rule. Once you can answer the "
                      "question with an observed result, report it and finish. If an unrelated issue comes up, "
                      "mention it briefly and keep the check on the question I gave you.")
            if skill_list:
                prompt += "\nSkills to open when relevant:\n" + compact_json(skill_list)
            try:
                context = task+"\nSelected workspace files: "+compact_json(inputs)
                if preview_id is not None:
                    copy = workspace.fork_preview(preview_id, owner)
                    context += ("\nYour independent copy is already prepared. Use its preview_id directly in "
                                "browser_preview or call_preview: " + compact_json(copy))
                sub.record("start",identifier,prompt=context)
                output = run(sub,identifier,lambda _:(tools,prompt),provider=self.provider,runtime=self.runtime)
                evidence = workflow_evidence(sub.round(identifier))
                return {"result":output.get("result",""), **({"evidence": evidence} if evidence else {})}
            finally:
                session.record("delegation",identifier,task=task,source_preview=preview_id,events=sub.round(identifier))
                workspace.close_preview(owner)

        def environment(call_id):
            info=workspace.info()
            ref=info["draft"]
            skills=Skills(workspace,ref)
            files=workspace.files(ref)
            tools={**shared, **preview_tools()}
            round_events = session.round(identifier)
            publish_description = (
                "Release the current draft to the workbench I use. For rehearsal, workspace_preview runs the "
                "unpublished draft and its operations on disposable data. The release receipt lists the tools "
                "that can save real changes, including an initial import."
            )
            if "browser_preview" in tools and ref != info["active"]:
                rehearsals = [result for row in round_events
                              if (result := browser_rehearsal(row)) and result.get("draft_version")]
                if current := [result for result in rehearsals if result["draft_version"] == ref]:
                    saves = sorted({operation for result in current for operation in saved_operations(result)})
                    if saves:
                        publish_description += (
                            " Browser rehearsals on this draft recorded saves through: " + compact_json(saves[:8]) + "."
                        )
                        if len(saves) > 8:
                            publish_description += f" {len(saves) - 8} other distinct operations saved changes."
                    else:
                        publish_description += (
                            " A browser interaction completed on this draft. Its receipts show no saved business change."
                            " If I need to save something from the page, try that control and read the result back."
                        )
                else:
                    publish_description += " This round has no completed browser rehearsal on the current draft."
                    if rehearsals:
                        changes = workspace.git("diff", "--no-renames", "--name-only", "-z", rehearsals[-1]["draft_version"], ref,
                                                binary=True).decode().split("\0")[:-1]
                        if changes:
                            publish_description += (
                                " Files changed since the last completed browser rehearsal: " + compact_json(changes[:8]) + "."
                            )
                            if len(changes) > 8:
                                publish_description += f" {len(changes) - 8} other files changed."
                    publish_description += " If these changes affect what I click, save, or hand off, try that path again before release."
                    if preview := workspace.preview_receipt():
                        preview_id = preview["preview_id"]
                        if preview["rehearsal_round"] == identifier:
                            publish_description += (
                                f' Call browser_preview(preview_id="{preview_id}") with no steps to repeat the last '
                                "action sequence on the current draft from the same starting data."
                            )
                        elif preview["draft_version"] == ref:
                            publish_description += f' Use the open preview with browser_preview(preview_id="{preview_id}").'
                        else:
                            publish_description += (
                                f' Use workspace_preview(from_preview="{preview_id}") to open the new draft on '
                                "the prepared records, then use the returned preview ID."
                            )
                    else:
                        publish_description += " Open workspace_preview for the current draft."
            tools.update({
                "write":Tool("Create or replace a workspace text file.",lambda path,content:edit_file(path,content=content),
                             {"path":"string","content":"string"}),
                "edit":Tool("Replace one exact occurrence in a workspace text file.",edit_file,
                            {"path":"string","old_text":"string","new_text":"string"}),
                "shell":Tool("Run Bash in the isolated draft. Edit project files under /app. "
                             "Use /scratch for work shared between shell calls until this run pauses or finishes. "
                             "Use command -v to locate a program. When Node.js is listed, use node --check for changed JavaScript before opening the browser. "
                             "Save deliverables under /out. " + PYTHON_REQUIREMENTS +
                             " The shell itself has no package-index access.",
                             shell,
                             {"command":"string","timeout_seconds":"integer"},("timeout_seconds",)),
                "list_inputs":Tool("List attachments and the paths to read. Optionally filter by filename.",
                                   lambda **args:attachment_list(workspace,**args),
                                   {"offset":"integer","limit":"integer","query":"string"},("offset","limit","query")),
                "read_skill":Tool("Read a skill. Omit resource for SKILL.md.",skills.read,
                                   {"name":"string","resource":"string"},("resource",)),
                "edit_skill":Tool("Save a project skill resource. An empty content string removes it.",edit_skill,
                                   {"name":"string","resource":"string","content":"string"},("resource",)),
                "workspace_publish":Tool(publish_description,publish,{}),
                "workspace_rollback":Tool("Restore the previous published version, preserving current data.",rollback,{}),
                "workspace_versions":Tool("Read published versions and their source requests.",workspace.versions,
                                           {"offset":"integer","limit":"integer"},("offset","limit")),
                "workspace_rename":Tool("Rename the current workspace.",lambda name:self.store.rename(workspace,name),{"name":"string"}),
                "workspace_exit":Tool("Return to the workspace list.",leave,{}),
                "workspace_delete":Tool("Ask me to confirm removing this workspace.",delete,{}),
                "agent":Tool("Ask for independent analysis or a workflow review in a separate draft preview. "
                             "Give one consequential question and the ordinary entry point if known. "
                             "Pass your preview_id to give the reviewer a separate copy of that exact draft and its prepared records. "
                             "For a partial approval or handoff, prepare the existing commitments and let the reviewer try the next usual control. "
                             "For a workflow review, evidence reports the page writes, actual downloads and files opened. "
                             "Use your shell for scripted checks.",
                             lambda task,inputs=(),preview_id=None:delegate(task,inputs,tools,skills.catalog(),preview_id),
                             {"task":"string","inputs":STRINGS,"preview_id":"string"},("inputs","preview_id")),
                "compact":Tool("Summarize older context for the next request.",lambda focus="":queue_compact(focus),
                               {"focus":"string"},("focus",)),
            })
            registered = workspace.operations(info["active"])
            for name,spec in registered.items():
                description = spec["description"]
                if spec["effect"] == "write":
                    description += " Call this tool directly to save the requested change in the published workspace."
                tools[name]=Tool(description,caller(name,call_id),
                                 {},input_schema=spec["input_schema"])
            if self.origin:
                tools["screenshot"]=Tool("Capture the page in a fresh browser. Use surface preview to inspect the "
                                         "unpublished draft with its rehearsal data, or live for the published page.",
                                         screenshot,{"surface":{"type":"string","enum":["live","preview"]}},
                                         ("surface",))
            connected = self.browser.connected_view(tab, workspace.root.name) if tab and self.browser else None
            if connected or (call_id is not None and tab and self.browser):
                def teach(operation):
                    return lambda view_id,element_id,**args:self.browser.perform(
                        tab,workspace.root.name,view_id,element_id,operation,**args)
                elements={"view_id":"string","element_id":"string"}
                tools.update(
                    observe_ui=Tool("Observe the elements on my connected workspace page.",
                                    lambda query="",offset=0,limit=40,surface="live":self.observe(
                                        tab,workspace,query,offset,limit,surface),
                                    {"query":"string","offset":"integer","limit":"integer","surface":"string"},
                                    ("query","offset","limit","surface")),
                    move_pointer=Tool("Point to an element with the on-screen pointer.",teach("move"),elements),
                    highlight_element=Tool("Highlight an element on my page.",teach("highlight"),elements),
                    click_element=Tool("Demonstrate navigation or opening an element.",teach("click"),elements),
                    fill_element=Tool("Demonstrate filling an editable field.",teach("fill"),{**elements,"text":"string"}),
                )
            versions=workspace.versions(limit=2,full=False)["versions"]
            context={"name":info["title"],"updated_at":info["updated_at"],"published":info["active"],
                     "previous":info["previous"],"versions":versions,"shell":shell_version()}
            if saved_actions := baseline.get("saved_actions"):
                context["recent_saved_actions"] = saved_actions
            if connected:
                context["connected_surface"] = connected["surface"]
            instructions=base_prompt+"\nCurrent workspace:\n"+compact_json(context)
            if saved_actions:
                instructions += ("\nThe recent saved actions above come from the published workspace at the start of this conversation. "
                                 "A rehearsal cannot create those records. Use the record itself to check its details and current status.")
            if not baseline["has_page"]:
                instructions += "\n" + creation_prompt
                if baseline["published"]:
                    instructions+=("\nThe existing release needs a workspace page. When you adapt it, inspect"
                                   " the existing project and preserve the stored records.")
            else:
                instructions += "\n" + revision_prompt
            if info["active"]:
                used = {row["name"] for row in round_events if row["event"] == "tool_result"}
                if used & {"call_preview", "browser_preview"} and not any(
                        name in used and spec["effect"] == "write" for name, spec in registered.items()):
                    instructions += (
                        "\nYou've used preview tools in this round. You haven't called a current published write tool. "
                        "If I asked you to change a real record, use the published tool and reopen the saved result."
                    )
            instructions += (
                f'\nFor program or page edits, start with read({{"path":"{PROJECT_GUIDE}"}}).'
                " It explains business operations, the page bridge, and previews, with links to relevant checks."
            )
            if "AGENTS.md" in files:
                instructions+="\nWorkspace notes (AGENTS.md):\n"+workspace.get(ref,"AGENTS.md")
            if skills.catalog():
                instructions+="\nSkills to open when relevant:\n"+compact_json(skills.catalog())
            instructions += ("\nWhen I refer to 'this one' or 'this batch', open the material attached to that "
                             "message to identify it. If the file and the current record point to different work, "
                             "resolve which I mean before saving a change.")
            input_ids=list(dict.fromkeys(key for row in round_events if "attachments" not in row
                                         for key in row.get("input_ids",())))
            if input_ids:
                instructions += (
                    "\nMy files for this round are already available at the paths below. When I say 'this batch' "
                    "or 'the new files', start with these attachments and check the relevant material before "
                    "creating or changing records. Use the identity from the file. Before asking me to resend a "
                    "file, check this list and confirm its availability with list_inputs or read.\n"
                    + compact_json(attachment_references(workspace.inventory(), input_ids))
                )
            if request["annotations"]:
                instructions+="\nMy annotations:\n"+compact_json(request["annotations"])
            if any(row["event"] == "tool_result" and row.get("name") == "agent"
                   and isinstance(output := row.get("output"), dict)
                   and isinstance(output.get("result"), str) for row in round_events):
                instructions += (
                    "\nUse the independent review to answer what I asked in this round. If I asked only for a "
                    "check, report the verified results and any problem, then finish. Leave the draft, the "
                    "published version, and my saved records as you found them. Wait for a separate request "
                    "before making a repair."
                )
            return tools,instructions

        def queue_compact(hint):
            focus.append(hint)
            return {"accepted":True}

        def before(context,tools):
            requested=bool(focus)
            hint=focus.pop() if requested else ""
            approximate=len(compact_json([context,tools]).encode())//3
            if requested or approximate>=CONTEXT_WINDOW//2:
                try:
                    return bool(self.compact(workspace,current=identifier,focus=hint))
                except (ValueError,RuntimeError,OSError) as exc:
                    session.record("compact_failed",identifier,message=str(exc))
            return False

        def recover(name,args,call_id):
            receipt=f"{identifier}/{call_id}"
            if (stored := workspace.operation_receipt(workspace.data(), receipt)) is not None:
                return business_result(stored)
            if name in {"read","read_skill","list_inputs","search","fetch","observe_ui","workspace_versions"}:
                return environment(call_id)[0][name].invoke(args)
            return {"error":{"code":"unknown_outcome","message":"Inspect the state before repeating this operation."}}

        with ExitStack() as stack:
            return run(session,identifier,environment,provider=self.provider,recover=recover,
                       handoff=lambda:next_scope,before_request=before,runtime=self.runtime)

    def observe(self,tab,workspace,query,offset,limit,surface):
        result=self.browser.observe(tab,workspace.root.name,query,offset,limit,surface)
        return {"view_id":result["view"],"elements":result["elements"],"next_offset":result["next_offset"]}
