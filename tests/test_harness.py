"""Regression checks for temporary intake, display replay and Compact."""
import base64
import csv
import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from shutil import which
from threading import Event
from openpyxl import Workbook

from ergon.apps import Workspaces
from ergon.app_server import answer
from ergon.engine import compact_json, tool_content
from ergon.harness import Harness, PROMPTS
from ergon.materials import attachment_rows
from ergon.session import Session, round_messages, round_view
from ergon.ui import Browser


def response(call=None, args=None, *, call_id=None):
    message = {"content": "Done"}
    if call:
        message = {"content": None, "tool_calls": [
            {"id": call_id or call, "type": "function", "function": {"name": call, "arguments": compact_json(args)}}]}
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if call else "stop"}]}


def upload(name, text):
    return {"name": name, "base64": base64.b64encode(text.encode()).decode()}


class HarnessTest(unittest.TestCase):
    @unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
    def test_reviewer_lists_copied_fixture_attachments(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Handoff")
            workspace.change("site/index.html", content="<h1>Handoff</h1>")
            main = iter(("shell", "workspace_preview", "agent", None))
            review = iter(("list_inputs", "read", None))

            def model(messages, tools):
                if any("\nSelected workspace files: " in m.get("content", "") for m in messages
                       if m.get("role") == "user"):
                    action = next(review)
                    if action == "list_inputs":
                        return response(action, {})
                    if action == "read":
                        inventory = json.loads(messages[-1]["content"])
                        start = next(m["content"] for m in messages if m["role"] == "user")
                        copy = json.loads(start.rsplit(": ", 1)[1])
                        self.assertNotEqual(copy["preview_id"], workspace.current_preview())
                        self.assertEqual(inventory["inputs"], [{"name": "case.txt", "path": "inputs/1"}])
                        return response(action, {"path": inventory["inputs"][0]["path"], "preview_id": copy["preview_id"]})
                    self.assertEqual(json.loads(messages[-1]["content"])["content"], "prepared")
                    return response()
                action = next(main)
                self.assertEqual("Use the independent review to answer what I asked" in messages[0]["content"], action is None)
                if action == "shell":
                    return response(action, {"command": "printf prepared > /scratch/case.txt"})
                if action == "workspace_preview":
                    return response(action, {"files": ["/scratch/case.txt"]})
                if action == "agent":
                    return response(action, {"task": "Read the prepared case.", "preview_id": workspace.current_preview()})
                self.assertEqual(json.loads(messages[-1]["content"])["result"], "Done")
                return response()

            harness = Harness(store, provider=model)
            identifier = harness.submit(workspace, "Check my prepared case.")
            self.assertEqual(harness.execute(workspace, identifier)["status"], "complete")
            self.assertEqual(workspace.inventory(), {})
            self.assertEqual(workspace.input_storage(workspace.current_preview())[0], {"1": "case.txt"})
            self.assertFalse(list(workspace.scratch.glob("review-preview-*")))
            workspace.close_preview()
            self.assertEqual(list(workspace.scratch.iterdir()), [])

    @unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
    def test_work_context_identifies_saved_actions_and_excludes_rehearsal(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Sign-off")
            workspace.change("site/index.html", content="<h1>Sign-off</h1>")
            workspace.change("app.py", content="""
def save(state, args):
    return {"result": {"ok": True}, "state": {"label": args["label"]}}

TOOLS = {name: {"description": "Save a label", "effect": "write",
                "input_schema": {"type": "object", "properties": {"label": {"type": "string"}},
                                 "required": ["label"]}, "handler": save}
         for name in ("issue_record", "try_record")}
""")
            workspace.release(workspace.info()["draft"])
            workspace.call("issue_record", {"label": "Signed through page"}, source="workbench")
            preview = workspace.preview()["preview_id"]
            workspace.call("try_record", {"label": "Temporary label"}, preview=preview)
            workspace.call("issue_record", {"label": "Saved through assistant"}, receipt="earlier/call")

            def model(messages, tools):
                instructions = messages[0]["content"]
                start = instructions.split("\nCurrent workspace:\n", 1)[1].splitlines()[0]
                actions = json.loads(start)["recent_saved_actions"]
                self.assertEqual([(item["operation"], item["source"], item["revision"]) for item in actions],
                                 [("issue_record", "workbench", 1), ("issue_record", "assistant", 2)])
                self.assertNotIn("Temporary label", instructions)
                self.assertNotIn("Signed through page", instructions)
                return response()

            harness = Harness(store, provider=model)
            round_id = harness.submit(workspace, "Find the signed record.")
            self.assertEqual(harness.execute(workspace, round_id)["status"], "complete")

    def test_large_result_keeps_small_fields_and_marks_omitted_collections(self):
        original = {"result": {"plan": "draft-17", "rows": ["设备"] * 10000, "matched": 10000},
                    "revision": 3, "artifacts": [{"path": "artifacts/plan.xlsx"}]}
        reply = json.loads(tool_content(original))
        self.assertEqual(reply["full_result_bytes"], len(compact_json(original).encode()))
        self.assertEqual(reply["partial_result"], {"result": {"plan": "draft-17",
                         "rows": {"omitted": True, "items": 10000}, "matched": 10000},
                         "revision": 3, "artifacts": [{"path": "artifacts/plan.xlsx"}]})
        self.assertEqual(len(original["result"]["rows"]), 10000)
        self.assertNotIn("error", reply)

    @unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
    def test_preview_and_published_operations_keep_the_same_error_detail(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Preview diagnostics")
            workspace.change("site/index.html", content="<h1>Work records</h1>")
            workspace.change("app.py", content="""
def estimate(state, args):
    raise TypeError("A prerequisite has no time yet")

TOOLS = {"estimate": {"description": "Estimate completion", "effect": "read",
                      "input_schema": {"type": "object", "properties": {}},
                      "handler": estimate}}
""")
            workspace.release(workspace.info()["draft"])
            calls = iter(("workspace_preview", "call_preview", "estimate", None))

            def model(messages, tools):
                name = next(calls)
                arguments = {}
                if name == "call_preview":
                    arguments = {"preview_id": json.loads(messages[-1]["content"])["preview_id"],
                                 "name": "estimate", "args": {}}
                return response(name, arguments)

            harness = Harness(store, provider=model)
            round_id = harness.submit(workspace, "Check this estimate in both contexts.")
            self.assertEqual(harness.execute(workspace, round_id)["status"], "complete")
            errors = [row["output"]["error"] for row in workspace.session.round(round_id)
                      if row["event"] == "tool_result" and row["name"] in {"call_preview", "estimate"}]
            self.assertEqual(len(errors), 2)
            self.assertEqual(errors[0], errors[1])
            self.assertEqual(errors[0]["code"], "workspace_operation_failed")
            self.assertIn("A prerequisite has no time yet", errors[0]["details"]["diagnostic"])

    @unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
    def test_first_delivery_keeps_its_guidance_after_publish_and_reply(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Intake")
            workspace.change("site/index.html", content="<h1>Intake</h1>")
            workspace.change("app.py", content="""
def record_item(state, args):
    return {"result": args["label"], "state": {"label": args["label"]}}

TOOLS = {"record_item": {"description": "Save an incoming item", "effect": "write",
                         "input_schema": {"type": "object", "properties": {"label": {"type": "string"}},
                                          "required": ["label"]},
                         "handler": record_item}}
""")
            creation = (PROMPTS / "creation.md").read_text()
            revision = (PROMPTS / "revision.md").read_text()
            replies = iter(("publish", "clarify", "save", "finish", "revise"))

            def model(messages, tools):
                step = next(replies)
                instructions = messages[0]["content"]
                if step == "revise":
                    self.assertIn(revision, instructions)
                    self.assertNotIn(creation, instructions)
                    return response()
                self.assertIn(creation, instructions)
                self.assertNotIn(revision, instructions)
                names = {tool["function"]["name"] for tool in tools}
                if step == "publish":
                    self.assertNotIn("record_item", names)
                    return response("workspace_publish", {})
                self.assertIn("record_item", names)
                if step == "clarify":
                    return response("present", {"markdown": "Which label belongs to this item?",
                                               "allow_text": True, "wait": True})
                if step == "save":
                    return response("record_item", {"label": messages[-1]["content"]})
                return response()

            harness = Harness(store, provider=model)
            first = harness.submit(workspace, "Build an intake workbench and save the incoming item.")
            self.assertEqual(harness.execute(workspace, first)["status"], "waiting_input")
            card = workspace.session.round(first)[-1]["card"]
            answer(workspace, first, card, text="Incoming part")
            reopened = Harness(store, provider=model)
            self.assertEqual(reopened.execute(workspace, first)["status"], "complete")
            self.assertEqual(workspace.data()["state"], {"label": "Incoming part"})
            self.assertEqual(sum(row["event"] == "workspace_baseline" for row in workspace.session.round(first)), 1)
            next_round = reopened.submit(workspace, "The item is ready to review.")
            self.assertEqual(reopened.execute(workspace, next_round)["status"], "complete")

    @unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
    def test_visual_read_uses_temporary_shell_files_without_saving_project_code(self):
        image = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLttAAAAABJRU5ErkJggg=="
        exchanges = iter([
            response("shell", {"command": "cp /inputs/1 /scratch/preview.png"}),
            response("read", {"path": "/scratch/preview.png"}),
            response(),
            response("read", {"path": "/scratch/preview.png"}),
            response(),
        ])

        def model(messages, tools):
            if isinstance(messages[0]["content"], list):
                self.assertEqual(messages[0]["content"][1]["image_url"]["url"], "data:image/png;base64," + image)
                return response()
            return next(exchanges)

        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Drawing")
            harness = Harness(store, provider=model)
            draft = workspace.info()["draft"]
            first = harness.submit(workspace, "Inspect this drawing.", [{"name": "example.png", "base64": image}])
            self.assertEqual(harness.execute(workspace, first)["status"], "complete")
            output = next(row["output"] for row in workspace.session.round(first)
                          if row["event"] == "tool_result" and row["name"] == "read")
            self.assertEqual(output, {"content": "Done", "next_line": None})
            self.assertEqual(workspace.info()["draft"], draft)
            self.assertEqual(list(workspace.scratch.iterdir()), [])

            second = harness.submit(workspace, "Reopen the temporary drawing.")
            harness.execute(workspace, second)
            output = next(row["output"] for row in workspace.session.round(second)
                          if row["event"] == "tool_result" and row["name"] == "read")
            self.assertIn("No scratch file", output["error"]["message"])

    def test_attachment_rows_count_multiline_csv_records_once(self):
        data = b'Invoice,Notes\r\nINV-01,"Count, then review\nWrite back"\r\nINV-02,Hold\r\n'
        preview = attachment_rows("invoices.csv", data, start_line=2)
        self.assertEqual(preview, {"name": "invoices.csv", "start_line": 2,
                                   "rows": [["INV-01", "Count, then review\nWrite back"]], "next_line": 3})
        self.assertEqual(attachment_rows("invoices.csv", data, start_line=3)["rows"], [["INV-02", "Hold"]])

    def test_read_workbook_pages_preserve_sheet_rows_and_multiline_cells(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Orders"
        sheet.append(["Job", "Notes"])
        sheet.append(["J-01", "Inspect, then pack\nTell next shift"])
        sheet.append(["J-02", "Hold"])
        book.create_sheet("Equipment").append(["Machine", "Status"])
        data = io.BytesIO()
        book.save(data)
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            home = store.home("browser")
            harness = Harness(store)
            home.add_inputs([{"name": "shift.xlsx", "base64": base64.b64encode(data.getvalue()).decode()}])
            read = harness.shared_tools(home)["read"]
            self.assertEqual(read.invoke({"path": "/input-manifest.json"})["content"],
                             '{"1":"shift.xlsx"}\n')
            overview = read.invoke({"path": "inputs/1", "line_count": 1})
            self.assertEqual(overview["sheets"], [
                {"name": "Orders", "rows": 3, "columns": 2}, {"name": "Equipment", "rows": 1, "columns": 2},
            ])
            self.assertEqual(overview["content"], "Sheet,Orders\r\n")
            self.assertEqual(overview["next_line"], 2)
            page = read.invoke({"path": "inputs/1", "sheet": "Orders", "start_line": 2, "line_count": 1})
            self.assertEqual(list(csv.reader(io.StringIO(page["content"]))),
                             [["J-01", "Inspect, then pack\nTell next shift"]])
            self.assertEqual(page["next_line"], 3)
            final = read.invoke({"path": "inputs/1", "sheet": "Orders", "start_line": page["next_line"]})
            self.assertEqual(final["content"], "J-02,Hold\r\n")
            self.assertIsNone(final["next_line"])
            self.assertEqual(attachment_rows("shift.xlsx", data.getvalue(), 2, sheet="Orders")["rows"],
                             [["J-01", "Inspect, then pack\nTell next shift"]])

    @unittest.skipUnless(which("git"), "Git is required")
    def test_opening_workspace_carries_only_current_intake_replies_and_files(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            target = store.create("Purchasing")
            home = store.home("browser")
            calls = iter(("question", "read", "open", "work", "project_guide", "workflow", "handoff", "navigate"))

            def model(messages, definitions):
                step = next(calls)
                names = {tool["function"]["name"] for tool in definitions}
                if step == "question":
                    self.assertIn("read", names)
                    self.assertIn('"path":"inputs/2"', messages[0]["content"])
                    return response("present", {"markdown": "What quantity should I use?",
                                               "allow_text": True, "wait": True})
                if step == "read":
                    self.assertIn('"path":"inputs/3"', messages[0]["content"])
                    self.assertEqual(messages[-2]["content"], "What quantity should I use?")
                    self.assertEqual(messages[-1], {"role": "user", "content": "The final quantity is attached."
                                     '\n\nAttached materials for this message:\n[{"path":"inputs/3","name":"confirmed.csv"}]'})
                    return response("read", {"path": "inputs/3"})
                if step == "open":
                    self.assertIn("Final quantity,120", messages[-1]["content"])
                    return response("workspace_open", {"id": target.root.name, "carry_request": True})
                if step == "navigate":
                    return response("workspace_open", {"id": target.root.name})
                if step == "project_guide":
                    self.assertIn("Define business operations", messages[-1]["content"])
                    self.assertIn("/ergon/workflow.md", messages[-1]["content"])
                    self.assertIn("/ergon/handoff.md", messages[-1]["content"])
                    return response("read", {"path": "/ergon/workflow.md"}, call_id="read-workflow")
                if step == "workflow":
                    self.assertIn("# Workflow verification", messages[-1]["content"])
                    return response("read", {"path": "/ergon/handoff.md"}, call_id="read-handoff")
                if step == "handoff":
                    self.assertIn("# Handoff verification", messages[-1]["content"])
                    return response()
                self.assertIn((PROMPTS / "creation.md").read_text(), messages[0]["content"])
                self.assertIn('/ergon/project.md', messages[0]["content"])
                self.assertNotIn("Define business operations", messages[0]["content"])
                self.assertNotIn("/ergon/workflow.md", messages[0]["content"])
                self.assertNotIn("/ergon/handoff.md", messages[0]["content"])
                self.assertEqual([m["content"] for m in messages if m["role"] == "user"],
                                 ["Open Purchasing and update this order."
                                  '\n\nAttached materials for this message:\n[{"path":"inputs/1","name":"request.csv"}]',
                                  "The final quantity is attached."
                                  '\n\nAttached materials for this message:\n[{"path":"inputs/2","name":"confirmed.csv"}]'])
                self.assertEqual(messages[-2]["content"], "What quantity should I use?")
                self.assertEqual(target.inventory(), {"1": "request.csv", "2": "confirmed.csv"})
                return response("read", {"path": "/ergon/project.md"})

            harness = Harness(store, provider=model)
            with self.assertRaisesRegex(ValueError, "Read a file shared in this conversation"):
                harness.read(home, "AGENTS.md")
            unrelated = harness.submit(home, "An earlier task.", [upload("private.csv", "Earlier task")])
            home.session.record("complete", unrelated)
            identifier = harness.submit(home, "Open Purchasing and update this order.",
                                        [upload("request.csv", "Draft quantity,100")])
            harness.execute(home, identifier)
            pending = home.session.round(identifier)[-1]["card"]
            answer(home, identifier, pending, text="The final quantity is attached.",
                   files=[upload("confirmed.csv", "Final quantity,120")])
            outcome = harness.execute(home, identifier)
            self.assertEqual(outcome["handoff"]["workspace"], target.root.name)
            self.assertEqual(harness.execute(target, identifier)["status"], "complete")
            navigation = harness.submit(home, "Open Purchasing.")
            opened = harness.execute(home, navigation)
            self.assertIsNone(opened["handoff"]["run"])
            self.assertIsNone(round_view(home.session.round(navigation))["workspace_round"])
            self.assertEqual([row["id"] for row in target.session.history()], [identifier])

    @unittest.skipUnless(which("git"), "Git is required")
    def test_answer_with_files_acquires_workspace_before_session(self):
        class ObservedLock:
            def __init__(self, lock):
                self.lock = lock
                self.attempted = Event()

            def __enter__(self):
                self.attempted.set()
                return self.lock.__enter__()

            def __exit__(self, *details):
                return self.lock.__exit__(*details)

        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder)/"workspaces").create("Review")
            session = workspace.session
            session.record("start", "round", prompt="Review a batch.")
            session.record("model_response", "round", **response("present", {"wait": True})["choices"][0])
            session.record("tool_result", "round", call_id="present",
                           output={"presentation": {"id": "card", "wait": True}})
            session.record("waiting_input", "round", card="card")
            lock = workspace.lock
            workspace.lock = ObservedLock(lock)
            with ThreadPoolExecutor(max_workers=1) as worker:
                with lock:
                    future = worker.submit(answer, workspace, "round", "card", text="See the attachment.",
                                           files=[{"name": "reply.txt", "base64": "b2s="}])
                    self.assertTrue(workspace.lock.attempted.wait(2))
                    available = session.lock.acquire(timeout=0.2)
                    if available:
                        session.lock.release()
                self.assertFalse(future.result(timeout=2))
            self.assertTrue(available, "A reply held the session while waiting for the workspace lock.")
            self.assertEqual(session.round("round")[-1]["input_ids"], ["1"])
            self.assertEqual(workspace.inventory(), {"1": "reply.txt"})

    @unittest.skipUnless(which("git"), "Git is required")
    def test_ui_tools_follow_the_browser_page_for_the_round(self):
        requests = []

        def model(messages, definitions):
            requests.append((messages[0]["content"], {item["function"]["name"] for item in definitions}))
            return response()

        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Review")
            browser = Browser()
            harness = Harness(store, browser, provider=model)
            harness.origin = "http://127.0.0.1"
            tab, other = "a" * 32, "b" * 32
            browser.update(other, workspace.root.name, "another-tab", [])
            identifier = harness.submit(workspace, "Show me this page.", tab=tab)
            harness.execute(workspace, identifier)
            self.assertIn("screenshot", requests[-1][1])
            self.assertNotIn("observe_ui", requests[-1][1])
            self.assertNotIn("move_pointer", requests[-1][1])

            browser.update(tab, workspace.root.name, "my-preview", [], surface="preview")
            identifier = harness.submit(workspace, "Show me this preview.", tab=tab)
            harness.execute(workspace, identifier)
            instructions, tools = requests[-1]
            self.assertIn('"connected_surface":"preview"', instructions)
            self.assertIn("observe_ui", tools)
            self.assertIn("move_pointer", tools)

    @unittest.skipUnless(which("git"), "Git is required")
    def test_scope_handoff(self):
        contexts = []
        question = "Should this include items waiting to be received?"

        def model(messages, definitions):
            tools = {item["function"]["name"] for item in definitions}
            contexts.append((messages, tools))
            if "workspace_create" in tools:
                if messages[-1]["content"] != "Yes.":
                    return response("present", {"title": "What goes in the list", "markdown": question,
                                                "allow_text": True, "wait": True, "actions": [
                                                    {"id": "include", "label": "Include pending",
                                                     "prompt": "Include items waiting to be received."}
                                                ]})
                return response("workspace_create", {"name": "Items", "purpose": "Manage my items."})
            return response()

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = Workspaces(root/"workspaces")
            harness = Harness(store,provider=model)
            home = store.home("browser")
            unrelated = harness.submit(home, "An earlier topic.", [upload("earlier.txt", "Unrelated")])
            home.session.record("complete", unrelated)
            request = "Please make a place to manage these items."
            identifier = harness.submit(home,request)
            harness.execute(home,identifier)
            pending = home.session.round(identifier)[-1]["card"]
            answer(home,identifier,pending,text="Yes.")
            result = harness.execute(home,identifier)
            workspace = store.get(result["handoff"]["workspace"])
            self.assertEqual(workspace.inventory(), {})
            self.assertEqual(harness.execute(workspace,identifier)["status"], "complete")
            self.assertEqual(workspace.session.round(identifier)[0]["prompt"], request)
            self.assertFalse((root/"home").exists())
            self.assertNotIn("write",contexts[0][1])
            workspace_messages, workspace_tools = contexts[-1]
            self.assertNotIn("workspace_create",workspace_tools)
            self.assertIn("Available workspaces:",contexts[0][0][0]["content"])
            self.assertNotIn("Available workspaces:",workspace_messages[0]["content"])
            self.assertIn("Manage my items.",workspace_messages[0]["content"])
            self.assertEqual(workspace_messages[1:], [
                {"role": "user", "content": request},
                {"role": "assistant", "content": "What goes in the list\n\n" + question + "\n\n1. Include pending"},
                {"role": "user", "content": "Yes."},
            ])

    @unittest.skipUnless(which("git"), "Git is required")
    def test_new_workspace_carries_only_the_current_and_selected_earlier_requests(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            home = store.home("browser")

            def record_finished(prompt, filename):
                round_id = harness.submit(home, prompt, [upload(filename, prompt)])
                home.session.record("complete", round_id)
                return round_id

            calls = iter(("unknown", "create", "work"))

            def model(messages, tools):
                step = next(calls)
                if step == "unknown":
                    self.assertIn(related, messages[0]["content"])
                    invalid = response("workspace_create", {"name": "Orders", "purpose": "Review orders.",
                                                             "carry_rounds": ["elsewhere"]})
                    invalid["choices"][0]["message"]["tool_calls"][0]["id"] = "invalid-create"
                    return invalid
                if step == "create":
                    self.assertIn("earlier requests", messages[-1]["content"])
                    self.assertEqual(store.list(), [])
                    return response("workspace_create", {"name": "Orders", "purpose": "Review orders.",
                                                         "carry_rounds": [related]})
                self.assertEqual([m["content"] for m in messages if m["role"] == "user"],
                                 ["This is the order batch."
                                  '\n\nAttached materials for this message:\n[{"path":"inputs/1","name":"orders.csv"}]',
                                  "Build the order workbench now."
                                  '\n\nAttached materials for this message:\n[{"path":"inputs/2","name":"rules.txt"}]'])
                return response()

            harness = Harness(store, provider=model)
            record_finished("Summarize my reading list.", "reading.txt")
            related = record_finished("This is the order batch.", "orders.csv")
            identifier = harness.submit(home, "Build the order workbench now.", [upload("rules.txt", "Rules")])
            outcome = harness.execute(home, identifier)
            workspace = store.get(outcome["handoff"]["workspace"])
            self.assertEqual(workspace.inventory(), {"1": "orders.csv", "2": "rules.txt"})
            self.assertEqual(harness.execute(workspace, identifier)["status"], "complete")

    def test_display_body_is_archived_and_absent_from_model_replay(self):
        session = Session()
        session.record("start","round",prompt="Show a chart.")
        session.record("model_response","round",**response("present",{
            "title":"Delivery", "artifacts":["artifacts/chart.svg"], "markdown":"Rich result",
            "html":"<p>Full chart data</p>", "wait":False,
        })["choices"][0])
        output = {"presentation":{"id":"card","wait":False,"blocks":[
            {"kind":"markdown","text":"Rich result"}, {"kind":"html","html":"<p>Full chart data</p>"},
        ]}}
        session.record("tool_result","round",call_id="present",output=output)
        rows = session.round("round")
        projected = round_messages(rows,tool_content)
        self.assertNotIn("Rich result",str(projected))
        self.assertNotIn("Full chart data",str(projected))
        self.assertIn("Rich result",str(rows))
        call=projected[1]["tool_calls"][0]["function"]
        self.assertEqual(json.loads(call["arguments"]),{
            "title":"Delivery", "artifacts":["artifacts/chart.svg"], "wait":False,
            "markdown":"[11 characters omitted from conversation history]",
            "html":"[22 characters omitted from conversation history]",
        })
        self.assertEqual(projected[2]["tool_call_id"],"present")
        self.assertEqual(json.loads(projected[2]["content"]),{
            "presentation_id":"card", "displayed":True, "waiting":False,
            "block_types":["markdown","html"], "body_characters":len("Rich result<p>Full chart data</p>"),
            "action_count":0,
        })

    def test_compact_keeps_current_request_and_real_answer(self):
        session = Session()
        session.record("start","round",prompt="My full request")
        session.record("model_nudge","round",answer="Previous nudge")
        session.record("user_answer","round",answer="My decision")
        session.record("model_response","round",message={"content": "Recent update"})
        session.record("compact",summary="State so far",through=None,active_round="round",active_through=3)
        messages = round_messages(session.projection(session.round("round")),tool_content)
        self.assertEqual([message["content"] for message in messages],
                         ["My full request", "My decision", "Recent update"])

    def test_open_conversation_accepts_an_answer_outside_the_choices(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Workspaces(Path(folder)/"workspaces").home("browser")
            session = home.session
            session.record("start","round",prompt="Please plan the next step.")
            session.record("model_response","round",**response("present",{"wait":True})["choices"][0])
            session.record("tool_result","round",call_id="present",output={"presentation":{
                "id":"card","allow_text":False,"wait":True,"actions":[{"id":"a","prompt":"Use choice A."}]}})
            session.record("waiting_input","round",card="card")
            self.assertFalse(answer(home,"round","card",text="Neither choice reflects my situation."))
            self.assertEqual(session.round("round")[-1]["answer"],"Neither choice reflects my situation.")

    def test_waiting_form_replays_the_labels_the_user_selected(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Workspaces(Path(folder) / "workspaces").home("browser")
            session = home.session
            session.record("start", "round", prompt="Set matching rules.")
            session.record("model_response", "round", **response("present", {"wait": True})["choices"][0])
            session.record("tool_result", "round", call_id="present", output={"presentation": {
                "id": "card", "title": "What should happen on a short receipt?", "wait": True,
                "actions": [{"id": "apply", "label": "Apply", "prompt": "Use these matching rules.",
                             "fields": [
                                 {"key": "short_receipt", "label": "Missing items", "type": "select", "required": True,
                                  "options": [{"value": "hold_line", "label": "Hold the whole invoice"}]},
                                 {"key": "actor", "label": "Recorded by", "type": "text"},
                                 {"key": "quantity", "label": "Limit", "type": "number"},
                             ]}]}})
            session.record("waiting_input", "round", card="card")
            values = {"short_receipt": "hold_line"}
            with self.assertRaisesRegex(ValueError, "Complete the required fields"):
                answer(home, "round", "card", action_id="apply")
            with self.assertRaisesRegex(ValueError, "Invalid field: Limit"):
                answer(home, "round", "card", action_id="apply", values={**values, "quantity": float("nan")})
            self.assertFalse(answer(home, "round", "card", action_id="apply", values=values))
            rows = session.round("round")
            self.assertEqual(rows[-1]["values"], values)
            self.assertEqual(rows[-1]["selections"], [{"field": "Missing items", "label": "Hold the whole invoice"}])
            self.assertIn("Missing items: Hold the whole invoice", round_messages(rows, tool_content)[-1]["content"])

    def test_action_with_only_optional_fields_accepts_no_values(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Workspaces(Path(folder) / "workspaces").home("browser")
            session = home.session
            session.record("start", "round", prompt="Choose the quote.")
            session.record("model_response", "round", **response("present", {"wait": True})["choices"][0])
            session.record("tool_result", "round", call_id="present", output={"presentation": {
                "id": "card", "wait": True,
                "actions": [{"id": "confirm", "label": "Confirm", "prompt": "Use this quote.",
                             "fields": [{"key": "actor", "label": "Recorded by", "type": "text"}]}],
            }})
            session.record("waiting_input", "round", card="card")
            self.assertFalse(answer(home, "round", "card", action_id="confirm"))
            saved = session.round("round")[-1]
            self.assertEqual(saved["values"], {})
            self.assertEqual(saved["answer"], "Use this quote.")
