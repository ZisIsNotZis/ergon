"""The append-only conversation and its projections for the model and UI."""
import json
import re
import time
from threading import RLock

from .journal import append, events

TERMINAL = {"complete", "error"}
INLINE_EXCHANGE = 12000
class Session:
    def __init__(self, directory=None):
        self.path = directory / "session.jsonl" if directory is not None else None
        self.lock = RLock()
        self._rounds = {}
        self._compactions = []
        self._history = []
        for row in events(self.path) if self.path is not None else ():
            self._index(row)

    def _index(self, row):
        event = row["event"]
        if event in {"compact", "context_reset"}:
            self._compactions.append(row)
            if event == "compact":
                self._history.append(row)
        else:
            self._rounds.setdefault(row["round"], []).append(row)
            if event == "start":
                self._history.append(row)

    def record(self, event, round_id=None, **data):
        with self.lock:
            fields = {"round": round_id, **data} if round_id else data
            row = append(self.path, event, **fields) if self.path is not None else {
                "event": event, "time": time.time(), **fields,
            }
            self._index(row)
            return row

    def round(self, identifier):
        with self.lock:
            return list(self._rounds.get(identifier, ()))

    def history(self):
        with self.lock:
            return [
                {"kind": "compact", "time": row["time"], "summary": row["summary"]}
                if row["event"] == "compact" else
                {"kind": "round", "id": row["round"], "request": row["prompt"], "time": row["time"],
                 "status": self._rounds[row["round"]][-1]["event"]}
                for row in self._history
            ]

    def next_work(self):
        with self.lock:
            return next((list(rows) for rows in self._rounds.values()
                         if rows[-1]["event"] not in TERMINAL), [])

    def cut(self, identifier):
        with self.lock:
            return next((row["active_through"] for row in reversed(self._compactions)
                         if row.get("active_round") == identifier), 1)

    def projection(self, rows):
        if not rows:
            return []
        cut = self.cut(rows[0]["round"])
        return [rows[0], *(row for row in rows[1:cut] if row["event"] == "user_answer"), *rows[cut:]]

    def context(self, current=None, keep=0, *, compact_scope=None):
        """Return the previous summary, complete round projections, and their stable boundary."""
        with self.lock:
            compact = self._compactions[-1] if self._compactions else {}
            if compact.get("scope") != compact_scope and compact.get("event") != "context_reset":
                compact = {}
            boundary = compact.get("through")
            rounds = list(self._rounds)
            start = rounds.index(boundary) + 1 if boundary in self._rounds else 0
            end = rounds.index(current) if current in self._rounds else len(rounds)
            eligible = []
            for identifier in rounds[start:end]:
                rows = self._rounds[identifier]
                if rows[-1]["event"] not in TERMINAL:
                    break
                eligible.append(rows)
            if keep:
                eligible = eligible[:-keep]
            through = eligible[-1][0]["round"] if eligible else boundary
            return compact.get("summary", ""), [list(rows) for rows in eligible], through


def answer_messages(row):
    if row.get("question"):
        yield {"role": "assistant", "content": row["question"]}
    answer = row["answer"]
    if selections := row.get("selections"):
        labels = "\n".join(f"- {item['field']}: {item['label']}" for item in selections)
        answer += "\n\nOption labels I selected:\n" + labels
    yield {"role": "user", "content": answer}


def intake_messages(rows):
    for row in rows:
        if row["event"] == "start":
            yield {"role": "user", "content": row["prompt"], "input_ids": row.get("input_ids", [])}
        elif row["event"] == "user_answer":
            for message in answer_messages(row):
                if message["role"] == "user":
                    message["input_ids"] = row.get("input_ids", [])
                yield message


def with_attachments(message, attachments):
    if not attachments:
        return message
    details = json.dumps(attachments, ensure_ascii=False, separators=(",", ":"))
    return {**message, "content": message["content"] + "\n\nAttached materials for this message:\n" + details}


