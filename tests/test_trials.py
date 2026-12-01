import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from shutil import which
from unittest.mock import patch

from benchmark.journeys.audit import (
    append_only_history, audit_investigation, audit_stage, business_activity, design_inputs, home_interactions, round_interactions,
    round_timing,
)
from benchmark.journeys.replay import replay
from benchmark.journeys.reopen import reopen
from benchmark.journeys.rerun import follow_up, opening_intake, replay_actions
from benchmark.journeys.score import RUBRIC
from benchmark.journeys.trial import Trial, archived_inputs, browser_preview_usage, evidence_hashes, model_usage
from ergon.apps import Workspaces
from ergon.session import Session, round_view


@unittest.skipUnless(which("git"), "Git is required")
class TrialTest(unittest.TestCase):
    def test_first_rerun_restores_only_the_home_opening_attachments_in_disclosure_order(self):
        with tempfile.TemporaryDirectory() as folder:
            reference = Path(folder)
            (reference / "inputs").mkdir()
            (reference / "inputs.json").write_text(json.dumps(dict.fromkeys(("1", "2", "3"), "same.csv")))
            for identifier, material in enumerate((b"first", b"other", b"clarification"), 1):
                (reference / "inputs" / str(identifier)).write_bytes(material)
            inputs = archived_inputs(reference)
            message = {"event": "message", "workspace": "", "text": "Could we handle these here?",
                       "disclosed": [inputs["2"], inputs["1"]]}
            answer = {"event": "answer", "text": "The later explanation", "disclosed": [inputs["3"]]}
            (reference / "transcript.jsonl").write_text(json.dumps(message) + "\n" + json.dumps(answer) + "\n")
            delivery = {"attachments": inputs, "evidence_hashes": evidence_hashes(reference)}
            self.assertEqual(opening_intake(reference, delivery, inputs),
                             {"prompt": message["text"], "input_ids": ["2", "1"]})

            (reference / "inputs" / "2").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "differs from its recorded evidence"):
                opening_intake(reference, delivery, archived_inputs(reference))

    def test_replay_binds_a_new_id_for_later_workbench_actions(self):
        class Workbench:
            def __init__(self):
                self.calls = []

            def call(self, name, arguments, *, source):
                self.calls.append((name, arguments, source))
                return {"revision": len(self.calls)}

            def data(self):
                return {"state": {"records": [{"current": "new-id"}]}}

        workspace = Workbench()
        create = {"action": "edit", "revision": 1, "payload": {"title": "old-id"}}
        approve = {"action": "approve", "revision": 2,
                   "payload": {"revision": "old-id", "note": "Related to old-id"}}
        binding = {"old-id": {"after": 1, "path": ["state", "records", 0, "current"]}}
        created, confirmed = replay_actions(workspace, [create, approve], binding)
        self.assertEqual(workspace.calls, [
            ("edit", {"title": "old-id"}, "workbench"),
            ("approve", {"revision": "new-id", "note": "Related to old-id"}, "workbench"),
        ])
        self.assertEqual(created["references"], {"old-id": "new-id"})
        self.assertEqual(confirmed["archived_arguments"], approve["payload"])

    def test_follow_up_only_replays_workbench_actions_before_the_message(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            previous, reference = root / "second", root / "third"
            before = previous / "trajectories/workspace.jsonl"
            after = reference / "trajectories/workspace.jsonl"
            for path in (before, after):
                path.parent.mkdir(parents=True)

            def log(path, rows):
                path.write_text("".join(json.dumps(row) + "\n" for row in rows))

            approval = {"event": "action", "time": 2, "source": "workbench",
                        "action": "approve", "payload": {"record": "A"}, "revision": 1}
            base = [{"event": "release", "time": 1}]
            log(before, base)
            log(after, [*base, approval, {"event": "action", "time": 4, "source": "assistant"}])
            prior = [{"event": "start", "round": "prior"}, {"event": "complete", "round": "prior"}]
            log(previous / "trajectories/session.jsonl", prior)
            (previous / "delivery.json").write_text(json.dumps({"stage": "second", "workspace": "example"}))
            start = {"event": "start", "time": 3, "round": "feedback", "prompt": "What changed?", "input_ids": ["1"]}
            log(reference / "trajectories/session.jsonl", [*prior, start, {"event": "complete", "round": "feedback"}])
            manifest = reference / "delivery.json"
            manifest.write_text(json.dumps({"stage": "third", "round_id": "feedback", "workspace": "example",
                                            "evidence_hashes": evidence_hashes(reference)}))
            self.assertEqual(follow_up(reference), ("third", ("first", "second"), start, [approval]))

            log(after, [*base, {**approval, "source": "assistant"}])
            with self.assertRaisesRegex(ValueError, "archive differs"):
                follow_up(reference)
            manifest.write_text(json.dumps({"stage": "third", "round_id": "feedback", "workspace": "example",
                                            "evidence_hashes": evidence_hashes(reference)}))
            with self.assertRaisesRegex(ValueError, "intervening workspace events"):
                follow_up(reference)

    def test_decision_replay_changes_one_field_without_using_future_context(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            trajectory = root / "trajectories"
            trajectory.mkdir()
            session = Session(trajectory)
            session.record("start", "early", prompt="Earlier task")
            session.record("model_response", "early", message={"role": "assistant", "content": "Earlier answer"},
                           finish_reason="stop")
            session.record("complete", "early")
            session.record("compact", summary="Archived summary", through="early")
            session.record("start", "current", prompt="Find the old issued file.")
            tool = {"type": "function", "function": {"name": "browser_preview", "description": "Open the page."}}
            session.record("model_request", "current", step=1, instructions="Compare the saved file.",
                           tools=[tool], message_count=3)
            session.record("model_response", "current", step=1, model="deepseek-flash", finish_reason="stop",
                           message={"role": "assistant", "content": "The page opened."})
            session.record("complete", "current")
            session.record("compact", summary="Later summary", through="current")
            (root / "delivery.json").write_text(json.dumps({"round_id": "current"}))

            def provider(messages, tools):
                self.assertEqual(messages[0], {"role": "system", "content": "Compare the saved file."})
                self.assertEqual(messages[1]["content"], "Earlier work, compacted for reference:\nArchived summary")
                self.assertEqual(messages[2]["content"], "Find the old issued file.")
                self.assertEqual(tools[0]["function"]["description"], "Download the saved file.")
                return {"model": "deepseek-flash", "choices": [{"finish_reason": "stop", "message": {"content": "Tried."}}]}

            result = replay(root, 1, "Open the page.", "Download the saved file.", root,
                            tool="browser_preview", provider=provider)
            self.assertEqual(result["recorded"]["text"], "The page opened.")
            self.assertEqual(result["replay"]["text"], "Tried.")
            self.assertFalse(result["actions_executed"])
            self.assertEqual(result["requests"]["recorded"]["messages"], result["requests"]["replay"]["messages"])
            self.assertNotEqual(result["requests"]["recorded"]["tools"], result["requests"]["replay"]["tools"])

    def test_browser_metrics_distinguish_captured_images_from_successful_reads(self):
        trace = [
            {"event": "tool_call", "name": "browser_preview"},
            {"event": "tool_result", "name": "browser_preview", "output": {"operations": [
                {"name": "list_items"}, {"name": "save_item", "result": {"handoff.finished": False}},
                {"name": "list_items", "result": {}},
            ], "earlier_operations_omitted": 2, "steps": [
                {"action": "screenshot", "image": "artifacts/one.png"},
                {"action": "screenshot", "image": "artifacts/two.png"},
            ]}},
            {"event": "tool_call", "name": "browser_preview"},
            {"event": "tool_result", "name": "browser_preview", "output": {"error": "Invalid steps"}},
        ]
        for call_id, path, output in (
            ("read-1", "artifacts/one.png", {"content": "A dialog is open."}),
            ("read-2", "artifacts/two.png", {"error": "Preview closed."}),
            ("repeat", "artifacts/one.png", {"content": "A dialog is open."}),
            ("other", "artifacts/document.png", {"content": "An unrelated drawing."}),
        ):
            trace.extend([
                {"event": "tool_call", "name": "read", "call_id": call_id,
                 "arguments": json.dumps({"path": path, "preview_id": "preview"})},
                {"event": "tool_result", "name": "read", "call_id": call_id, "output": output},
            ])
        metrics = browser_preview_usage(trace)
        self.assertEqual(metrics["actions"], {"screenshot": 2})
        self.assertEqual(metrics["tool_errors"], 1)
        self.assertEqual(metrics["distinct_preview_images_read"], 1)
        self.assertEqual(metrics["observed_operations"], {"list_items": 2, "save_item": 1})
        self.assertEqual(metrics["observed_results"], {"save_item": 1})
        self.assertEqual(metrics["earlier_operations_omitted"], 2)

    def test_timing_totals_only_measured_responses_and_tools_with_receipts(self):
        trace = [
            {"event": "model_response", "seconds": 1.25},
            {"event": "model_response"},
            {"event": "tool_call", "name": "browser_preview", "call_id": "first", "time": 10},
            {"event": "tool_result", "call_id": "first", "time": 12.5},
            {"event": "tool_call", "name": "browser_preview", "call_id": "second", "time": 14},
            {"event": "tool_result", "call_id": "second", "time": 14.5},
            {"event": "tool_call", "name": "shell", "call_id": "unfinished", "time": 20},
            {"event": "waiting_input", "card": "answer", "time": 21},
            {"event": "waiting_input", "card": "answer", "time": 22},
            {"event": "user_answer", "card": "answer", "time": 25.5},
            {"event": "waiting_input", "card": "unanswered", "time": 27},
        ]
        self.assertEqual(round_timing(trace), {
            "measured_model_responses": 1, "model_response_seconds": 1.25,
            "tool_elapsed_seconds": {"browser_preview": 3},
            "measured_replies": 1, "waiting_for_replies_seconds": 4.5,
        })
        self.assertIsNone(round_timing([])["model_response_seconds"])

    def test_model_usage_preserves_provider_zero_and_excludes_unreported_fields(self):
        trace = [
            {"event": "model_response", "usage": {"prompt_tokens": 10, "completion_tokens": 2,
                                                   "prompt_cache_hit_tokens": 0}},
            {"event": "model_response", "usage": {"prompt_tokens": 20, "completion_tokens": 7}},
            {"event": "model_response"},
            {"event": "delegation", "usage": {"prompt_tokens": 100}},
        ]
        self.assertEqual(model_usage(trace), {"responses": 3, "usage_reports": 2, "models": [],
                                             "prompt_tokens": 30, "completion_tokens": 9,
                                             "prompt_cache_hit_tokens": 0})

    def test_activity_uses_the_current_rounds_published_operation_receipt(self):
        trace = [{"event": "start", "round": "current"},
                 {"event": "tool_call", "call_id": "try", "name": "call_preview"},
                 {"event": "tool_call", "call_id": "save", "name": "update_item"},
                 {"event": "tool_call", "call_id": "read", "name": "get_item"}]
        save = {"event": "action", "action": "update_item", "changed": True, "revision": 4}
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "workspace.jsonl"
            self.assertIsNone(business_activity(trace, log)["published_writes"])
            rows = [{**save, "receipt": None}, {**save, "receipt": "older/save"},
                    {**save, "receipt": "current/missing"}, {**save, "receipt": "current/save"},
                    {**save, "changed": False, "action": "get_item", "receipt": "current/read"}]
            log.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual(business_activity(trace, log), {
                "preview_calls": 1,
                "published_writes": [{"operation": "update_item", "revision": 4, "call_id": "save"}],
            })

    def test_interactions_distinguish_prepublication_replies_from_later_clarification(self):
        trace = [
            {"event": "start", "time": 100, "round": "current"},
            {"event": "tool_result", "name": "present", "output": {"presentation": {"id": "first"}}},
            {"event": "waiting_input", "time": 112.25, "card": "first"},
            {"event": "user_answer", "card": "first"},
            {"event": "tool_result", "name": "workspace_preview", "output": {"preview_id": "preview"}},
            {"event": "tool_result", "name": "browser_preview", "output": {"steps": [], "failed": {}}},
            {"event": "tool_result", "name": "call_preview", "output": {"result": {}}},
            {"event": "tool_result", "time": 160, "name": "workspace_publish", "output": {"version": "commit"}},
            {"event": "tool_result", "name": "workspace_publish", "output": {"version": "commit"}},
            {"event": "tool_result", "name": "present", "output": {"presentation": {"id": "second"}}},
            {"event": "waiting_input", "card": "second"},
            {"event": "user_answer", "card": "second"},
        ]
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "workspace.jsonl"
            rows = [
                {"event": "edit", "round": "current", "time": 101, "filename": "AGENTS.md"},
                {"event": "edit", "round": "earlier", "time": 105, "filename": "app.py"},
                {"event": "edit", "round": "current", "time": 115, "files": ["site/index.html"]},
            ]
            log.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual(round_interactions(trace, log), {
                "presentations": 2, "waiting_cards": 2, "answered_waiting_cards": 2,
                "answered_before_first_publish": 1,
                "first_wait_seconds": 12.25, "first_publish_seconds": 60,
                "first_app_edit_seconds": 15,
                "published_versions": 1, "published_versions_before_first_wait": 0,
                "browser_rehearsals_at_release": [
                    {"version": "commit", "completed_browser_rehearsal": False, "observed_page_saves": []}
                ] * 2,
                "preview_tools_completed_before_first_publish": ["call_preview", "workspace_preview"],
            })

    def test_publish_rehearsal_counts_only_the_released_draft(self):
        trace = [{"event": "tool_result", "name": name, "output": output} for name, output in [
            ("browser_preview", {"draft_version": "draft-inspected", "steps": [
                {"action": "snapshot"}, {"action": "screenshot"}, {"action": "wait"}]}),
            ("workspace_publish", {"version": "draft-inspected"}),
            ("browser_preview", {"draft_version": "draft-a", "steps": [{"action": "click"}], "operations": [
                {"name": "save_item", "effect": "write", "changed": True},
                {"name": "try_other", "effect": "write", "changed": False}]}),
            ("browser_preview", {"draft_version": "draft-b", "steps": [{"action": "click"}], "failed": {}}),
            ("workspace_publish", {"version": "draft-a"}),
            ("workspace_publish", {"version": "draft-b"}),
            ("browser_preview", {"steps": [{"action": "click"}]}),
            ("workspace_publish", {"version": "draft-c"}),
        ]]
        self.assertEqual(round_interactions(trace)["browser_rehearsals_at_release"], [
            {"version": "draft-inspected", "completed_browser_rehearsal": False, "observed_page_saves": []},
            {"version": "draft-a", "completed_browser_rehearsal": True, "observed_page_saves": ["save_item"]},
            {"version": "draft-b", "completed_browser_rehearsal": False, "observed_page_saves": []},
            {"version": "draft-c", "completed_browser_rehearsal": None, "observed_page_saves": None},
        ])

    def test_answer_keeps_the_form_values_with_the_original_card(self):
        with tempfile.TemporaryDirectory() as folder:
            trial = Trial(Path(folder), "http://127.0.0.1")
            trial.state.update(workspace="scope", run="round")
            card = {"id": "form", "title": "Confirm the delivery"}
            with patch.object(trial, "request", return_value={"id": "round"}) as request:
                trial.answer({"pending": "form", "cards": [card]}, choice=0, values={"quantity": 120})
                self.assertEqual(request.call_args.args[1]["values"], {"quantity": 120})
            record = json.loads((trial.directory / "transcript.jsonl").read_text())
            self.assertEqual(record["question"], card)
            self.assertEqual(record["values"], {"quantity": 120})

    def test_home_clarification_counts_answers_once_and_stops_at_entry(self):
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / "transcript.jsonl"
            self.assertIsNone(home_interactions(transcript))
            rows = [
                {"event": "message", "time": 100, "workspace": ""},
                {"event": "observed", "time": 110, "status": "waiting_input", "workspace": ""},
                {"event": "observed", "time": 112, "status": "waiting_input", "workspace": ""},
                {"event": "answer", "time": 113, "workspace": ""},
                {"event": "entered", "time": 145, "workspace": "project", "run": "first-round"},
                {"event": "answer", "time": 199, "workspace": "project"},
            ]
            transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual(home_interactions(transcript, delivered_round="first-round", delivered_at=200), {
                "answered_clarifications": 1, "first_observed_wait_seconds": 10, "entered_seconds": 45,
                "request_to_delivery_seconds": 100,
            })
            self.assertIsNone(home_interactions(transcript, delivered_round="another", delivered_at=200)
                              ["request_to_delivery_seconds"])

    def test_design_input_index_records_evidence_and_when_it_was_used(self):
        trace = [
            {"event": "tool_result", "time": 10, "name": "read_skill",
             "output": {"name": "interface", "resource": "SKILL.md", "content": "# Interface"}},
            {"event": "tool_result", "time": 11, "name": "search", "output": {"error": "Unavailable"}},
            {"event": "tool_result", "time": 12, "name": "workspace_publish", "output": {"version": "commit"}},
            {"event": "delegation", "time": 13, "source_preview": "prepared", "events": [
                {"event": "start", "time": 8.2}, {"event": "complete", "time": 13},
            ]},
            {"event": "tool_call", "name": "read", "call_id": "guide",
             "arguments": '{"path":"/ergon/project.md"}'},
            {"event": "tool_result", "time": 14, "name": "read", "call_id": "guide",
             "output": {"content": "# Reference"}},
            {"event": "tool_call", "name": "read", "call_id": "failed-guide",
             "arguments": '{"path":"/ergon/project.md"}'},
            {"event": "tool_result", "time": 15, "name": "read", "call_id": "failed-guide",
             "output": {"error": "Unavailable"}},
        ]
        skill, review, guide = design_inputs(trace)
        self.assertEqual(skill, {"kind": "skill", "name": "interface", "resource": "SKILL.md",
                                "sha256": hashlib.sha256(b"# Interface").hexdigest(),
                                "event_index": 1, "time": 10, "before_first_publish": True})
        self.assertEqual(review, {"kind": "independent_review", "status": "complete",
                                  "event_index": 4, "time": 13, "before_first_publish": False,
                                  "elapsed_seconds": 4.8, "source_preview": "prepared"})
        self.assertEqual(guide, {"kind": "project_guide", "path": "/ergon/project.md",
                                 "sha256": hashlib.sha256(b"# Reference").hexdigest(),
                                 "event_index": 6, "time": 14, "before_first_publish": False})

    def test_freeze_requires_a_distinct_complete_round_and_consistent_state(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            contents = b"original values\r\n"
            workspace = Workspaces(root / "workspaces").create("Review", [
                {"name": "source.csv", "base64": base64.b64encode(contents).decode()}
            ])
            workspace.change("site/index.html", content="<!doctype html><h1>Review</h1>")
            previous = workspace.release(workspace.info()["draft"])["active"]
            workspace.change("site/index.html", content="<!doctype html><h1>Review current</h1>")
            version = workspace.release(workspace.info()["draft"])["active"]
            workspace.change("AGENTS.md", content="A new note saved after release.")
            draft = workspace.info()["draft"]
            (workspace.root / "artifacts").mkdir(exist_ok=True)
            artifact = workspace.root / "artifacts" / "delivered.csv"
            artifact.write_bytes(b"saved delivery\r\n")
            trial = Trial(root / "evidence", "http://127.0.0.1")
            trial.state["workspace"] = workspace.root.name

            def add_round(identifier, result):
                trial.state["run"] = identifier
                workspace.session.record("start", identifier, prompt="Open the workspace.")
                workspace.session.record("model_request", identifier, step=1, instructions="Use the current page.",
                                         tools=[], runtime={"checkout": "test-build"})
                workspace.session.record("model_response", identifier, model="test",
                                         message={"role": "assistant", "content": "Ready."},
                                         usage={"prompt_tokens": 10, "completion_tokens": 3})
                workspace.session.record(result, identifier)

            def request(path):
                if path.endswith("/view"):
                    return workspace.view()
                return round_view(workspace.session.round(path.rsplit("/", 1)[-1]))

            with patch.object(trial, "request", side_effect=request):
                add_round("opening", "complete")
                trial.freeze("first", root)
                first = json.loads((trial.directory / "first/delivery.json").read_text())
                self.assertEqual(first["round_id"], "opening")
                self.assertEqual(first["version"], version)
                self.assertEqual(first["conversation_model_usage"]["prompt_tokens"], 10)
                context = first["context_revisions"][0]
                self.assertEqual(context["runtime"], {"checkout": "test-build"})
                self.assertRegex(context["instructions_sha256"], r"^[0-9a-f]{64}$")
                self.assertRegex(context["tools_sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(first["attachments"]["1"], {
                    "name": "source.csv", "sha256": hashlib.sha256(contents).hexdigest(),
                })
                archived_input = trial.directory / "first/inputs/1"
                self.assertEqual(audit_stage(trial.directory, "first", "BUY", "")["state"], "verified_archive")
                delivery_file = trial.directory / "first/delivery.json"
                tampered_usage = {**first["conversation_model_usage"], "prompt_tokens": 1}
                delivery_file.write_text(json.dumps({**first, "conversation_model_usage": tampered_usage}))
                self.assertFalse(audit_stage(trial.directory, "first", "BUY", "")["checks"]["model_usage"])
                delivery_file.write_text(json.dumps(first))
                archived_input.write_bytes(b"changed after capture")
                self.assertEqual(audit_stage(trial.directory, "first", "BUY", "")["state"], "invalid_archive")
                archived_input.write_bytes(contents)
                archived_data = trial.directory / "first/data.json"
                original_data = archived_data.read_text()
                archived_data.write_text(original_data + "\n")
                checks = audit_stage(trial.directory, "first", "BUY", "")["checks"]
                self.assertTrue(checks["data_revision"])
                self.assertFalse(checks["evidence_hashes"])
                archived_data.write_text(original_data)
                archived = trial.directory / "first"
                self.assertTrue((archived / "app.bundle").is_file())
                self.assertTrue(audit_stage(trial.directory, "first", "BUY", "")["checks"]["project_refs"])
                original_review = trial.directory / "first-review.json"
                original_review.write_text(json.dumps({"case": "BUY", "version": version,
                                                        "tasks": {}}))
                linked = root / "continuation-evidence"
                linked.mkdir()
                (linked / "first").symlink_to(archived, target_is_directory=True)
                inherited = audit_stage(linked, "first", "BUY", RUBRIC.read_text())
                self.assertEqual(Path(inherited["review_file"]), original_review)
                self.assertEqual(inherited["review"]["version"], version)
                original_review.unlink()
                delivery_file = archived / "delivery.json"
                saved_delivery = delivery_file.read_text()
                delivery_file.write_text(json.dumps({**first, "draft": version}))
                self.assertFalse(audit_stage(trial.directory, "first", "BUY", "")["checks"]["project_refs"])
                delivery_file.write_text(saved_delivery)
                copy = reopen(archived, root / "review")
                restored = Workspaces(root / "review/workspaces").get(copy["workspace"])
                self.assertNotEqual(restored.root.name, workspace.root.name)
                self.assertEqual(restored.info()["active"], version)
                self.assertEqual(restored.info()["draft"], version)
                self.assertEqual(restored.data(), workspace.data())
                self.assertEqual(restored.inventory(), workspace.inventory())
                self.assertEqual((restored.root / "artifacts/delivered.csv").read_bytes(), artifact.read_bytes())
                self.assertFalse(restored.session.history())
                continued_root = root / "continuation"
                continued = reopen(archived, continued_root, preserve_session=True)
                resume = Workspaces(continued_root / "workspaces").get(continued["workspace"])
                self.assertEqual(resume.root.name, workspace.root.name)
                self.assertEqual(resume.info()["active"], version)
                self.assertEqual(resume.info()["draft"], draft)
                self.assertEqual(resume.info()["previous"], previous)
                self.assertEqual(resume.session.history(), workspace.session.history())
                self.assertEqual(resume.session.round("opening"), workspace.session.round("opening"))
                self.assertEqual(resume.data(), workspace.data())
                with self.assertRaisesRegex(ValueError, "already has this workspace ID"):
                    reopen(archived, continued_root, preserve_session=True)
                with self.assertRaisesRegex(SystemExit, "new completed round"):
                    trial.freeze("second", root)
                self.assertFalse((trial.directory / "second").exists())

                add_round("followup", "complete")
                trial.freeze("second", root)
                second = json.loads((trial.directory / "second/delivery.json").read_text())
                self.assertEqual(second["round_id"], "followup")
                self.assertEqual(second["version"], version)
                self.assertTrue(append_only_history(archived, trial.directory / "second", "session.jsonl"))
                self.assertTrue(append_only_history(archived, trial.directory / "second", "workspace.jsonl"))
                later = trial.directory / "second/trajectories/session.jsonl"
                original = later.read_bytes()
                later.write_bytes(original.replace(b"Open the workspace.", b"Edit the workspace.", 1))
                self.assertFalse(append_only_history(archived, trial.directory / "second", "session.jsonl"))
                later.write_bytes(original)

                add_round("failure", "error")
                with self.assertRaisesRegex(SystemExit, "must be complete"):
                    trial.freeze("third", root)
                self.assertFalse((trial.directory / "third").exists())

            add_round("later", "complete")
            job = round_view(workspace.session.round("later"))
            view = workspace.view()
            with patch.object(trial, "request",
                              side_effect=[job, view, {**view, "revision": view["revision"] + 1}]):
                with self.assertRaisesRegex(SystemExit, "changed during capture"):
                    trial.freeze("third", root)
            self.assertFalse((trial.directory / "third").exists())
            self.assertEqual(list(trial.directory.glob(".freeze-*")), [])

            with patch.object(trial, "request", side_effect=request):
                with self.assertRaisesRegex(SystemExit, "Freeze third"):
                    trial.freeze("diagnostic", root)
                trial.freeze("third", root)
                with self.assertRaisesRegex(SystemExit, "new completed round"):
                    trial.freeze("diagnostic", root)
                add_round("reproduction", "complete")
                trial.freeze("diagnostic", root)
                self.assertTrue(append_only_history(trial.directory / "third", trial.directory / "diagnostic",
                                                    "session.jsonl"))
                self.assertEqual(audit_stage(trial.directory, "diagnostic", "BUY", "")["state"], "verified_archive")
                self.assertEqual(audit_investigation(trial.directory, "BUY", "")["status"], "met")
