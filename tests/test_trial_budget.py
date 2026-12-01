from contextlib import closing
from datetime import datetime, timezone
import io
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ergon import engine
from ergon.trial_budget import BEIJING, TrialBudget, peak_time, token_charge


class TrialBudgetTest(unittest.TestCase):
    def test_beijing_boundaries_weekends_and_holidays(self):
        cases = {
            "2026-12-01T08:59:59": False,
            "2026-12-01T09:00:00": True,
            "2026-12-01T11:59:59": True,
            "2026-12-01T12:00:00": False,
            "2026-12-01T14:00:00": True,
            "2026-12-01T17:59:59": True,
            "2026-12-01T18:00:00": False,
            "2026-10-10T10:00:00": False,  # Saturday make-up workday.
            "2026-10-05T10:00:00": False,
            "2027-06-09T15:00:00": False,
            "2027-06-10T15:00:00": True,
        }
        for local, expected in cases.items():
            with self.subTest(local=local):
                instant = datetime.fromisoformat(local).replace(tzinfo=BEIJING)
                self.assertEqual(peak_time(instant.astimezone(timezone.utc)), expected)

    def test_both_usage_formats_price_only_reported_tokens(self):
        self.assertEqual(token_charge("/chat/completions", {
            "prompt_tokens": 100, "prompt_cache_hit_tokens": 70, "completion_tokens": 2,
        }), 39_400)
        self.assertEqual(token_charge("/responses", {
            "input_tokens": 100, "input_tokens_details": {"cached_tokens": 70}, "output_tokens": 2,
        }), 39_400)

    def test_peak_transport_denied_and_shared_ledger_admits_up_to_limit(self):
        with TemporaryDirectory() as folder:
            ledger = Path(folder) / "paid.sqlite3"
            budget = TrialBudget(ledger)
            payload = b'{"model":"deepseek-flash","max_tokens":393216}'
            noon = datetime(2026, 12, 1, 12, tzinfo=BEIJING)
            with patch.object(engine, "_trial_budget", budget), patch("ergon.engine.deepseek_key", return_value="test"):
                with patch("ergon.trial_budget.datetime") as clock, patch("ergon.engine.urllib.request.urlopen") as transport:
                    clock.now.return_value = noon.replace(hour=9)
                    with self.assertRaisesRegex(RuntimeError, "off-peak"):
                        engine.deepseek_request("/chat/completions", payload)
                    transport.assert_not_called()
                with patch.object(TrialBudget, "check_time", return_value=noon):
                    other = TrialBudget(ledger)
                    for _ in range(5):
                        other.reserve("/chat/completions", payload)
                    with patch("ergon.engine.urllib.request.urlopen") as transport:
                        with self.assertRaisesRegex(RuntimeError, "budget"):
                            engine.deepseek_request("/chat/completions", payload)
                        transport.assert_not_called()
                    budget.settle(1, "/chat/completions", {"prompt_tokens": 2, "completion_tokens": 1})
                    with patch("ergon.engine.urllib.request.urlopen", return_value=io.BytesIO(
                        b'{"usage":{"input_tokens":100,"input_tokens_details":{"cached_tokens":70},"output_tokens":2}}'
                    )):
                        engine.deepseek_request("/responses", b'{"model":"deepseek-flash","max_output_tokens":1000}')
            with closing(sqlite3.connect(ledger)) as db:
                self.assertEqual(db.execute("SELECT cost FROM requests WHERE id=6").fetchone(), (39_400,))
