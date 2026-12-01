"""Test the workspace operation entry point without a model or production data."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from shutil import which
from unittest.mock import patch

from ergon.apps import ACTIVE, PREVIOUS, Workspaces, atomic
from ergon.harness import Harness
from ergon.journal import events
from ergon.runtime import OperationFailure, execute


@unittest.skipUnless(which("git") and which("bwrap"), "Git and the Linux sandbox are required")
class NativeAppTest(unittest.TestCase):
    def test_large_transaction_state_keeps_the_tool_result_small(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Large state")
            workspace.change("site/index.html", content="<h1>Records</h1>")
            workspace.change("app.py", content='''
def save(state, args):
    return {"result": {"rows": 9}, "state": {"rows": ["x" * (1024 * 1024)] * 9}}

def oversized_result(state, args):
    return {"result": {"text": "x" * (9 * 1024 * 1024)}, "state": {"rows": []}}

TOOLS = {
    "save": {"description": "Save records", "input_schema": {"type": "object"}, "effect": "write", "handler": save},
    "oversized_result": {"description": "Return a large result", "input_schema": {"type": "object"},
                         "effect": "write", "handler": oversized_result},
}
''')
            workspace.release(workspace.info()["draft"])
            self.assertEqual(workspace.call("save", {})["result"], {"rows": 9})
            saved = workspace.data()
            self.assertEqual(sum(map(len, saved["state"]["rows"])), 9 * 1024 * 1024)
            with self.assertRaisesRegex(ValueError, "The result is too large"):
                workspace.call("oversized_result", {})
            self.assertEqual(workspace.data(), saved)

    def test_read_renders_the_actual_preview_pdf_without_publishing(self):
        import pymupdf

        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("PDF rehearsal")
            workspace.change("site/index.html", content="<h1>Rehearse</h1>")
            with pymupdf.open() as doc:
                doc.new_page().insert_text((72, 72), "Archived dimensions")
                pdf = doc.tobytes()
            workspace.change("app.py", content=f'''
from ergon_artifacts import write_artifact

def export(state, args):
    return {{"result": {{"path": write_artifact("drawing.pdf", bytes.fromhex("{pdf.hex()}"))}}}}

TOOLS = {{"export_drawing": {{"description": "Create a drawing", "effect": "read", "handler": export,
                             "input_schema": {{"type": "object", "properties": {{}}}}}}}}
''')
            preview = workspace.preview()["preview_id"]
            artifact = workspace.call("export_drawing", {}, preview=preview)["artifacts"][0]["path"]
            issued = workspace.save_artifacts({"earlier.txt": b"Earlier handoff\n"})[0]["path"]

            def vision_model(messages, tools):
                image = messages[0]["content"][1]["image_url"]["url"]
                self.assertTrue(image.startswith("data:image/png;base64,iVBOR"))
                return {"choices": [{"message": {"content": "The dimensions are legible."}}]}

            harness = Harness(store, provider=vision_model)
            read = harness.shared_tools(workspace)["read"]
            self.assertEqual(read.invoke({"path": issued, "preview_id": preview})["content"], "Earlier handoff\n")
            self.assertIn("Archived dimensions", read.invoke({"path": artifact, "preview_id": preview})["content"])
            self.assertEqual(read.invoke({"path": artifact, "page": 1, "preview_id": preview})["content"],
                             "The dimensions are legible.")
            self.assertFalse(workspace.info()["active"])
            with self.assertRaisesRegex(ValueError, "preview ID"):
                read.handler(path=artifact, page=1)
            reviewer = harness.shared_tools(workspace, preview_owner="reviewer")["read"]
            with self.assertRaisesRegex(ValueError, "current preview"):
                reviewer.handler(path=artifact, preview_id=preview)
            workspace.close_preview()
            self.assertIsNone(workspace.artifact(issued.removeprefix("artifacts/"), preview))
            self.assertEqual(read.invoke({"path": issued})["content"], "Earlier handoff\n")
            with self.assertRaisesRegex(ValueError, "current preview"):
                read.handler(path=artifact, preview_id=preview)

    def test_an_unchanged_write_keeps_its_receipt_without_advancing_data(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Duplicate import")
            workspace.change("site/index.html", content="<title>Imports</title>")
            workspace.change("app.py", content="""
