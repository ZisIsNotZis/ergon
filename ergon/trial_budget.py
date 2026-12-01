"""Billing guard for paid DeepSeek trials using a shared SQLite ledger."""

from contextlib import closing
from datetime import datetime, time
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
# State Council holiday notices, 国办发明电〔2025〕7号 and〔2026〕10号.
HOLIDAYS = {
    2026: ((101, 103), (215, 223), (404, 406), (501, 505), (619, 621), (925, 927), (1001, 1007)),
    2027: ((101, 103), (205, 213), (403, 405), (501, 505), (609, 609), (915, 915), (1001, 1007)),
}
PEAK = ((time(9), time(12)), (time(14), time(18)))
# Off-peak nanoyuan per token, DeepSeek Flash.
HIT, MISS, OUTPUT = 20, 1000, 4000
BUDGET_YUAN = 15
LIMIT = BUDGET_YUAN * 1_000_000_000
CONTEXT = 1_048_576
MAX_OUTPUT = 393_216
ENDPOINTS = {"/chat/completions": "max_tokens", "/responses": "max_output_tokens"}


def peak_time(when):
    when = when.astimezone(BEIJING)
    day = when.month * 100 + when.day
    return (when.weekday() < 5 and any(start <= when.time() < end for start, end in PEAK)
            and not any(start <= day <= end for start, end in HOLIDAYS.get(when.year, ())))


def token_charge(path, usage):
    if path == "/responses":
        inputs = usage["input_tokens"]
        hits = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)
        outputs = usage["output_tokens"]
    else:
        inputs = usage["prompt_tokens"]
        hits = usage.get("prompt_cache_hit_tokens", (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        outputs = usage["completion_tokens"]
    if any(type(n) is not int or n < 0 for n in (inputs, hits, outputs)) or hits > inputs:
        raise ValueError("Invalid DeepSeek token usage.")
    return hits * HIT + (inputs - hits) * MISS + outputs * OUTPUT


class TrialBudget:
    def __init__(self, ledger):
        self.ledger = Path(ledger).resolve()
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY, path TEXT, opened TEXT, "
                       "cost INTEGER NOT NULL, usage TEXT)")

    @staticmethod
    def check_time():
        now = datetime.now(BEIJING)
        if peak_time(now):
            raise RuntimeError("Paid trials only send DeepSeek requests during Beijing off-peak hours.")
        return now

    def reserve(self, path, data):
        self.check_time()
        if path not in ENDPOINTS:
            raise RuntimeError("This DeepSeek endpoint has no paid trial budget rules.")
        body = json.loads(data)
        if body.get("model") != "deepseek-flash" or body.get("stream"):
            raise RuntimeError("Paid trials require a non-streaming DeepSeek Flash request.")
        maximum = body.get(ENDPOINTS[path], MAX_OUTPUT)
        if type(maximum) is not int or not 0 < maximum <= MAX_OUTPUT:
            raise RuntimeError("The DeepSeek request has no supported output allowance.")
        reserve = CONTEXT * MISS + maximum * OUTPUT
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = self.check_time()
            spent = db.execute("SELECT COALESCE(SUM(cost), 0) FROM requests").fetchone()[0]
            if spent + reserve > LIMIT:
                raise RuntimeError(f"The ¥{BUDGET_YUAN} paid trial budget cannot cover another DeepSeek request.")
            return db.execute("INSERT INTO requests (path, opened, cost) VALUES (?, ?, ?)",
                              (path, now.isoformat(), reserve)).lastrowid

    def settle(self, request, path, usage):
        try:
            cost = token_charge(path, usage)
        except (KeyError, TypeError, ValueError, AttributeError):
            # If the provider has not reported usage, retain the reservation.
            return
        self._update(request, cost, usage)

    def cancel(self, request, reason):
        self._update(request, 0, {"reason": reason})

    def _update(self, request, cost, usage):
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("UPDATE requests SET cost = ?, usage = ? WHERE id = ?",
                       (cost, json.dumps(usage), request))
