"""Audit frozen trial archives and identify missing independent review evidence."""

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from subprocess import CalledProcessError
from zipfile import BadZipFile, ZipFile

from ergon.apps import ACTIVE, PREVIOUS
from ergon.browser_preview import browser_rehearsal, saved_operations, workflow_evidence
from ergon.harness import PROJECT_GUIDE

from .score import RUBRIC, TASK_ROW, assess
from .trial import (
    STAGES, archived_inputs, browser_preview_usage, bundle_heads, context_revisions, evidence_hashes, latest_round,
    model_usage,
)


def read_json(path):
    return json.loads(path.read_text())


def first_publication(trace):
    return next((index for index, row in enumerate(trace)
                 if row["event"] == "tool_result" and row.get("name") == "workspace_publish"
                 and isinstance(row.get("output"), dict) and row["output"].get("version")), None)


def first_app_edit(workspace_log, round_id):
    if workspace_log is None or not workspace_log.is_file() or round_id is None:
        return None
    with workspace_log.open() as stream:
        for line in stream:
            row = json.loads(line)
            if row["event"] != "edit" or row.get("round") != round_id:
                continue
            paths = row.get("files") or [row.get("filename", "")]
            if any(path == "app.py" or path.startswith(("site/", "tools/")) for path in paths):
                return row.get("time")
    return None


def round_interactions(trace, workspace_log=None):
    first_publish = first_publication(trace)
    first_wait = next((index for index, row in enumerate(trace)
                       if row["event"] == "waiting_input"), None)
    start = trace[0].get("time") if trace and trace[0]["event"] == "start" else None
    draft_edit = first_app_edit(workspace_log, trace[0].get("round") if start is not None else None)

    def seconds_since_start(timestamp):
        if isinstance(start, (int, float)) and isinstance(timestamp, (int, float)) and timestamp >= start:
            return round(timestamp - start, 3)
        return None

    def event_seconds(index):
        return seconds_since_start(trace[index].get("time")) if index is not None else None

    waits = {row["card"] for row in trace if row["event"] == "waiting_input"}
    answers = {row["card"] for row in trace if row["event"] == "user_answer" and row.get("card") in waits}
    preview_results = {"workspace_preview": "preview_id", "call_preview": "result", "browser_preview": "steps"}
    rehearsal = set()
    rehearsed_drafts = defaultdict(set)
    releases = set()
    browser_rehearsals_at_release = []
    releases_before_question = set()
    for index, row in enumerate(trace):
        output = row.get("output")
        if row["event"] != "tool_result" or not isinstance(output, dict) or "error" in output:
            continue
        name = row.get("name")
        if checked := browser_rehearsal(row):
            rehearsed_drafts[checked.get("draft_version")].update(saved_operations(checked))
        if name == "workspace_publish" and (version := output.get("version")):
            releases.add(version)
            matched_rehearsal = version in rehearsed_drafts
            if not matched_rehearsal and None in rehearsed_drafts:
                matched_rehearsal = None
            browser_rehearsals_at_release.append({
                "version": version,
                "completed_browser_rehearsal": matched_rehearsal,
                "observed_page_saves": sorted(rehearsed_drafts.get(version, ())) if matched_rehearsal is not None else None,
            })
            if first_wait is not None and index < first_wait:
                releases_before_question.add(version)
        if (first_publish is None or index < first_publish) and preview_results.get(name) in output:
            if "failed" not in output:
                rehearsal.add(name)
    return {
        "presentations": sum("presentation" in row.get("output", {}) for row in trace
                             if row["event"] == "tool_result" and row.get("name") == "present"
                             and isinstance(row.get("output"), dict)),
        "waiting_cards": len(waits),
        "answered_waiting_cards": len(answers),
        "first_wait_seconds": event_seconds(first_wait),
        "first_publish_seconds": event_seconds(first_publish),
        "first_app_edit_seconds": seconds_since_start(draft_edit),
        "published_versions": len(releases),
        "browser_rehearsals_at_release": browser_rehearsals_at_release,
        "published_versions_before_first_wait": len(releases_before_question) if first_wait is not None else None,
        "preview_tools_completed_before_first_publish": sorted(rehearsal) if first_publish is not None else None,
        "answered_before_first_publish": None if first_publish is None else len({
            row["card"] for row in trace[:first_publish]
            if row["event"] == "user_answer" and row.get("card") in answers
        }),
    }


