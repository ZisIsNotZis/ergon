import unittest
from unittest.mock import patch

from ergon.services import search_web


class InlineSearchTest(unittest.TestCase):
    def test_completed_search_sources_survive_an_incomplete_summary(self):
        source = {"url": "https://example.com/work", "title": "Work", "snippet": "A completed result."}
        pending = {"url": "https://example.com/pending", "title": "Pending"}
        reply = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {"type": "web_search_call", "status": "completed", "action": {"sources": [source]}},
                {"type": "web_search_call", "status": "in_progress", "action": {"sources": [pending]}},
                {"type": "message", "status": "incomplete", "content": [
                    {"type": "output_text", "text": "W", "annotations": [pending]},
                ]},
            ],
        }
        with patch("ergon.services.deepseek_request", return_value=reply):
            self.assertEqual(search_web("Work", 5), {"results": [source]})
