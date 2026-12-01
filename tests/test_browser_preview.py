import json
import struct
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, PIPE, CompletedProcess, Popen
from unittest.mock import patch
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from benchmark.journeys.trial import Trial
from ergon.apps import Workspaces
from ergon.browser_preview import commands, find_driver, preview_address, published_path, rehearse, workflow_evidence
from ergon.screenshots import find_browser


class BrowserPreviewTest(unittest.TestCase):
    def test_review_evidence_requires_an_actual_page_write_and_the_matching_file(self):
        rows = [
            {"event": "tool_result", "name": "call_preview", "output": {"result": {"ok": True}}},
            {"event": "tool_call", "name": "browser_preview", "call_id": "browser",
             "arguments": '{"preview_id":"owned"}'},
            {"event": "tool_result", "name": "browser_preview", "call_id": "browser", "output": {
                "steps": [{"action": "download", "sha256": "verified", "path": "artifacts/browser.csv"}],
                "operations": [
                    {"name": "approve", "effect": "write", "changed": False},
                    {"name": "issue", "effect": "write", "changed": True,
                     "artifacts": ["artifacts/issued.md", "artifacts/second.md"]},
                ],
            }},
        ]
        for call_id, preview, path in (("same", "owned", "issued.md"), ("other", "other", "second.md"),
                                       ("download", "owned", "browser.csv")):
            rows.extend([
                {"event": "tool_call", "name": "read", "call_id": call_id,
                 "arguments": json.dumps({"path": f"artifacts/{path}", "preview_id": preview})},
                {"event": "tool_result", "name": "read", "call_id": call_id, "output": {"content": "Read"}},
            ])
        self.assertEqual(workflow_evidence(rows), {"browser_runs": 1, "page_writes": {"issue": 1},
                                                "direct_calls": 1, "downloads": 1, "exported_files_opened": 1,
                                                "downloaded_files_opened": 1})

    @unittest.skipUnless(which("git") and which("bwrap") and find_driver() and find_browser(),
                         "Git, the Linux sandbox and a local browser are required")
    def test_preview_bridge_lists_and_downloads_disposable_attachments(self):
        provider = r'''
import json
import sys
from pathlib import Path
from ergon.app_server import serve_apps

def provider(messages, tools):
    step = sum(message["role"] == "tool" for message in messages)
    publish = next(tool["function"]["description"] for tool in tools if tool["function"]["name"] == "workspace_publish")
    hint = "no completed browser rehearsal on the current draft"
    assert (hint in publish) == (step <= 2 or 6 <= step <= 7), (step, publish)
    if step == 3:
        assert "receipts show no saved business change" in publish, publish
    if step in (4, 5, 8):
        assert 'recorded saves through: ["acknowledge"]' in publish, publish
    receipts = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
    previews = [item for item in receipts if "preview_id" in item]
    if 6 <= step <= 7:
        assert '["site/changes.txt"]' in publish, publish
        assert 'browser_preview(preview_id=' + json.dumps(previews[-1]["preview_id"]) + ') with no steps' in publish, publish
    if step == 7:
        assert receipts[-1]["draft_version"] == previews[-1]["draft_version"]
        assert receipts[-1]["current_draft_version"] != receipts[-1]["draft_version"]
    if step == 8:
        assert receipts[-1]["replayed"], receipts[-1]
        assert receipts[-1]["preview_id"] != previews[0]["preview_id"]
        assert receipts[-1]["steps"][-1]["filename"] == "浏览器手工.csv", receipts[-1]
    if step >= 9:
        assert receipts[-1]["content"] == "name,value\nfrom browser,3\n", receipts[-1]
        return {"choices": [{"message": {"content": "Ready"}, "finish_reason": "stop"}]}
    calls = [
        ("shell", {"command": "printf 'name,value\\nnext,2\\n' > /scratch/later.csv"}),
        ("workspace_preview", {"files": ["/scratch/later.csv"]}),
        ("browser_preview", {"steps": [{"action": "click", "role": "button", "name": "Select"},
                                      {"action": "wait", "selector": "#position", "text": "record-7"}]}),
        ("browser_preview", {"observe": {"acknowledge": ["record", "details", "memo", "never"]},
                             "observe_results": {"acknowledge": ["handoff.kind", "handoff.finished", "handoff.memo", "missing"]},
                             "steps": [{"action": "wait", "selector": "#save"},
                                      {"action": "wait", "selector": "#position", "text": "record-7"},
                                      {"action": "fill", "role": "textbox", "name": "Reviewer", "value": "- Test Reviewer"},
                                      {"action": "click", "role": "button", "name": "Save"},
                                      {"action": "wait", "selector": "#receipt", "text": "Saved - Test Reviewer"},
                                      {"action": "download", "role": "button", "name": "Download generated file"}]}),
        ("browser_preview", {"link": "", "steps": [{"action": "wait", "selector": "#position", "text": "Queue"}]}),
        ("write", {"path": "site/changes.txt", "content": "Next draft"}),
        ("browser_preview", {"steps": [{"action": "wait", "selector": "#result", "text": "next"}]}),
        ("browser_preview", {}),
        ("read", {}),
    ]
    name, arguments = calls[step]
    if name == "browser_preview":
        arguments["preview_id"] = previews[-1]["preview_id"]
    if name == "read":
        arguments = {"preview_id": previews[-1]["preview_id"], "path": receipts[-1]["steps"][-1]["path"]}
    call = {"id": f"fixture-{step}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}
    return {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}, "finish_reason": "tool_calls"}]}

serve_apps(Path(sys.argv[1]), 0, provider=provider)
'''
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = Workspaces(root / "workspaces")
            workspace = store.create("Receipts")
            workspace.change("site/index.html", content="""<!doctype html><title>Files</title>
<p id="result"></p><button id="download" hidden>Download</button>
<button id="generated">Download generated file</button>
<section><span>Earlier draft</span><button aria-label="Duplicate" onclick="document.querySelector('#position').textContent='Earlier'">Old</button></section>
<section><span>Current "review"</span><button id="current" aria-label="Duplicate">Current</button></section>
<button id="next" onclick="location.hash='record-7'">Select</button><p id="position"></p>
<label>Reviewer <input id="reviewer" oninput="document.querySelector('#typed').textContent = this.value"></label>
<output id="typed"></output><button id="save" hidden>Save</button><p id="receipt"></p>
<script>
function renderPosition() {
  document.querySelector("#position").textContent = location.hash.slice(1) || "Queue";
}
addEventListener("hashchange", renderPosition);
renderPosition();
(async () => {
  const {inputs} = await ergon.inputs({query:"later"});
  const result = document.querySelector("#result");
  if (!inputs.length) { result.textContent = "No later files"; return; }
  const file = inputs[0];
  const rows = await ergon.input(file.path, {start_line:1, line_count:2});
  result.textContent = file.name + " " + JSON.stringify(rows);
  const control = document.querySelector("#download");
  control.hidden = false;
  control.onclick = () => ergon.download(file.path);
  document.querySelector("#generated").onclick = () =>
    ergon.download("浏览器手工.csv", "name,value\\nfrom browser,3\\n", "text/csv");
  document.querySelector("#current").onclick = control.onclick;
  const save = document.querySelector("#save");
  save.hidden = false;
  save.onclick = async () => {
    await ergon.call("acknowledge", {record:location.hash.slice(1), details:{source:"example"}, memo:"x".repeat(512)});
    document.querySelector("#receipt").textContent = "Saved " + document.querySelector("#reviewer").value;
  };
})();
</script>""")
            workspace.change("app.py", content='''from ergon_artifacts import write_artifact

def seed():
    return {"saved": False}

def acknowledge(state, args):
    write_artifact("receipt.txt", b"Saved")
    return {"result": {"ok": True, "handoff": {"kind": "draft", "finished": False, "memo": "x" * 512}},
            "state": {"saved": True}}

TOOLS = {"acknowledge": {"description": "Save a receipt", "input_schema": {"type": "object"},
                         "effect": "write", "handler": acknowledge}}
''')
            workspace.release(workspace.info()["draft"])
            workspace.change("site/notes.txt", content="Prepared draft")
            rehearsed = workspace.info()["draft"]
            with Popen([sys.executable, "-c", provider, str(root / "workspaces")],
                       stdout=PIPE, stderr=DEVNULL, text=True) as server:
                try:
                    origin = server.stdout.readline().removeprefix("Ergon ").strip()
                    trial = Trial(root / "trial", origin)
                    trial.state["workspace"] = workspace.root.name
                    trial.send("Try a later file.", [])
                    job = trial.wait(50)
                    self.assertEqual(job["status"], "complete", job.get("result"))
                    saved = Workspaces(root / "workspaces").get(workspace.root.name)
                    rows = saved.session.round(trial.state["run"])
                    preview = next(row["output"] for row in rows if row["event"] == "tool_result"
                                   and row["name"] == "workspace_preview")
                    navigation, browser, restart, stale, retested = (row["output"] for row in rows
                        if row["event"] == "tool_result" and row["name"] == "browser_preview")
                    self.assertNotIn("failed", navigation)
                    self.assertEqual(navigation["draft_version"], rehearsed)
                    self.assertEqual(navigation["project_fragment"], "#record-7")
                    self.assertNotIn("failed", browser)
                    self.assertEqual(browser["project_fragment"], "#record-7")
                    self.assertNotIn("failed", restart)
                    self.assertEqual(restart["project_fragment"], "")
                    self.assertEqual(preview["draft_version"], rehearsed)
                    self.assertEqual(stale["draft_version"], rehearsed)
                    self.assertEqual(stale["current_draft_version"], retested["draft_version"])
                    self.assertNotIn("current_draft_version", retested)
                    self.assertEqual(retested["project_fragment"], "#record-7")
                    self.assertEqual(retested["operations"], browser["operations"])
                    self.assertEqual(retested["steps"][-1]["sha256"], sha256(b"name,value\nfrom browser,3\n").hexdigest())
                    self.assertFalse((saved.root / "artifacts").exists())
                    receipt, = browser["operations"]
                    self.assertEqual({key: value for key, value in receipt.items() if key != "artifacts"},
                                     {"name": "acknowledge", "effect": "write", "revision": 1, "changed": True,
                                      "arguments": {"record": "record-7"},
                                      "result": {"handoff.kind": "draft", "handoff.finished": False}})
                    artifact, = receipt["artifacts"]
                    self.assertTrue(artifact.endswith("-receipt.txt"))
                    self.assertEqual(saved.data()["revision"], 0)
                    replay_url = f"{origin}/?preview={retested['preview_id']}#{workspace.root.name}"
                    observed = rehearse(find_driver(), replay_url, [
                        {"action": "wait", "selector": "#result", "text": "next"},
                        {"action": "fill", "selector": "#reviewer", "value": "First action"},
                        {"action": "wait", "selector": "#typed", "text": "First action"},
                        {"action": "download", "selector": "#download"},
                        {"action": "download", "role": "button", "name": "Download"},
                        {"action": "download", "role": "button", "name": "Duplicate", "within": 'Current "review"'},
                        {"action": "click", "role": "button", "name": "Duplicate", "within": "Earlier draft"},
                        {"action": "wait", "selector": "#position", "text": "Earlier"},
                    ], scratch=root)
                    self.assertNotIn("failed", observed)
                    digest = sha256(b"name,value\nnext,2\n").hexdigest()
                    self.assertEqual([row["sha256"] for row in observed["steps"] if row["action"] == "download"], [digest] * 3)
                    ambiguous = rehearse(find_driver(), replay_url, [
                        {"action": "wait", "selector": "#result", "text": "next"},
                        {"action": "download", "role": "button", "name": "Duplicate"},
                    ], scratch=root)
                    self.assertIn("More than one element", ambiguous["failed"]["error"])
                    outside = rehearse(find_driver(), replay_url, [
                        {"action": "wait", "selector": "#result", "text": "next"},
                        {"action": "download", "role": "button", "name": "Download", "within": "Earlier draft"},
                    ], scratch=root)
                    self.assertIn("No element matches", outside["failed"]["error"])
                    live = rehearse(find_driver(), f"{origin}/#{workspace.root.name}", [
                        {"action": "wait", "selector": "#result", "text": "No later files"},
                    ], scratch=root)
                    self.assertNotIn("failed", live)
                finally:
                    server.terminate()

    @unittest.skipUnless(which("git") and find_driver() and find_browser(), "Git and a local browser are required")
    def test_page_lists_and_paginates_its_own_attachments_by_filename(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = Workspaces(root / "workspaces")
            workspace = store.create("Files")
            workspace.add_inputs([{"name": name, "base64": "YQ=="}
                                  for name in ("parts-A.csv", "photo.jpg", "Parts-B.CSV")])
            for start in range(0, 61, 12):
                workspace.add_inputs([{"name": f"image-{number}.jpg", "base64": "YQ=="}
                                      for number in range(start, min(start + 12, 61))])
            store.create("Other files").add_inputs([{"name": "parts-private.csv", "base64": "Yg=="}])
            workspace.change("site/index.html", content="""<!doctype html><title>Files</title>
<p id="first"></p><p id="next"></p><p id="large"></p><p id="invalid"></p>
<script>
(async () => {
  const {inputs, next_offset} = await ergon.inputs({query:"PARTS", limit:1});
  const next = await ergon.inputs({query:"parts", limit:1, offset:next_offset});
  document.querySelector("#first").textContent = JSON.stringify(inputs);
  document.querySelector("#next").textContent = JSON.stringify(next);
  const wide = await ergon.inputs({query:"image-", limit:100});
  const tail = await ergon.inputs({query:"image-", limit:100, offset:wide.next_offset});
  document.querySelector("#large").textContent = JSON.stringify([wide.inputs.length, wide.next_offset, tail.inputs.length]);
  try { await ergon.input("wrong"); }
  catch (error) { document.querySelector("#invalid").textContent = error.message; }
})();
</script>""")
            workspace.release(workspace.info()["draft"])
            with Popen([sys.executable, "-m", "ergon", "serve", "--data", folder, "--port", "0"],
                       stdout=PIPE, stderr=DEVNULL, text=True) as server:
                try:
                    origin = server.stdout.readline().removeprefix("Ergon ").strip()
                    observed = rehearse(find_driver(), f"{origin}/#{workspace.root.name}", [
                        {"action": "wait", "selector": "#next", "text": "parts-A.csv"},
                        {"action": "text", "selector": "#first"},
                        {"action": "text", "selector": "#next"},
                        {"action": "wait", "selector": "#large", "text": "[60,60,1]"},
                        {"action": "wait", "selector": "#invalid", "text": "Use an attachment ID"},
                    ], scratch=root)
                    self.assertNotIn("failed", observed)
                    self.assertEqual(json.loads(observed["steps"][1]["output"]),
                                     [{"name": "Parts-B.CSV", "path": "inputs/3"}])
                    self.assertEqual(json.loads(observed["steps"][2]["output"]),
                                     {"inputs": [{"name": "parts-A.csv", "path": "inputs/1"}], "next_offset": None})
                finally:
                    server.terminate()

    @unittest.skipUnless(which("git") and find_driver() and find_browser(), "Git and a local browser are required")
    def test_refresh_from_a_shared_link_keeps_the_record_opened_after_it(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = Workspaces(root / "workspaces").create("Orders")
            workspace.change("site/index.html", content="""<!doctype html><title>Orders</title>
<a id="next" href="#record=B">Open B</a><a id="queue" href="#">Show queue</a><p id="record"></p>
<script>
function render() {
  document.querySelector('#record').textContent = new URLSearchParams(location.hash.slice(1)).get('record') || 'Queue';
}
addEventListener('hashchange', render);
render();
</script>""")
            workspace.release(workspace.info()["draft"])
            with Popen([sys.executable, "-m", "ergon", "serve", "--data", folder, "--port", "0"],
                       stdout=PIPE, stderr=DEVNULL, text=True) as server:
                try:
                    origin = server.stdout.readline().removeprefix("Ergon ").strip()
                    address = f"{origin}/?{urlencode({'project': '#record=A'})}#{workspace.root.name}"
                    steps = [
                        {"action": "wait", "selector": "#record", "text": "A"},
                        {"action": "screenshot"},
                        {"action": "click", "selector": "#next"},
                        {"action": "wait", "selector": "#record", "text": "B"},
                        {"action": "screenshot"},
                        {"action": "reload"},
                        {"action": "wait", "selector": "#record", "text": "B"},
                        {"action": "click", "selector": "#queue"},
                        {"action": "wait", "selector": "#record", "text": "Queue"},
                        {"action": "reload"},
                        {"action": "wait", "selector": "#record", "text": "Queue"},
                        {"action": "resize", "width": 640, "height": 700},
                        {"action": "wait", "selector": "#record", "text": "Queue"},
                        {"action": "bounds", "selector": "#record"},
                        {"action": "screenshot"},
                    ]
                    captures = {}

                    def save(name, content):
                        captures[name] = content
                        return name

                    observed = rehearse(find_driver(), address, steps, scratch=root, save_screenshot=save)
                    self.assertEqual(len(observed["steps"]), len(steps), observed.get("failed"))
                    first = captures[observed["steps"][1]["image"]]
                    second = captures[observed["steps"][4]["image"]]
                    self.assertTrue(first.startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertTrue(second.startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertNotEqual(first, second)
                    resized = captures[observed["steps"][-1]["image"]]
                    self.assertEqual(struct.unpack_from(">II", resized, 16), (640, 700))
                    bounds = observed["steps"][-2]["bounds"]
                    self.assertGreater(bounds["width"], 300)
                    self.assertLessEqual(bounds["width"], 640)
                    self.assertGreater(bounds["height"], 0)
                    request = Request(f"{origin}/api/workspaces/{workspace.root.name}/preview", data=b"{}",
                                      headers={"Content-Type": "application/json"})
                    with urlopen(request, timeout=5) as response:
                        preview = json.load(response)["preview_id"]
                    address = preview_address(origin, workspace.root.name, preview, "#record=B")
                    opened = rehearse(find_driver(), address, [
                        {"action": "wait", "selector": "#record", "text": "B"},
                    ], scratch=root)
                    self.assertEqual(len(opened["steps"]), 1, opened.get("failed"))
                finally:
                    server.terminate()

    def test_share_link_opens_the_bound_preview_at_the_record(self):
        origin = "http://127.0.0.1:8000"
        link = "https://desk.test/?project=%23item%3Dthird%252Bpart#workspace"
        self.assertEqual(preview_address(origin, "workspace", "draft", link),
                         origin + "/?preview=draft&project=%23item%3Dthird%252Bpart#workspace")
        self.assertEqual(preview_address(origin, "workspace", "draft", "#record=plan:PL-001"),
                         origin + "/?preview=draft&project=%23record%3Dplan%3APL-001#workspace")
        rehearsal = preview_address(origin, "workspace", "draft", "/?project=%23record%3D42#workspace")
        self.assertEqual(rehearsal, origin + "/?preview=draft&project=%23record%3D42#workspace")
        self.assertEqual(published_path(rehearsal), "/?project=%23record%3D42#workspace")
        for invalid in (link.replace("workspace", "another"), link.replace("https:", "file:"),
                        link.replace("project=", "unknown="), link.replace("/?", "/other?"),
                        "#" + "a" * 2048):
            with self.subTest(link=invalid), self.assertRaisesRegex(ValueError, "this workspace"):
                preview_address(origin, "workspace", "draft", invalid)

    def test_form_values_are_literal_arguments(self):
        self.assertEqual(list(commands([
            {"action": "fill", "selector": "#notes", "value": "--session other"},
            {"action": "select", "selector": "#choice", "value": "-1"},
            {"action": "press", "value": "Control+a"},
        ])), [
            ["fill", "#notes", "--", "--session other"],
            ["select", "#choice", "--", "-1"],
            ["press", "Control+a"],
        ])

    def test_browser_commands_cannot_override_the_session_or_open_an_address(self):
        for step in (
            {"action": "open", "value": "http://127.0.0.1/"},
            {"action": "click", "selector": "--session"},
            {"action": "press", "value": "--relaunch"},
            {"action": "reload", "selector": "#frame"},
        ):
            with self.subTest(step=step), self.assertRaises(ValueError):
                list(commands([step]))

    def test_drag_accepts_points_relative_to_the_same_element(self):
        step = {"action": "drag", "selector": "#canvas", "start": [10, 50], "end": [45, 75]}
        self.assertEqual(list(commands([step])), [["drag", "#canvas", "#canvas", [10, 50], [45, 75]]])
        with self.assertRaisesRegex(ValueError, "percentages"):
            list(commands([{**step, "start": [-1, 0]}]))

    def test_resize_requires_supported_integer_dimensions(self):
        step = {"action": "resize", "width": 640, "height": 700}
        self.assertEqual(list(commands([step])), [["set", "viewport", "640", "700"]])
        for invalid in ("640", 20, 10000):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Viewport width"):
                list(commands([{**step, "width": invalid}]))

    def test_download_rejects_a_filename_with_the_step_number(self):
        steps = [{"action": "reload"}, {"action": "download", "target": "handoff.csv"}]
        with self.assertRaisesRegex(ValueError, r"Step 2 \(download\): missing selector, unsupported target"):
            list(commands(steps))

    def test_wait_for_text_keeps_selector_and_expected_text_literal(self):
        selector = '#result[data-name="东区"]'
        expected = '已保存 "B3"'
        command, condition = next(commands([
            {"action": "wait", "selector": selector, "text": expected},
        ]))
        self.assertEqual(command, "wait_text")
        self.assertIn(f"document.querySelectorAll({json.dumps(selector)})", condition)
        self.assertIn(f".includes({json.dumps(expected)})", condition)
        for overrides in ({"state": "hidden"}, {"text": " "}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, "visible element"):
                list(commands([{"action": "wait", "selector": selector, "text": expected, **overrides}]))

    def test_rehearsal_reports_the_page_as_it_was_when_a_step_failed(self):
        calls = []

        def browser(argv, **options):
            command, *arguments = argv[5:]
            calls.append(command)
            if command == "--json" and arguments == ["errors"]:
                return CompletedProcess(argv, 0, '{"data": {"errors": [{"text": "Error: Export failed."}]}}', "")
            if command == "--json":
                return CompletedProcess(argv, 0, '{"data": {}}', "")
            if command == "wait" and arguments[0] == "#next":
                return CompletedProcess(argv, 1, "", "The next control is still hidden.")
            if command == "snapshot":
                return CompletedProcess(argv, 0, 'dialog "Review changes"', "")
            return CompletedProcess(argv, 0, "", "")

        with patch("ergon.browser_preview.subprocess.run", side_effect=browser):
            result = rehearse("browser", "http://127.0.0.1:8000", [
                {"action": "click", "selector": "#review"},
                {"action": "wait", "selector": "#next"},
                {"action": "click", "selector": "#confirm"},
            ])
        self.assertEqual(calls[-6:], ["click", "wait", "snapshot", "--json", "eval", "close"])
        self.assertEqual(result["failed"], {
            "step": 2, "action": "wait", "selector": "#next",
            "error": "The next control is still hidden.", "snapshot": 'dialog "Review changes"',
            "page_errors": "Error: Export failed.",
        })

    def test_large_observations_return_pages(self):
        snapshot = "header\n" + "设备\n" * 5000 + "dialog"

        def browser(argv, **options):
            command, *arguments = argv[5:]
            if command == "--json":
                return CompletedProcess(argv, 0, '{"data": {}}', "")
            if command == "wait" and arguments[0] == "#missing":
                return CompletedProcess(argv, 1, "", "Control unavailable.")
            return CompletedProcess(argv, 0, snapshot if command in {"snapshot", "get"} else "", "")

        with patch("ergon.browser_preview.subprocess.run", side_effect=browser):
            result = rehearse("browser", "http://127.0.0.1:8000", [
                {"action": "snapshot", "offset": len(snapshot) - 6, "limit": 10},
                {"action": "text", "selector": "main", "limit": 20},
                {"action": "wait", "selector": "#missing"},
            ])
        snapshot_step, text_step = result["steps"]
        self.assertEqual(snapshot_step["output"], "dialog")
        self.assertIsNone(snapshot_step["output_page"]["next_offset"])
        self.assertEqual(text_step["output"], snapshot[:20])
        self.assertEqual(text_step["output_page"]["next_offset"], 20)
        self.assertEqual(result["failed"]["snapshot_page"]["total_characters"], len(snapshot))
        self.assertLess(len(result["failed"]["snapshot"]), len(snapshot))