def home_interactions(transcript, *, delivered_round=None, delivered_at=None):
    if not transcript.is_file():
        return None
    opening = first_wait = entry = None
    entry_round = None
    answered = 0
    with transcript.open() as stream:
        for line in stream:
            row = json.loads(line)
            event = row["event"]
            if event == "entered":
                entry = row["time"]
                entry_round = row.get("run")
                break
            if row.get("workspace"):
                continue
            if event == "message" and opening is None:
                opening = row["time"]
            elif event == "observed" and row.get("status") == "waiting_input" and first_wait is None:
                first_wait = row["time"]
            elif event == "answer":
                answered += 1
    if opening is None:
        return None
    return {
        "answered_clarifications": answered,
        "first_observed_wait_seconds": round(first_wait - opening, 3) if first_wait is not None else None,
        "entered_seconds": round(entry - opening, 3) if entry is not None else None,
        "request_to_delivery_seconds": round(delivered_at - opening, 3)
        if (entry_round and entry_round == delivered_round and delivered_at is not None
            and delivered_at >= opening) else None,
    }


def round_timing(trace):
    starts = {}
    waiting = {}
    tool_seconds = defaultdict(float)
    model_seconds = 0.0
    reply_seconds = 0.0
    measured_responses = 0
    measured_replies = 0
    for row in trace:
        event = row["event"]
        if event == "model_response" and isinstance(seconds := row.get("seconds"), (int, float)):
            model_seconds += seconds
            measured_responses += 1
        elif event == "tool_call" and "time" in row:
            starts[row["call_id"]] = (row["name"], row["time"])
        elif event == "tool_result" and "time" in row and row["call_id"] in starts:
            name, began = starts.pop(row["call_id"])
            tool_seconds[name] += max(0, row["time"] - began)
        elif event == "waiting_input" and "time" in row:
            waiting.setdefault(row["card"], row["time"])
        elif event == "user_answer" and "time" in row and row.get("card") in waiting:
            began = waiting.pop(row["card"])
            reply_seconds += max(0, row["time"] - began)
            measured_replies += 1
    return {"measured_model_responses": measured_responses,
            "model_response_seconds": round(model_seconds, 3) if measured_responses else None,
            "measured_replies": measured_replies,
            "waiting_for_replies_seconds": round(reply_seconds, 3) if measured_replies else None,
            "tool_elapsed_seconds": {name: round(seconds, 3) for name, seconds in sorted(tool_seconds.items())}}


def design_inputs(trace):
    first_publish = first_publication(trace)
    entries = []
    project_reads = set()
    for index, row in enumerate(trace):
        if row["event"] == "tool_call" and row.get("name") == "read" and row.get("call_id"):
            try:
                arguments = json.loads(row["arguments"])
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(arguments, dict) and arguments.get("path") == PROJECT_GUIDE:
                project_reads.add(row["call_id"])
        timing = {"event_index": index + 1, "time": row.get("time"),
                  "before_first_publish": index < first_publish if first_publish is not None else None}
        if row["event"] == "delegation":
            events = row.get("events") or []
            review = {"kind": "independent_review", "status": events[-1]["event"] if events else None, **timing}
            if source := row.get("source_preview"):
                review["source_preview"] = source
            if events and "time" in events[0] and "time" in events[-1]:
                review["elapsed_seconds"] = round(events[-1]["time"] - events[0]["time"], 3)
            if evidence := workflow_evidence(events):
                review["evidence"] = evidence
            entries.append(review)
        if row["event"] != "tool_result" or not isinstance(output := row.get("output"), dict):
            continue
        name = row.get("name")
        if name == "read_skill" and isinstance(output.get("content"), str):
            entries.append({"kind": "skill", "name": output["name"], "resource": output.get("resource", "SKILL.md"),
                            "sha256": hashlib.sha256(output["content"].encode()).hexdigest(), **timing})
        if name == "read" and row.get("call_id") in project_reads and isinstance(output.get("content"), str):
            entries.append({"kind": "project_guide", "path": PROJECT_GUIDE,
                            "sha256": hashlib.sha256(output["content"].encode()).hexdigest(), **timing})
        if name == "fetch" and output.get("url"):
            entries.append({"kind": "reference", "url": output["url"], **timing})
        if name == "search":
            entries.extend({"kind": "search_result", "url": result["url"], **timing}
                           for result in output.get("results", []) if result.get("url"))
    return entries


def business_activity(trace, workspace_log):
    calls = {row["call_id"]: row["name"] for row in trace if row["event"] == "tool_call"}
    previews = sum(name in {"call_preview", "browser_preview"} for name in calls.values())
    if not trace or not workspace_log.is_file():
        return {"preview_calls": previews, "published_writes": None}
    prefix = trace[0]["round"] + "/"
    writes = {}
    with workspace_log.open() as stream:
        for line in stream:
            row = json.loads(line)
            receipt = row.get("receipt")
            if (row["event"] != "action" or not row.get("changed")
                    or not isinstance(receipt, str) or not receipt.startswith(prefix)):
                continue
            call_id = receipt.removeprefix(prefix)
            if calls.get(call_id) == row["action"]:
                writes[call_id] = {"operation": row["action"], "revision": row["revision"], "call_id": call_id}
    return {"preview_calls": previews, "published_writes": list(writes.values())}


