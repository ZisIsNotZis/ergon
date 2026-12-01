"""DeepSeek transport and the conversational tool loop."""
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import IncompleteRead
from pathlib import Path
from typing import Callable
from .native import validate_input
from .session import for_context, provider_failure, round_messages
from .trial_budget import TrialBudget

MAX_STEPS = 32
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_trial_budget = None


def configure_paid_trial(ledger):
    global _trial_budget
    _trial_budget = TrialBudget(ledger)


def check_paid_trial():
    if _trial_budget is None:
        raise ValueError("Start a paid trial host with --trial-ledger.")
    _trial_budget.check_time()


class ProviderError(RuntimeError):
    def __init__(self, status):
        self.status = status
        messages = {
            401: "DeepSeek could not authorize the request. Check the configured API key.",
            402: "The DeepSeek account has insufficient balance. Saved work is in the record.",
        }
        super().__init__(messages.get(status, f"DeepSeek HTTP {status}"))


@dataclass(frozen=True)
class Tool:
    description: str
    handler: Callable[..., dict]
    parameters: dict[str, str | dict]
    optional: tuple[str, ...] = ()
    input_schema: dict | None = None

    def parameters_schema(self):
        return self.input_schema or {
            "type": "object",
            "properties": {key: {"type": spec} if isinstance(spec, str) else spec
                           for key, spec in self.parameters.items()},
            "required": [key for key in self.parameters if key not in self.optional],
            "additionalProperties": False,
        }

    def schema(self, name):
        return {"type": "function", "function": {
            "name": name,
            "description": self.description,
            "parameters": self.parameters_schema(),
        }}

    def invoke(self, arguments):
        validate_input("Arguments", self.parameters_schema(), arguments)
        return self.handler(**arguments)


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def deepseek_key():
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        try:
            key = (Path.home() / ".ergon/deepseek.key").read_text().strip()
        except FileNotFoundError:
            pass
    if not key:
        auth = Path.home() / ".pi/agent/auth.json"
        try:
            key = json.loads(auth.read_text())["deepseek"]["key"]
        except (OSError, ValueError, KeyError) as exc:
            raise RuntimeError("No DeepSeek API key was found. Run ./start --configure or set DEEPSEEK_API_KEY.") from exc
    return key


def deepseek_request(path, data, content_type="application/json", timeout=240):
    request = urllib.request.Request(
        "https://api.deepseek.com" + path, data,
        {"Authorization": "Bearer " + deepseek_key(), "Content-Type": content_type},
    )
    budget = _trial_budget
    reservation = budget.reserve(path, data) if budget is not None else None
    if budget is not None:
        try:
            budget.check_time()
        except RuntimeError:
            budget.cancel(reservation, "Peak hours began before dispatch.")
            raise
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        if budget is not None and exc.code in {401, 402}:
            budget.cancel(reservation, f"DeepSeek HTTP {exc.code}")
        raise ProviderError(exc.code) from exc
    if budget is not None:
        budget.settle(reservation, path, result.get("usage") if isinstance(result, dict) else None)
    return result


def deepseek(messages, tools, effort="low"):
    payload = dict(model="deepseek-flash", reasoning_effort=effort,
                   messages=messages, tools=tools, max_tokens=393216)
    return deepseek_request("/chat/completions", compact_json(payload).encode())


def result_excerpt(values, budget, depth):
    excerpt = {}
    for key, value in values.items():
        if budget < 128:
            break
        if len(key.encode()) > 128:
            continue
        item_size = len(compact_json({key: value}).encode())
        if item_size > min(budget, 2048):
            if isinstance(value, dict) and depth:
                value = result_excerpt(value, min(2048, budget - 128), depth - 1)
            else:
                value = {"omitted": True}
                original = values[key]
                if isinstance(original, (dict, list)):
                    value["items"] = len(original)
            item_size = len(compact_json({key: value}).encode())
        if item_size <= budget:
            excerpt[key] = value
            budget -= item_size
    return excerpt


