import json
import tempfile
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

from ergon.engine import ProviderError, Tool, run
from ergon.session import Session, round_view


def assistant_calls(*identifiers):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": ident, "type": "function", "function": {"name": "update_item", "arguments": "{}"}}
        for ident in identifiers
    ]}


class RecoveryTest(unittest.TestCase):
    @patch("ergon.engine.time.sleep")
    def test_partial_provider_response_retries_without_replaying_saved_action(self, sleep):
        session = Session()
        session.record("start", "request", prompt="Update the record.")
        saved = []
        requests = []

        def provider(messages, tools):
            requests.append(messages)
            if len(requests) == 1:
                return {"choices": [{"message": assistant_calls("save"), "finish_reason": "tool_calls"}]}
            if len(requests) == 2:
                raise IncompleteRead(b"")
            self.assertEqual(requests[-2], messages)
            return {"choices": [{"message": {"content": "Updated."}, "finish_reason": "stop"}]}

        def update():
            saved.append(1)
            return {"saved": True}

        result = run(session, "request",
                     lambda _: ({"update_item": Tool("Update the record.", update, {})}, "Help me."),
                     provider=provider)

        self.assertEqual(result["status"], "complete")
        self.assertEqual(saved, [1])
        self.assertEqual([x["attempt"] for x in session.round("request") if x["event"] == "retry"], [1])
        sleep.assert_called_once_with(1)

    def test_followup_retains_recorded_results_from_an_interrupted_tool_batch(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            session = Session(directory)
            session.record("start", "previous", prompt="Update the records.")
            session.record("model_response", "previous", step=1, finish_reason="tool_calls",
                           message=assistant_calls("saved", "unknown", "queued"))
            session.record("tool_call", "previous", call_id="saved", name="update_item", arguments="{}")
            session.record("tool_result", "previous", call_id="saved", name="update_item", output={"record": 7})
            session.record("tool_call", "previous", call_id="unknown", name="update_item", arguments="{}")
            session.record("error", "previous", message="DeepSeek HTTP 402")
            session.record("start", "next", prompt="What changed?")

            def provider(messages, tools):
                self.assertIn('"provider_failure":{"provider":"deepseek","status":402}', messages[0]["content"])
                answers = {message["tool_call_id"]: json.loads(message["content"])
                           for message in messages if message["role"] == "tool"}
                self.assertEqual(answers["saved"], {"record": 7})
                self.assertEqual(answers["unknown"]["error"]["code"], "unknown_outcome")
                self.assertEqual(answers["queued"]["error"]["code"], "not_run")
                return {"choices": [{"message": {"role": "assistant", "content": "Record 7 was saved."},
                                     "finish_reason": "stop"}]}

            recovered = Session(directory)
            result = run(recovered, "next", lambda _: ({}, "Help me with this work."), provider=provider)
            self.assertEqual(result["status"], "complete")
            self.assertEqual(len(recovered.round("previous")), 6)

    def test_provider_failure_keeps_monotonic_steps_after_restarting_a_request(self):
        session = Session()
        session.record("start", "request", prompt="Open the current list.")
        session.record("model_request", "request", step=1)

        def provider(messages, tools):
            raise ProviderError(402)

        with self.assertRaises(ProviderError):
            run(session, "request", lambda _: ({}, "Help me with this work."), provider=provider)
        rows = session.round("request")
        self.assertEqual([row["step"] for row in rows if row["event"] == "model_request"], [1, 2])
        self.assertEqual(round_view(rows)["failure"], {"provider": "deepseek", "status": 402})