def audit_stage(run, stage, case, rubric):
    directory = run / stage
    delivery_path = directory / "delivery.json"
    if not delivery_path.is_file():
        return {"state": "no_delivery"}

    delivery = read_json(delivery_path)
    version = delivery["version"]
    trace = latest_round(directory / "trajectories/session.jsonl")
    round_id = trace[0]["round"] if trace else None
    workspace = read_json(directory / "workspace.json")
    data = read_json(directory / "data.json")
    checks = {
        "stage": delivery["stage"] == stage,
        "workspace": delivery["workspace"] == workspace["id"],
        "completed_round": bool(trace) and trace[-1]["event"] == "complete"
        and delivery.get("round_id", round_id) == round_id,
    }
    with ZipFile(directory / "app.zip") as archive:
        checks["published_source"] = (archive.comment.decode() == version
                                      and "site/index.html" in archive.namelist()
                                      and archive.testzip() is None)
    if "sequence" in delivery.get("job", {}):
        checks["trace_length"] = delivery["job"]["sequence"] == len(trace)
    if "revision" in delivery:
        checks["data_revision"] = delivery["revision"] == data["revision"]
    contexts = context_revisions(trace)
    if "context_revisions" in delivery:
        checks["context_index"] = contexts == delivery["context_revisions"]
    usage = model_usage(trace)
    if "conversation_model_usage" in delivery:
        checks["model_usage"] = usage == delivery["conversation_model_usage"]
    inputs = archived_inputs(directory)
    if "attachments" in delivery:
        checks["attachment_hashes"] = delivery["attachments"] == inputs
    if "evidence_hashes" in delivery:
        checks["evidence_hashes"] = delivery["evidence_hashes"] == evidence_hashes(directory)
    if "draft" in delivery:
        try:
            refs = bundle_heads(directory / "app.bundle")
        except CalledProcessError:
            refs = {}
        checks["project_refs"] = (refs.get(ACTIVE) == version and refs.get("HEAD") == delivery["draft"]
                                  and refs.get(PREVIOUS) == delivery.get("previous"))
    workspace_log = directory / "trajectories/workspace.jsonl"
    result = {"state": "verified_archive" if all(checks.values()) else "invalid_archive",
              "round_id": round_id, "version": version, "workspace": workspace["id"],
              "checks": checks, "attachment_count": len(inputs), "context_index_available": bool(contexts),
              "server_identity_available": any("runtime" in row for row in contexts),
              "workspace_round_interactions": round_interactions(trace, workspace_log), "design_inputs": design_inputs(trace),
              "workspace_round_timing": round_timing(trace), "workspace_model_usage": usage,
              "browser_preview_usage": browser_preview_usage(trace),
              "business_activity": business_activity(trace, workspace_log)}
    if stage == "first":
        finished_at = trace[-1].get("time") if checks["completed_round"] else None
        result["home_interactions"] = home_interactions(
            directory / "transcript.jsonl", delivered_round=round_id, delivered_at=finished_at)

    review_name = f"{stage}-review.json"
    roots = (run, directory.resolve().parent)
    candidates = ((root.parent if root.name == "run" else root) / review_name for root in roots)
    review_path = next((path for path in candidates if path.is_file()), None)
    if review_path is None:
        result["review"] = "missing"
    else:
        review = read_json(review_path)
        if review["case"] != case:
            raise ValueError("The review identifies a different case.")
        result["review"] = assess(delivery, review, rubric)
        result["review_file"] = str(review_path)
    return result


def append_only_history(earlier, later, filename):
    first = earlier / "trajectories" / filename
    next_stage = later / "trajectories" / filename
    if not first.is_file() or not next_stage.is_file():
        return None
    with first.open("rb") as source, next_stage.open("rb") as candidate:
        while chunk := source.read(65536):
            if candidate.read(len(chunk)) != chunk:
                return False
    return True