def tool_content(output):
    if "presentation" in output:
        card=output["presentation"]
        blocks = card.get("blocks", ())
        return compact_json({"presentation_id":card["id"],"displayed":True,"waiting":card.get("wait",False),
                             "block_types":[block["kind"] for block in blocks],
                             "body_characters":sum(len(block.get("text", block.get("html", ""))) for block in blocks),
                             "action_count":len(card.get("actions",()))})
    content=compact_json(output)
    if (size := len(content.encode())) > 65536:
        return compact_json({"partial_result": result_excerpt(output, 8192, 3), "full_result_bytes": size,
                             "message": "The full result is recorded. Use a page, record reference, or saved file for details."})
    return content


def model_call(provider, messages, tools, record):
    for attempt in range(3):
        try:
            return provider(messages, tools)
        except (RuntimeError, OSError, IncompleteRead) as exc:
            if isinstance(exc, RuntimeError) and (
                    not isinstance(exc,ProviderError) or exc.status not in RETRYABLE_STATUS):
                raise
            if attempt == 2:
                raise
            record("retry", reason="temporary_provider_error", attempt=attempt + 1)
            time.sleep(1 + attempt)


def run(session, identifier, environment, provider=deepseek, recover=None, handoff=None, before_request=None,
        runtime=None):
    """Run or reconstruct a round. A started mutation is never blindly replayed."""
    def record(event, **fields):
        return session.record(event, identifier, **fields)

    rows = session.round(identifier)
    def history():
        summary, earlier, _ = session.context(identifier)
        messages = [{"role": "user", "content": "Earlier work, compacted for reference:\n" + summary}] if summary else []
        failures = []
        for previous in earlier:
            messages.extend(round_messages(session.projection(previous), tool_content))
            terminal = previous[-1]
            if terminal["event"] == "error":
                status = {"request_time": previous[0]["time"], "stopped_at": terminal["time"]}
                if failure := provider_failure(terminal):
                    status["provider_failure"] = failure
                failures.append(status)
        return messages, failures

    earlier_context, failures = history()
    messages = round_messages(session.projection(rows), tool_content, include_open=True)
    responses = [row for row in rows if row["event"] == "model_response"]
    completed = {row["call_id"]: row["output"] for row in rows if row["event"] == "tool_result"}
    started = {row["call_id"] for row in rows if row["event"] == "tool_call"}
    step = max((row["step"] for row in rows if row["event"] in {"model_request", "model_response"}), default=0)
    previous_instructions = next((row.get("instructions") for row in reversed(rows)
                                  if "instructions" in row), None)
    previous_tools = next((row.get("tools") for row in reversed(rows) if "tools" in row), None)
    previous_runtime = next((row["runtime"] for row in reversed(rows) if "runtime" in row), None)
    seen = {row["fingerprint"] for row in rows if row["event"] == "tool_result" and row.get("fingerprint")}
    no_progress = 0
    length_retries = 0

    def request_context(instructions):
        if failures:
            instructions += ("\nEarlier rounds stopped before completion. Use recorded results and check uncertain"
                             " writes before repeating them. Round times and known provider status:\n"
                             + compact_json(failures))
        return [{"role": "system", "content": instructions}, *earlier_context, *messages]

    def handle_calls(message, replay=False):
        progressed = False
        waiting = None
        for call in message.get("tool_calls") or []:
            call_id = call["id"]
            function = call["function"]
            name = function["name"]
            if call_id in completed:
                output = completed[call_id]
            else:
                registry, _ = environment(call_id)
                args = function["arguments"]
                record("tool_call", name=name, arguments=args, call_id=call_id)
                try:
                    arguments = json.loads(args)
                    if waiting or handoff and handoff():
                        output = {"error": {"code":"deferred", "message":"Resolve the current interaction before continuing."}}
                    elif replay and call_id in started:
                        output = recover(name, arguments, call_id) if recover else {
                            "error": {"code":"unknown_outcome", "message":"Check the current state before retrying."}}
                    else:
                        output = registry[name].invoke(arguments)
                except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
                    output = {"error": {"code":"tool_error","message":str(exc)}}
                key = compact_json([name, args])
                fingerprint = hashlib.sha256(key.encode()).hexdigest()
                new = "error" not in output and fingerprint not in seen
                record("tool_result", name=name, call_id=call_id, output=output,
                       fingerprint=fingerprint if new else None)
                seen.add(fingerprint)
                progressed |= new
                completed[call_id] = output
                messages.append({"role": "tool", "tool_call_id": call_id, "content": tool_content(output)})
            if output.get("presentation", {}).get("wait"):
                waiting = output["presentation"]["id"]
        return progressed, waiting

    try:
        if responses and not any(row["event"] in {"user_answer", "model_nudge"} for row in
                                 rows[rows.index(responses[-1]) + 1:]):
            response = responses[-1]
            message = response["message"]
            if response["finish_reason"] != "length":
                if not message.get("tool_calls") and message.get("content"):
                    record("complete")
                    return {"id": identifier, "status": "complete", "result": message["content"]}
                _, waiting = handle_calls(message, replay=True)
                if handoff and (next_scope := handoff()):
                    record("complete")
                    return {"id": identifier, "status": "complete", "handoff": next_scope}
                if waiting:
                    record("waiting_input", card=waiting)
                    return {"id": identifier, "status": "waiting_input"}

        while no_progress < MAX_STEPS:
            step += 1
            registry, instructions = environment(None)
            tools = [tool.schema(name) for name, tool in registry.items()]
            context = request_context(instructions)
            if before_request and before_request(context, tools):
                earlier_context, failures = history()
                messages = round_messages(session.projection(session.round(identifier)), tool_content, include_open=True)
                context = request_context(instructions)
            instructions = context[0]["content"]
            changes = {}
            if instructions != previous_instructions:
                changes["instructions"] = instructions
                previous_instructions = instructions
            if tools != previous_tools:
                changes["tools"] = tools
                previous_tools = tools
            if runtime is not None and runtime != previous_runtime:
                changes["runtime"] = runtime
                previous_runtime = runtime
            record("model_request", step=step, message_count=len(context), **changes)
            clock = time.monotonic()
            response = model_call(provider, context, tools, record)
            choice = response["choices"][0]
            message = choice["message"]
            finish = choice.get("finish_reason")
            record("model_response", step=step, id=response.get("id"), model=response.get("model"),
                   usage=response.get("usage"), seconds=round(time.monotonic() - clock, 3),
                   finish_reason=finish, message=message)
            if finish == "length":
                length_retries += 1
                if length_retries >= 3:
                    raise RuntimeError("The model repeatedly returned an incomplete step.")
                answer = "The previous step ended early. Continue from the work already completed and use smaller changes where helpful."
                if message.get("content"):
                    answer += "\nContinue after this text already shown:\n" + message["content"]
                record("model_nudge", answer=answer)
                messages.append({"role": "user", "content": answer})
                continue
            length_retries = 0
            messages.append(for_context(message))
            if not message.get("tool_calls"):
                if message.get("content"):
                    record("complete")
                    return {"id": identifier, "status": "complete", "result": message["content"]}
                answer = "Share the result so far or use the tools needed to finish."
                record("model_nudge", answer=answer)
                messages.append({"role": "user", "content": answer})
                no_progress += 1
                continue
            progressed, waiting = handle_calls(message)
            if handoff and (next_scope := handoff()):
                record("complete")
                return {"id": identifier, "status": "complete", "handoff": next_scope}
            if waiting:
                record("waiting_input", card=waiting)
                return {"id": identifier, "status": "waiting_input"}
            no_progress = 0 if progressed else no_progress + 1
        raise RuntimeError("Repeated calls did not make progress. Completed work is in the record.")
    except Exception as exc:
        details = {"provider":"deepseek", "provider_status": exc.status} if isinstance(exc,ProviderError) else {}
        record("error", message=str(exc), **details)
        raise
