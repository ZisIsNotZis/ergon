"""Compare a recorded DeepSeek decision with one change to its model request."""

import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path
import tempfile

from ergon.engine import check_paid_trial, compact_json, configure_paid_trial, deepseek, tool_content
from ergon.session import Session, round_messages


def digest(value):
    return sha256(compact_json(value).encode()).hexdigest()


def model_request(delivery, step, scratch):
    metadata = json.loads((delivery / "delivery.json").read_text())
    identifier = metadata["round_id"]
    with (delivery / "trajectories/session.jsonl").open("rb") as source:
        if (expected := metadata.get("evidence_hashes", {}).get("trajectories/session.jsonl")):
            if file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError("The trajectory differs from the frozen delivery.")
            source.seek(0)
        with tempfile.TemporaryDirectory(prefix="decision-replay-", dir=scratch) as folder:
            path = Path(folder)
            with (path / "session.jsonl").open("wb") as truncated:
                for line in source:
                    request = json.loads(line)
                    truncated.write(line)
                    if (request.get("round"), request["event"], request.get("step")) == (
                        identifier, "model_request", step
                    ):
                        break
                else:
                    raise ValueError(f"No archived model request at step {step}.")
            session = Session(path)
            prefix = session.round(identifier)
            instructions = next((row["instructions"] for row in reversed(prefix) if "instructions" in row), None)
            tools = next((row["tools"] for row in reversed(prefix) if "tools" in row), None)
            if instructions is None or tools is None:
                raise ValueError("The original instructions and tool definitions were not archived.")
            summary, prior, _ = session.context(identifier)
            messages = [{"role": "system", "content": instructions}]
            if summary:
                messages.append({"role": "user", "content": "Earlier work, compacted for reference:\n" + summary})
            for rows in prior:
                messages.extend(round_messages(session.projection(rows), tool_content))
            messages.extend(round_messages(session.projection(prefix), tool_content, include_open=True))
        if len(messages) != request["message_count"]:
            raise ValueError(f"The request history could not be reconstructed at step {step}.")
        for line in source:
            response = json.loads(line)
            if (response.get("round"), response["event"], response.get("step")) == (
                identifier, "model_response", step
            ):
                return identifier, messages, tools, response
    raise ValueError(f"No archived model response at step {step}.")


def decision(message):
    return {"text": message.get("content"),
            "calls": [call["function"] for call in message.get("tool_calls") or []]}


def replay(delivery, step, before, after, scratch, *, tool=None, provider=deepseek):
    identifier, messages, tools, original = model_request(delivery, step, scratch)
    source = messages[0] if tool is None else next(
        (entry["function"] for entry in tools if entry["function"]["name"] == tool), None
    )
    key = "content" if tool is None else "description"
    if source is None or not before or source[key].count(before) != 1 or before == after:
        raise ValueError("Provide a changed excerpt that appears exactly once in the chosen instructions or tool.")
    hashes_before = {"messages": digest(messages), "tools": digest(tools)}
    source[key] = source[key].replace(before, after, 1)
    hashes_after = {"messages": digest(messages), "tools": digest(tools)}
    response = provider(messages, tools)
    answer = response["choices"][0]
    return {"round": identifier, "step": step, "message_count": len(messages), "changed_tool": tool,
            "requests": {"recorded": hashes_before, "replay": hashes_after},
            "recorded": {"model": original.get("model"), "finish_reason": original.get("finish_reason"),
                         **decision(original["message"])},
            "replay": {"model": response.get("model"), "finish_reason": answer.get("finish_reason"),
                       **decision(answer["message"])}, "actions_executed": False}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("delivery", type=Path, help="Frozen benchmark delivery directory")
    cli.add_argument("--step", required=True, type=int, help="Recorded model request number")
    cli.add_argument("--replace", required=True, type=Path, nargs=2, metavar=("BEFORE", "AFTER"),
                     help="Files containing the literal old and new text")
    cli.add_argument("--tool", help="Replace text in this tool's description instead of the system prompt")
    cli.add_argument("--scratch", type=Path, default=Path(".tmp"))
    cli.add_argument("--trial-ledger", type=Path, required=True)
    args = cli.parse_args()
    try:
        configure_paid_trial(args.trial_ledger)
        check_paid_trial()
        before, after = [path.read_text() for path in args.replace]
        args.scratch.mkdir(parents=True, exist_ok=True)
        result = replay(args.delivery, args.step, before, after, args.scratch, tool=args.tool)
    except (KeyError, OSError, ValueError, RuntimeError) as error:
        cli.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