def audit_investigation(run, case, rubric):
    """Check an explicitly investigation-only round starting at the third delivery."""
    before, after = (run / stage for stage in ("third", "diagnostic"))
    earlier = audit_stage(run, "third", case, rubric)
    later = audit_stage(run, "diagnostic", case, rubric)
    histories = {kind: append_only_history(before, after, f"{kind}.jsonl") for kind in ("session", "workspace")}
    linked = (earlier["state"] == later["state"] == "verified_archive"
              and earlier["workspace"] == later["workspace"]
              and earlier["round_id"] != later["round_id"]
              and all(histories.values()))
    if not linked:
        return {"status": "unverified", "append_only_history": histories}

    baseline, result = (read_json(stage / "delivery.json") for stage in (before, after))
    offset = (before / "trajectories/workspace.jsonl").stat().st_size
    changes = []
    with (after / "trajectories/workspace.jsonl").open("rb") as log:
        log.seek(offset)
        for line in log:
            row = json.loads(line)
            if row["event"] in {"edit", "release", "rollback", "rename", "import"} or (
                row["event"] == "action" and row.get("changed")
            ):
                changes.append({key: row[key] for key in ("event", "time", "action", "revision", "version") if key in row})
    previous_hashes = baseline.get("evidence_hashes") or evidence_hashes(before)
    current_hashes = result.get("evidence_hashes") or evidence_hashes(after)
    conditions = {
        "draft_unchanged": baseline.get("draft") is not None and baseline["draft"] == result.get("draft"),
        "published_version_unchanged": baseline["version"] == result["version"],
        "business_data_unchanged": previous_hashes["data.json"] == current_hashes["data.json"],
        "original_artifacts_unchanged": all(current_hashes.get(path) == digest for path, digest in previous_hashes.items()
                                            if path.startswith("artifacts/")),
        "no_recorded_mutations": not changes,
    }
    return {"status": "met" if all(conditions.values()) else "not_met", "checks": conditions,
            "mutations": changes, "append_only_history": histories, "diagnostic": later}


def audit_case(run, case, rubric):
    stages = {}
    for stage in STAGES:
        try:
            stages[stage] = audit_stage(run, stage, case, rubric)
        except (OSError, ValueError, KeyError, BadZipFile) as error:
            stages[stage] = {"state": "invalid_evidence", "error": str(error)}
    archived = [entry for entry in stages.values() if "workspace" in entry]
    linked = (len(archived) == len(STAGES)
              and len({entry["workspace"] for entry in archived}) == 1
              and all(entry["round_id"] for entry in archived)
              and len({entry["round_id"] for entry in archived}) == len(STAGES))
    succession = {
        later: {kind: append_only_history(run / earlier, run / later, f"{kind}.jsonl")
                for kind in ("session", "workspace")}
        for earlier, later in zip(STAGES, STAGES[1:])
        if "workspace" in stages[earlier] and "workspace" in stages[later]
    }
    preserved = linked and all(value is True for pair in succession.values() for value in pair.values())
    attained = preserved and all(
        entry["state"] == "verified_archive"
        and isinstance(entry["review"], dict)
        and entry["review"]["target"]["status"] == "met"
        for entry in archived
    )
    return {"run": str(run), "linked_deliveries": linked, "append_only_history": succession,
            "target_verified": attained, "stages": stages}


def stage_summary(stage):
    if stage["state"] != "verified_archive":
        return stage["state"].replace("_", " ").capitalize()
    version = f'`{stage["version"][:8]}`'
    review = stage["review"]
    if not isinstance(review, dict):
        return f"{version} · Review missing"
    core = review["core"]
    score = f'{core["passed_weight"]}/{core["applicable_weight"]}'
    pending = f' (+{core["unreviewed_weight"]} unreviewed)' if core["unreviewed_weight"] else ""
    low, high = review["experience_range"]
    experience = ""
    if review["experience"] is not None:
        experience = f' · UX {review["experience"]}'
    elif (low, high) != (0, 100):
        experience = f" · UX {low}–{high}"
    status = review["target"]["status"].replace("_", " ").capitalize()
    return f"{version} · {score}{pending}{experience} · {status}"


def markdown_report(result):
    rows = ["| Case | First shot | Second shot | Third shot |", "| --- | --- | --- | --- |"]
    for case, series in result["cases"].items():
        stages = [stage_summary(series["stages"][stage]) for stage in STAGES]
        rows.append(f"| {case} | " + " | ".join(stages) + " |")
    return "\n".join(rows)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--format", choices=("json", "markdown"), default="json")
    args.add_argument("runs", nargs="+", metavar="CASE=RUN_DIRECTORY")
    parsed = args.parse_args()
    rubric = RUBRIC.read_text()
    known = {name.split("-", 1)[0] for name, *_ in TASK_ROW.findall(rubric)}
    cases = {}
    for item in parsed.runs:
        case, separator, path = item.partition("=")
        if not separator or not path or case not in known or case in cases:
            args.error("Pass one distinct CASE=RUN_DIRECTORY for each case named in the rubric.")
        cases[case] = audit_case(Path(path), case, rubric)
    missing = sorted(known - cases.keys())
    result = {"cases": cases, "missing_cases": missing,
              "all_targets_verified": not missing and all(row["target_verified"] for row in cases.values())}
    print(markdown_report(result) if parsed.format == "markdown" else json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