def seed():
    return {"value": 1, "other": "kept"}

def record(state, args):
    return {"result": {"seen": args["value"]}, "state": {"other": state["other"], "value": args["value"]}}

TOOLS = {"record": {"description": "Record a value", "effect": "write", "handler": record,
                    "input_schema": {"type": "object", "properties": {"value": {"type": ["integer", "boolean"]}},
                                     "required": ["value"]}}}
""")
            workspace.release(workspace.info()["draft"])
            timestamp = (workspace.root / "data.json").stat().st_mtime_ns
            preview = workspace.preview()["preview_id"]
            self.assertEqual(workspace.call("record", {"value": 1}, preview=preview)["revision"], 0)

            received = workspace.call("record", {"value": 1}, receipt="round/duplicate")
            self.assertEqual(received["revision"], 0)
            self.assertEqual((workspace.root / "data.json").stat().st_mtime_ns, timestamp)
            logged = events(workspace.traces / "workspace.jsonl")[-1]
            self.assertFalse(logged["changed"])
            reopened = Workspaces(store.root).get(workspace.root.name)
            with patch.object(reopened, "execute", side_effect=AssertionError("The receipt should be reused.")):
                self.assertEqual(reopened.call("record", {"value": 1}, receipt="round/duplicate"), received)

            updated = workspace.call("record", {"value": True})
            self.assertEqual(updated["revision"], 1)
            self.assertIs(workspace.data()["state"]["value"], True)

    def test_operation_artifacts_are_exact_and_follow_their_receipts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "workspaces"
            workspace = Workspaces(root).create("Review")
            workspace.change("site/index.html", content="<h1>Review</h1>")
            workspace.change("app.py", content="""from pathlib import Path
from ergon_artifacts import write_artifact

def issue(state, args):
    content = bytes([0, 129, args["value"], 255])
    if "previous" in args:
        content = (Path("/artifacts") / args["previous"]).read_bytes()
    outcome = {"result": {"issued": args["value"]},
               "state": {"issued": args["value"], "file": write_artifact("original.bin", content)}}
    if args["value"] == 13:
        outcome["artifacts"] = ["original.bin"]
    return outcome