def round_messages(rows, tool_content, include_open=False):
    """Recreate protocol messages, keeping every assistant tool call paired by ID."""
    messages = []
    pending = set()
    buffered = []
    started = set()
    for row in rows:
        event = row["event"]
        if event == "start":
            if intake := row.get("intake"):
                messages.extend(with_attachments({"role": message["role"], "content": message["content"]},
                                                 message.get("attachments")) for message in intake)
            else:
                messages.append(with_attachments({"role": "user", "content": row["prompt"]}, row.get("attachments")))
        elif event == "user_answer":
            messages.extend(answer_messages(row))
            messages[-1] = with_attachments(messages[-1], row.get("attachments"))
        elif event == "model_nudge":
            messages.append({"role": "user", "content": row["answer"]})
        elif event == "model_response" and row.get("finish_reason") != "length":
            message = for_context(row["message"])
            pending = {call["id"] for call in message.get("tool_calls", []) or []}
            if pending:
                buffered = [message]
            else:
                messages.append(message)
        elif event == "tool_call":
            started.add(row["call_id"])
        elif event == "tool_result" and row["call_id"] in pending:
            pending.remove(row["call_id"])
            buffered.append({"role": "tool", "tool_call_id": row["call_id"],
                             "content": tool_content(row["output"])})
            if not pending:
                messages.extend(buffered)
                buffered = []
        elif event == "error" and pending:
            for call in buffered[0]["tool_calls"]:
                ident = call["id"]
                if ident not in pending:
                    continue
                error = ({"code": "unknown_outcome",
                          "message": "The round stopped before recording this result. Inspect current state before repeating the call."}
                         if ident in started else
                         {"code": "not_run", "message": "The round stopped before this call ran."})
                buffered.append({"role": "tool", "tool_call_id": ident,
                                 "content": tool_content({"error": error})})
            messages.extend(buffered)
            pending.clear()
            buffered = []
    if include_open:
        messages.extend(buffered)
    return messages


def visible_presentation_references(arguments):
    try:
        payload = json.loads(arguments)
    except (TypeError, ValueError):
        return "{}"
    if not isinstance(payload, dict):
        return "{}"
    references = {key: payload[key] for key in ("title", "artifacts", "wait") if key in payload}
    for field in ("markdown", "html"):
        if isinstance(body := payload.get(field), str):
            references[field] = f"[{len(body)} characters omitted from conversation history]" if body else ""
    return json.dumps(references, ensure_ascii=False, separators=(",", ":"))


def for_context(message):
    calls = message.get("tool_calls") or ()
    if not any(call["function"]["name"] == "present" for call in calls):
        return message
    return {**message, "tool_calls": [
        {**call, "function": {**call["function"],
                             "arguments": visible_presentation_references(call["function"].get("arguments"))}}
        if call["function"]["name"] == "present" else call for call in calls
    ]}


def provider_failure(row):
    if row["event"] != "error":
        return None
    if "provider_status" in row:
        return {"provider": row["provider"], "status": row["provider_status"]}
    match = re.fullmatch(r"DeepSeek HTTP ([45][0-9]{2})", row.get("message") or "")
    return {"provider": "deepseek", "status": int(match[1])} if match else None


def round_view(rows):
    if not rows:
        return {"status": "missing"}
    turns, cards = [], []
    calls = {}
    for row in rows:
        event = row["event"]
        if event == "model_response" and row.get("finish_reason") != "length":
            message = row["message"]
            current_calls = []
            for call in (() if row.get("finish_reason") == "length" else message.get("tool_calls") or []):
                function = call["function"]
                name = function["name"]
                arguments = function["arguments"]
                item = {"id": call["id"], "name": name, "result": None}
                item["input"] = arguments if len(arguments) <= INLINE_EXCHANGE else {}
                if item["input"] != arguments:
                    item["large_input"] = True
                calls[call["id"]] = item
                current_calls.append(item)
            turns.append({"text": message.get("content") or "", "time": row["time"],
                          "reason": message.get("reasoning_content") or "", "calls": current_calls})
        elif event == "tool_call" and row["call_id"] in calls:
            calls[row["call_id"]]["started"] = row["time"]
        elif event == "tool_result" and row["call_id"] in calls:
            item = calls[row["call_id"]]
            item["time"] = row["time"]
            output = row["output"]
            if "presentation" in output:
                cards.append(output["presentation"])
            if "presentation" in output or len(json.dumps(output, ensure_ascii=False)) <= INLINE_EXCHANGE:
                item["result"] = output
            else:
                item["result"] = {}
                item["large_output"] = True
        elif event == "user_answer":
            turns.append({"text": row["answer"], "time": row["time"], "user": True, "calls": []})
    last = rows[-1]
    status = last["event"]
    transition = next((row for row in reversed(rows)
                       if row["event"] in {"workspace_created", "workspace_entered", "workspace_exited"}), {})
    workspace = transition.get("workspace")
    return {"status": status if status in TERMINAL | {"waiting_input", "start"} else "running",
            "request": rows[0]["prompt"], "time": rows[0]["time"], "turns": turns, "cards": cards,
            "sequence": len(rows),
            "activity": "tool" if any(call["result"] is None and call.get("started")
                                      for call in (turns[-1]["calls"] if turns else [])) else "model",
            "pending": last.get("card") if status == "waiting_input" else None,
            "result": last.get("message") if status == "error" else None,
            "failure": provider_failure(last),
            "workspace": workspace,
            "workspace_round": rows[0]["round"] if workspace and transition.get("carried", True) else None}


def exchange(rows, identifier):
    fields = {}
    for row in rows:
        if row.get("call_id") != identifier:
            continue
        if row["event"] == "tool_call":
            fields["input"] = row["arguments"]
        if row["event"] == "tool_result":
            fields["result"] = row["output"]
    return fields