TOOLS = {"issue_file": {
    "description": "Issue a file",
    "effect": "write",
    "handler": issue,
    "input_schema": {"type": "object", "properties": {"value": {"type": "integer"},
                                                      "previous": {"type": "string"}},
                     "required": ["value"], "additionalProperties": False},
}}
""")
            workspace.release(workspace.info()["draft"])
            preview = workspace.preview()["preview_id"]
            draft = workspace.call("issue_file", {"value": 255}, preview=preview)
            draft_artifact = draft["artifacts"][0]["path"].split("/")[-1]
            self.assertEqual(workspace.artifact(draft_artifact, preview), bytes([0, 129, 255, 255]))
            self.assertIsNone(workspace.artifact(draft_artifact))
            self.assertEqual(workspace.data()["revision"], 0)

            with self.assertRaisesRegex(ValueError, "Write downloadable files to /out"):
                workspace.call("issue_file", {"value": 13})
            rejection = events(workspace.traces / "workspace.jsonl")[-1]
            self.assertEqual((rejection["event"], rejection["action"], rejection["revision"]),
                             ("action_error", "issue_file", 0))
            self.assertFalse((workspace.root / "artifacts").exists())

            issued = workspace.call("issue_file", {"value": 12}, receipt="first")
            original = issued["artifacts"][0]["path"].split("/")[-1]
            self.assertEqual(workspace.data()["state"]["file"], issued["artifacts"][0]["path"])
            shell_ref = workspace.shell(
                """python -c 'from ergon_artifacts import artifact_path; print(artifact_path("original.bin", bytes([0, 129, 12, 255])))'"""
            )
            self.assertEqual(shell_ref["exit_code"], 0, shell_ref)
            self.assertEqual(shell_ref["stdout"].strip(), issued["artifacts"][0]["path"])
            reopened = Workspaces(root).get(workspace.root.name)
            self.assertEqual(reopened.call("issue_file", {"value": 12}, receipt="first"), issued)
            self.assertEqual(workspace.operation_receipt(workspace.data(), "first"), {
                "result": {"issued": 12}, "artifacts": issued["artifacts"],
            })

            newer = workspace.call("issue_file", {"value": 77})
            self.assertEqual(newer["revision"], 2)
            self.assertNotEqual(issued["artifacts"], newer["artifacts"])
            self.assertEqual(workspace.artifact(original), bytes([0, 129, 12, 255]))
            copied = workspace.call("issue_file", {"value": 0, "previous": original}, preview=preview)
            self.assertEqual(copied["artifacts"][0]["path"], issued["artifacts"][0]["path"])
            reissued = workspace.call("issue_file", {"value": 0, "previous": draft_artifact}, preview=preview)
            self.assertEqual(reissued["artifacts"][0]["path"], draft["artifacts"][0]["path"])
            with self.assertRaises(OperationFailure):
                workspace.call("issue_file", {"value": 0, "previous": draft_artifact})
            self.assertEqual(workspace.data()["revision"], 2)
            shell = workspace.shell(f"test -s /artifacts/{original} && ! touch /artifacts/replacement")
            self.assertEqual(shell["exit_code"], 0, shell)
            self.assertIn("Read-only file system", shell["stderr"])
            workspace.preview()
            self.assertIsNone(workspace.artifact(draft_artifact, preview))

    def test_existing_workspace_can_publish_a_page_without_reseeding_its_data(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Review")
            workspace.change("app.py", content='raise RuntimeError("Do not launch the old backend")')
            previous = workspace.info()["draft"]
            workspace.git("update-ref", ACTIVE, previous)
            workspace.git("update-ref", PREVIOUS, previous)
            saved = {"state": {"count": 29}, "revision": 4}
            atomic(workspace.root / "data.json", saved)
            self.assertEqual(workspace.view()["revision"], 4)
            self.assertNotIn("site", workspace.view())
            self.assertEqual(workspace.operations(previous), {})
            with self.assertRaisesRegex(ValueError, "Create site/index.html"):
                workspace.release(previous)
            with self.assertRaisesRegex(ValueError, "preview has expired"):
                workspace.view("expired")

            workspace.change("site/index.html", content="<h1>Review</h1>")
            workspace.change("app.py", content='def seed(): raise RuntimeError("Do not replace existing data")\n')
            published = workspace.release(workspace.info()["draft"])
            self.assertIn("site", workspace.view())
            self.assertFalse(workspace.view()["rollback_available"])
            self.assertEqual(published["previous"], "")
            self.assertEqual(workspace.data(), saved)
            self.assertEqual(workspace.git("cat-file", "-t", previous), "commit")

    def test_preview_explains_required_seed_arguments_and_preserves_internal_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Review")
            workspace.change("site/index.html", content="<h1>Review</h1>")
            workspace.change("app.py", content="def seed(state): return state\n")
            with self.assertRaisesRegex(ValueError, r"seed\(\) with no required arguments"):
                workspace.preview()

            workspace.change("app.py", content="def seed(state=None): return {'rows': []}\n")
            self.assertIn("preview_id", workspace.preview())

            workspace.change("app.py", content="def seed(): raise TypeError('Initial rows have the wrong type.')\n")
            with self.assertRaisesRegex(ValueError, "Initial rows have the wrong type") as caught:
                workspace.preview()
            self.assertNotIn("no required arguments", str(caught.exception))

    def test_operation_rejections_keep_diagnostics_in_the_journal(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Review")
            workspace.change("site/index.html", content="<!doctype html><h1>Review</h1>")
            workspace.change("app.py", content="""def submit(state, args):
    if args["expected"]:
        raise ValueError("Select a valid record.\\nThen try again.")
    raise RuntimeError("Missing field in calculation.")

TOOLS = {"submit_record": {
    "description": "Submit a record",
    "effect": "write",
    "handler": submit,
    "input_schema": {"type": "object", "properties": {"expected": {"type": "boolean"}},
                     "required": ["expected"], "additionalProperties": False},
}}
""")
            workspace.release(workspace.info()["draft"])
            for expected, public, detail in (
                (True, "Select a valid record.\nThen try again.", "ValueError"),
                (False, "The workspace operation failed.", "Missing field in calculation."),
            ):
                with self.assertRaises(OperationFailure) as caught:
                    workspace.call("submit_record", {"expected": expected})
                self.assertEqual(str(caught.exception), public)
                self.assertIn(detail, caught.exception.diagnostic)
                failure = events(workspace.traces / "workspace.jsonl")[-1]
                self.assertEqual(failure["event"], "action_error")
                self.assertEqual(failure["message"], public)
                self.assertIn("Traceback", failure["diagnostic"])
                self.assertEqual(workspace.data()["revision"], 0)

    def test_sandbox_identifies_cpu_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = root / "app"
            project.mkdir()
            (project / "app.py").write_text("def seed():\n    while True:\n        pass\n")
            with patch("ergon.runtime.CPU_SECONDS", 1):
                with self.assertRaisesRegex(ValueError, "exceeded its 1-second CPU limit"):
                    execute(project, root, {}, "app.py", "seed", {}, include_inputs=False)

    def test_shell_explains_dependency_setup_when_python_cannot_import(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Draft")
            result = workspace.shell("python -c 'import missing_example_dependency'; true")
            self.assertEqual(result["exit_code"], 0)
            self.assertIn("ModuleNotFoundError", result["stderr"])
            self.assertIn("requirements.txt", result["dependency_hint"])
            redirected = workspace.shell("python -c 'import missing_example_dependency' 2>&1 || true")
            self.assertIn("ModuleNotFoundError", redirected["stdout"])
            self.assertIn("requirements.txt", redirected["dependency_hint"])
            self.assertNotIn("dependency_hint", workspace.shell("python -c 'import json'"))

    def test_shell_scratch_survives_calls_and_is_removed_at_end_of_work(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Draft")
            commands = iter((
                "printf 'draft calculation' > /scratch/result",
                "cat /scratch/result",
                None,
                "test ! -e /scratch/result",
                None,
            ))

            def model(messages, tools):
                command = next(commands)
                if command is None:
                    return {"choices": [{"message": {"content": "Done"}, "finish_reason": "stop"}]}
                call = {"id": f"shell-{len(messages)}", "type": "function", "function": {
                    "name": "shell", "arguments": json.dumps({"command": command}),
                }}
                return {"choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}

            harness = Harness(store, provider=model)
            git_before = workspace.info()["draft"]
            first = harness.submit(workspace, "Check the draft calculation.")
            harness.execute(workspace, first)
            results = [row["output"] for row in workspace.session.round(first) if row["event"] == "tool_result"]
            self.assertEqual([result["exit_code"] for result in results], [0, 0])
            self.assertEqual(results[1]["stdout"], "draft calculation")
            self.assertEqual(list(workspace.scratch.iterdir()), [])
            self.assertEqual(workspace.info()["draft"], git_before)

            second = harness.submit(workspace, "Start a new calculation.")
            harness.execute(workspace, second)
            result = next(row["output"] for row in workspace.session.round(second) if row["event"] == "tool_result")
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(list(workspace.scratch.iterdir()), [])

    def test_open_new_draft_on_prepared_preview_state(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Review")
            workspace.change("site/index.html", content="<h1>First draft</h1>")
            project = '''
from pathlib import Path
from ergon_artifacts import write_artifact

def prepare(state, args):
    path = write_artifact("draft.txt", Path("/inputs/1").read_bytes())
    return {"result": {"file": path}, "state": {"file": path}}

def inspect(state, args):
    return {"result": {"view": "first", "saved": bool(state)}}

TOOLS = {
    "prepare": {"description": "Prepare saved material", "input_schema": {"type": "object"},
                "effect": "write", "handler": prepare},
    "inspect": {"description": "Inspect prepared material", "input_schema": {"type": "object"},
                "effect": "read", "handler": inspect},
}
'''
            workspace.change("app.py", content=project)
            workspace.release(workspace.info()["draft"])
            preview = workspace.preview(owner="review", fixtures=[("material.txt", b"proof")])["preview_id"]
            reference = workspace.call("prepare", {}, preview=preview)["result"]["file"]
            with workspace.observe_preview_calls(preview) as activity:
                activity["project_fragment"] = "#saved"

            workspace.change("app.py", content=project + "\ndef validate_state(state): return False\n")
            with self.assertRaisesRegex(ValueError, "did not accept"):
                workspace.preview(owner="review", from_preview=preview)
            self.assertEqual(workspace.current_preview("review"), preview)
            with self.assertRaisesRegex(ValueError, "your current preview"):
                workspace.preview(from_preview=preview)

            workspace.change("app.py", content=project.replace('"first"', '"second"') + '''
def validate_state(state):
    return not state or Path("/" + state["file"]).read_bytes() == Path("/inputs/1").read_bytes()
''')
            self.assertEqual(workspace.call("inspect", {}, preview=preview)["result"]["view"], "first")
            opened = workspace.preview(owner="review", from_preview=preview, fixtures=[("next.txt", b"next")])
            current = opened["preview_id"]
            self.assertNotEqual(current, preview)
            self.assertEqual(opened["inputs"], [{"name": "next.txt", "path": "inputs/2"}])
            self.assertIsNone(workspace.artifact(Path(reference).name, preview))
            self.assertEqual(workspace.artifact(Path(reference).name, current), b"proof")
            self.assertEqual(workspace.input_storage(current)[0], {"1": "material.txt", "2": "next.txt"})
            self.assertEqual(workspace.call("inspect", {}, preview=current)["result"],
                             {"view": "second", "saved": True})
            with workspace.observe_preview_calls(current) as activity:
                self.assertEqual(activity["project_fragment"], "#saved")
            self.assertEqual(workspace.data(), {"state": {}, "revision": 0})
            self.assertEqual(workspace.inventory(), {})
            workspace.close_preview("review")
            self.assertEqual(list(workspace.scratch.iterdir()), [])

    def test_browser_download_is_private_to_preview_reads(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = Workspaces(root / "workspaces").create("Files")
            workspace.change("site/index.html", content="<h1>Files</h1>")
            preview = workspace.preview()["preview_id"]
            downloaded = root / "copy.txt"
            downloaded.write_bytes(b"the exact bytes")
            digest = hashlib.sha256(downloaded.read_bytes()).hexdigest()
            artifact = Path(workspace.capture_preview_download(preview, downloaded, "copy.txt", digest)).name
            self.assertIsNone(workspace.artifact(artifact))
            self.assertIsNone(workspace.artifact(artifact, preview))
            self.assertEqual(workspace.artifact(artifact, preview, include_downloads=True), b"the exact bytes")
            workspace.close_preview()
            self.assertEqual(list(workspace.scratch.iterdir()), [])

    def test_browser_replay_keeps_only_the_starting_preview_files(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Handoff")
            workspace.change("site/index.html", content="<h1>Earlier</h1>")
            preview = workspace.preview(fixtures=[("input.txt", b"prepared")])["preview_id"]
            original, = workspace.save_artifacts({"earlier.txt": b"earlier"}, preview=preview)
            plan = {"steps": [{"action": "download", "selector": "button"}], "round": "round-7"}
            with workspace.observe_preview_calls(preview) as activity:
                activity["project_fragment"] = "#record-7"
            with workspace.observe_preview_calls(preview, rehearsal=plan) as activity:
                activity["project_fragment"] = "#later"
            newer, = workspace.save_artifacts({"later.txt": b"later"}, preview=preview)
            workspace.change("site/index.html", content="")
            with self.assertRaisesRegex(ValueError, "is empty"):
                workspace.replay_browser(preview)
            self.assertEqual(workspace.current_preview(), preview)
            self.assertEqual(workspace.artifact(Path(newer["path"]).name, preview), b"later")
            self.assertFalse(list(workspace.scratch.glob("browser-replay-*")))

            workspace.change("site/index.html", content="<h1>Latest</h1>")
            carried = workspace.preview(from_preview=preview, fixtures=[("later-input.txt", b"later")])["preview_id"]
            self.assertEqual(workspace.preview_receipt()["rehearsal_round"], "round-7")
            replay, received = workspace.replay_browser(carried)
            self.assertEqual(received, plan)
            self.assertNotEqual(replay, carried)
            self.assertEqual(workspace.site_file(replay, "index.html"), b"<h1>Latest</h1>")
            self.assertEqual(workspace.input_storage(replay)[0], {"1": "input.txt"})
            self.assertEqual(workspace.artifact(Path(original["path"]).name, replay), b"earlier")
            self.assertIsNone(workspace.artifact(Path(newer["path"]).name, replay))
            with workspace.observe_preview_calls(replay) as activity:
                self.assertEqual(activity["project_fragment"], "#record-7")
            self.assertEqual(workspace.data(), {"state": None, "revision": 0})
            workspace.close_preview()
            self.assertEqual(list(workspace.scratch.iterdir()), [])

    def test_independent_review_copies_the_prepared_preview(self):
        with tempfile.TemporaryDirectory() as folder:
            workspace = Workspaces(Path(folder) / "workspaces").create("Handoff")
            workspace.change("site/index.html", content="<h1>Handoff</h1>")
            workspace.change("app.py", content='''
from pathlib import Path

def prepare(state, args):
    receipt = Path("/inputs/1").read_text()
    return {"result": receipt, "state": {"receipt": receipt, "approved": True}}

def issue(state, args):
    return {"result": state, "state": {"issued": True}}

TOOLS = {name: {"description": "Handoff", "input_schema": {"type": "object"},
                "effect": "write", "handler": handler}
         for name, handler in (("prepare", prepare), ("issue", issue))}
''')
            original = workspace.preview(fixtures=[("receipt.txt", b"prepared")])["preview_id"]
            workspace.call("prepare", {}, preview=original)
            reference, = workspace.save_artifacts({"original.txt": b"original"}, preview=original)
            with workspace.observe_preview_calls(original) as activity:
                activity["project_fragment"] = "#prepared"
            ref = workspace.info()["draft"]
            workspace.change("site/index.html", content="<h1>New draft</h1>")

            copy = workspace.fork_preview(original, "reviewer")
            independent = copy["preview_id"]
            self.assertNotEqual(independent, original)
            self.assertEqual(copy["draft_version"], ref)
            self.assertEqual(workspace.site_file(independent, "index.html"), b"<h1>Handoff</h1>")
            with workspace.observe_preview_calls(independent) as activity:
                self.assertEqual(activity["project_fragment"], "#prepared")
            self.assertEqual(workspace.input_storage(independent)[0], {"1": "receipt.txt"})
            self.assertEqual(workspace.artifact(Path(reference["path"]).name, independent), b"original")
            receipt = workspace.call("issue", {}, preview=independent)
            self.assertEqual(receipt, {"result": {"receipt": "prepared", "approved": True}, "revision": 2})
            self.assertEqual(workspace.view(original)["revision"], 1)
            with self.assertRaisesRegex(ValueError, "your current preview"):
                workspace.fork_preview(independent, "other")
            workspace.close_preview()
            self.assertEqual(workspace.artifact(Path(reference["path"]).name, independent), b"original")
            self.assertEqual((workspace.input_storage(independent)[1] / "1").read_bytes(), b"prepared")
            workspace.close_preview("reviewer")
            self.assertEqual(list(workspace.scratch.iterdir()), [])
            self.assertEqual(workspace.data(), {"revision": 0, "state": None})

    def test_round_can_import_scratch_attachments_only_in_its_preview(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Import rehearsal")
            workspace.add_inputs([{"name": "original.csv", "base64": "YSxiCg=="}])
            workspace.change("site/index.html", content="<h1>Import</h1>")
            workspace.change("app.py", content='''import json
from pathlib import Path

def import_row(state, args):
    name = args["input"]
    manifest = json.loads(Path("/input-manifest.json").read_text())
    source = Path("/inputs") / name
    if name not in manifest:
        return {"result": {"found": False}}
    value = source.read_text()
    return {"result": {"name": manifest[name], "value": value}, "state": {"saved": value}}

TOOLS = {"import_row": {"description": "Save one row", "effect": "write",
    "input_schema": {"type": "object", "properties": {"input": {"type": "string"}},
                     "required": ["input"]}, "handler": import_row}}
''')
            workspace.release(workspace.info()["draft"])
            before = workspace.data()
            calls = []

            def model(messages, tools):
                if len(calls) == 4:
                    return {"choices": [{"message": {"content": "Done"}, "finish_reason": "stop"}]}
                preview = workspace.current_preview()
                steps = [
                    ("shell", {"command": "printf 'repeated,2\\n' > /scratch/later.csv"}),
                    ("workspace_preview", {"files": ["/scratch/later.csv"]}),
                    ("read", {"path": "inputs/2", "preview_id": preview}),
                    ("call_preview", {"preview_id": preview, "name": "import_row", "args": {"input": "2"}}),
                ]
                name, arguments = steps[len(calls)]
                calls.append(name)
                call = {"id": f"preview-input-{len(calls)}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)}}
                return {"choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}

            harness = Harness(store, provider=model)
            run = harness.submit(workspace, "Rehearse the next delivery.")
            harness.execute(workspace, run)
            results = {row["name"]: row["output"] for row in workspace.session.round(run)
                       if row["event"] == "tool_result"}
            preview = results["workspace_preview"]
            self.assertEqual(preview["inputs"], [{"name": "later.csv", "path": "inputs/2"}])
            self.assertIn("repeated,2", results["read"]["content"])
            self.assertEqual(results["call_preview"]["result"], {"name": "later.csv", "value": "repeated,2\n"})
            self.assertEqual(workspace.data(), before)
            self.assertEqual(workspace.inventory(), {"1": "original.csv"})
            self.assertEqual(workspace.call("import_row", {"input": "2"})["result"], {"found": False})
            self.assertEqual(workspace.input_storage(preview["preview_id"])[0]["2"], "later.csv")
            workspace.close_preview()
            self.assertIsNone(workspace.current_preview())
            self.assertEqual(list(workspace.scratch.iterdir()), [])

    def test_preview_transactions_and_rollback(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Workspaces(Path(folder) / "workspaces")
            workspace = store.create("Counter")
            outcome = workspace.shell("""mkdir -p site
printf '<!doctype html><h1>Counter</h1>' > site/index.html
cat > app.py <<'PY'
def seed():
    return {"count": 1}
def add(state, args):
    count = state["count"] + args["amount"]
    return {"result": {"count": count}, "state": {"count": count}}
TOOLS = {"add_value": {
    "description": "Add a number", "effect": "write", "handler": add,
    "input_schema": {"type": "object", "properties": {"amount": {"type": "integer"}},
                     "required": ["amount"], "additionalProperties": False},
}}
PY
""")
            self.assertEqual(outcome["exit_code"],0,outcome)
            preview=workspace.preview()["preview_id"]
            publication = iter((
                {"tool_calls": [{"id": "publish", "type": "function", "function": {
                    "name": "workspace_publish", "arguments": "{}",
                }}]},
                {"content": "Published"},
            ))
            publisher = Harness(store, provider=lambda *_: {"choices": [{"message": next(publication)}]})
            publish_round = publisher.submit(workspace, "Publish the draft.")
            publisher.execute(workspace, publish_round)
            receipt = next(row["output"] for row in workspace.session.round(publish_round)
                           if row["event"] == "tool_result")
            first = receipt["version"]
            self.assertEqual(receipt["published_write_tools"], ["add_value"])
            self.assertEqual(workspace.info()["active"], first)
            self.assertEqual(workspace.call("add_value",{"amount":4},preview=preview)["result"]["count"],5)
            self.assertEqual(workspace.data()["state"]["count"],1)

            preview_ids = iter(("", preview, None))

            def model(messages, tools):
                self.assertIn("call_preview", {item["function"]["name"] for item in tools})
                self.assertIn('/ergon/project.md', messages[0]["content"])
                self.assertNotIn("Define business operations", messages[0]["content"])
                current = next(preview_ids)
                if current is None:
                    self.assertIn("You haven't called a current published write tool", messages[0]["content"])
                    return {"choices": [{"message": {"content": "Checked"}, "finish_reason": "stop"}]}
                arguments = {"preview_id": current, "name": "add_value", "args": {"amount": 3}}
                call = {"id": "preview-" + (current or "missing"), "type": "function",
                        "function": {"name": "call_preview", "arguments": json.dumps(arguments)}}
                return {"choices": [{"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}

            harness = Harness(store, provider=model)
            self.assertIn("Define business operations", harness.read(workspace, "/ergon/project.md")["content"])
            round_id = harness.submit(workspace, "Try adding three without saving it.")
            harness.execute(workspace, round_id)
            results = [row["output"] for row in workspace.session.round(round_id) if row["event"] == "tool_result"]
            self.assertIn("preview ID", str(results[0]["error"]))
            self.assertEqual(results[1], {"result": {"count": 8}, "revision": 2})
            self.assertEqual(workspace.data()["state"]["count"], 1)
            self.assertEqual(workspace.data()["revision"], 0)
            review = workspace.preview(owner="review")["preview_id"]
            self.assertEqual(workspace.call("add_value", {"amount": 2}, preview=review)["result"]["count"], 3)
            self.assertEqual(workspace.current_preview(), preview)
            self.assertEqual(workspace.view(preview)["revision"], 2)
            workspace.close_preview("review")
            self.assertIsNone(workspace.current_preview("review"))
            self.assertEqual(workspace.view(preview)["revision"], 2)

            with self.assertRaises(ValueError):
                workspace.call("add_value",{"amount":"4"})
            rejection = events(workspace.traces / "workspace.jsonl")[-1]
            self.assertEqual((rejection["event"], rejection["action"], rejection["revision"]),
                             ("action_error", "add_value", 0))
            self.assertEqual(rejection["payload"], {"amount": "4"})
            with self.assertRaises(ValueError):
                workspace.call("add_value",{"amount":4},teaching=True)
            result=workspace.call("add_value",{"amount":2},receipt="test",version=first,revision=0)
            self.assertEqual(workspace.call("add_value",{"amount":2},receipt="test"),result)
            workspace.change("site/index.html",content="<!doctype html><h1>Counter v2</h1>")
            second=workspace.release(workspace.info()["draft"])["active"]
            self.assertNotEqual(first,second)
            self.assertEqual(workspace.rollback(second)["active"],first)
            self.assertEqual(workspace.data()["state"]["count"],3)
            self.assertEqual(workspace.site_file(first,"index.html"),b"<!doctype html><h1>Counter</h1>")

            identifier = Harness(store).submit(workspace, "Add five to the count.")
            session = workspace.session
            session.record("model_request", identifier, step=1)
            arguments = '{"amount":5}'
            session.record("model_response", identifier, step=1, finish_reason="tool_calls", message={
                "role": "assistant", "content": None, "tool_calls": [
                    {"id": "add", "type": "function", "function": {"name": "add_value", "arguments": arguments}},
                ],
            })
            session.record("tool_call", identifier, call_id="add", name="add_value", arguments=arguments)
            workspace.call("add_value", {"amount": 5}, receipt=f"{identifier}/add")
            revision = workspace.data()["revision"]

            def provider(messages, tools):
                self.assertEqual(messages[-1], {
                    "role": "tool", "tool_call_id": "add", "content": '{"count":8}',
                })
                return {"choices": [{"message": {"role": "assistant", "content": "The count is now 8."},
                                     "finish_reason": "stop"}]}

            store = Workspaces(workspace.root.parent)
            reopened = store.get(workspace.root.name)
            recovered = Harness(store, provider=provider).execute(reopened, identifier)
            self.assertEqual(recovered["status"], "complete")
            self.assertEqual(reopened.data()["state"]["count"], 8)
            self.assertEqual(reopened.data()["revision"], revision)
