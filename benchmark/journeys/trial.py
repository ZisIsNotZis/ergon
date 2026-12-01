"""Drive a real local Ergon conversation and keep its staged evidence."""
import argparse
import base64
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from ergon.apps import ACTIVE, PREVIOUS

STAGES = ("first", "second", "third")
USAGE_FIELDS = ("prompt_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
                "completion_tokens", "total_tokens")


def bundle_heads(path):
    output = subprocess.check_output(["git", "bundle", "list-heads", str(path)], text=True)
    return {ref: commit for commit, ref in (line.split() for line in output.splitlines())}


def latest_round(trajectory):
    """Read the last started round from complete records in the archived journal."""
    rows = []
    with trajectory.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row["event"] == "start":
                rows = [row]
            elif rows and row.get("round") == rows[0]["round"]:
                rows.append(row)
    return rows


def model_usage(rows):
    responses = [row for row in rows if row["event"] == "model_response"]
    reports = [row["usage"] for row in responses if isinstance(row.get("usage"), dict)]
    totals = {}
    for name in USAGE_FIELDS:
        values = [report[name] for report in reports if type(report.get(name)) is int]
        if values:
            totals[name] = sum(values)
    return {"responses": len(responses), "usage_reports": len(reports),
            "models": sorted({row["model"] for row in responses if row.get("model")}), **totals}


def browser_preview_usage(rows):
    calls = sum(row["event"] == "tool_call" and row.get("name") == "browser_preview" for row in rows)
    outputs = [row["output"] for row in rows
               if row["event"] == "tool_result" and row.get("name") == "browser_preview"
               and isinstance(row.get("output"), dict)]
    completed_steps = [step for output in outputs for step in output.get("steps", [])]
    actions = [step["action"] for step in completed_steps]
    images = {step["image"] for step in completed_steps if step.get("action") == "screenshot" and step.get("image")}
    successful_reads = {row["call_id"] for row in rows if row["event"] == "tool_result" and "call_id" in row
                        and row.get("name") == "read" and isinstance(row.get("output"), dict)
                        and row["output"].get("content") and "error" not in row["output"]}
    read_images = set()
    for row in rows:
        if row["event"] != "tool_call" or row.get("call_id") not in successful_reads:
            continue
        try:
            arguments = json.loads(row["arguments"])
        except (KeyError, ValueError, TypeError):
            continue
        if (isinstance(arguments, dict) and arguments.get("preview_id")
                and isinstance(path := arguments.get("path"), str) and path in images):
            read_images.add(path)
    failures = [output["failed"] for output in outputs if isinstance(output.get("failed"), dict)]
    failure_actions = [failure["action"] for failure in failures if "action" in failure]
    operations = [operation for output in outputs for operation in output.get("operations", [])]
    observed = Counter(operation["name"] for operation in operations)
    result_observations = Counter(operation["name"] for operation in operations if operation.get("result"))
    replays = [output for output in outputs if output.get("replayed")]
    return {"calls": calls, "completed": sum("steps" in output and "failed" not in output for output in outputs),
            "actions": {action: actions.count(action) for action in sorted(set(actions))},
            "failed_actions": {action: failure_actions.count(action) for action in sorted(set(failure_actions))},
            "failure_snapshots": sum(bool(failure.get("snapshot")) for failure in failures),
            "tool_errors": sum("error" in output for output in outputs),
            "distinct_preview_images_read": len(read_images),
            **({"replays": len(replays), "completed_replays": sum("failed" not in output for output in replays)}
               if replays else {}),
            **({"observed_results": dict(sorted(result_observations.items()))} if result_observations else {}),
            **({"observed_operations": dict(sorted(observed.items())),
                "earlier_operations_omitted": sum(output.get("earlier_operations_omitted", 0) for output in outputs)}
               if any("operations" in output for output in outputs) else {})}


def attachments(files):
    return [{"name": path.name, "base64": base64.b64encode(path.read_bytes()).decode()} for path in files]


def disclosed_files(files, outgoing):
    return [{"path": str(path.resolve()), "name": item["name"],
             "sha256": hashlib.sha256(base64.b64decode(item["base64"])).hexdigest()}
            for path, item in zip(files, outgoing)]


def context_revisions(rows):
    changes = []
    for row in rows:
        if row["event"] != "model_request":
            continue
        version = {}
        for key in ("instructions", "tools"):
            if key in row:
                data = json.dumps(row[key], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
                version[key + "_sha256"] = hashlib.sha256(data).hexdigest()
        if "runtime" in row:
            version["runtime"] = row["runtime"]
        if version:
            changes.append({"step": row["step"], **version})
    return changes


def archived_inputs(directory):
    names = json.loads((directory / "inputs.json").read_text())
    records = {}
    for identifier, name in names.items():
        if not identifier.isascii() or not identifier.isdecimal() or not isinstance(name, str):
            raise ValueError("The archived attachment inventory is invalid.")
        with (directory / "inputs" / identifier).open("rb") as source:
            records[identifier] = {"name": name, "sha256": hashlib.file_digest(source, "sha256").hexdigest()}
    return records


def evidence_hashes(directory):
    paths = [directory / name for name in ("app.zip", "app.bundle", "workspace.json", "data.json",
                                          "inputs.json", "transcript.jsonl")]
    for name in ("artifacts", "trajectories"):
        paths.extend((directory / name).rglob("*"))
    records = {}
    for path in sorted(paths):
        if path.is_file():
            with path.open("rb") as source:
                records[path.relative_to(directory).as_posix()] = hashlib.file_digest(source, "sha256").hexdigest()
    return records


class Trial:
    def __init__(self, directory, url, *, paid=False):
        self.directory = directory
        self.paid = paid
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "trial.json"
        self.opener = build_opener(ProxyHandler({}))
        if not self.path.exists():
            self.state = {"url": url.rstrip("/"), "tab": uuid4().hex, "workspace": "", "run": ""}
            self.save()
        else:
            self.state = json.loads(self.path.read_text())
        if self.state["url"] != url.rstrip("/"):
            raise SystemExit("Use the same running Ergon instance for each delivery.")

    def save(self):
        self.path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2))

    def record(self, event, **data):
        with (self.directory / "transcript.jsonl").open("a") as stream:
            stream.write(json.dumps({"event":event,"time":time.time(),**data},ensure_ascii=False)+"\n")

    def request(self, path, payload=None):
        headers = {"X-Ergon-Tab":self.state["tab"]}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.state["url"] + "/api/" + path,
                          None if payload is None else json.dumps(payload).encode(),headers)
        try:
            with self.opener.open(request,timeout=20) as response:
                return json.load(response)
        except HTTPError as exc:
            raise SystemExit(exc.read().decode()) from exc

    def track(self, response):
        self.state["run"] = response["id"]
        self.save()

    def send(self, text, files):
        if self.paid:
            self.request("trial-budget")
        outgoing = attachments(files)
        result = self.request("messages",{"workspace":self.state["workspace"],"tab":self.state["tab"],
                              "prompt":text,"files":outgoing})
        self.track(result)
        disclosed = disclosed_files(files, outgoing)
        self.record("message",text=text,files=[item["path"] for item in disclosed],disclosed=disclosed,**self.state)

    def answer(self, job, text=None, choice=None, files=(), values=None):
        if self.paid:
            self.request("trial-budget")
        if not job.get("pending"):
            raise SystemExit("This delivery isn't waiting for a reply.")
        scope = self.state["workspace"] or "home"
        outgoing = attachments(files)
        body = {"run":self.state["run"],"card":job["pending"],"text":text,"choice":choice,"files":outgoing}
        if values is not None:
            if choice is None or not isinstance(values, dict):
                raise SystemExit("Supply form values as a JSON object with a choice.")
            body["values"] = values
        question = next((card for card in job.get("cards", []) if card["id"] == job["pending"]), None)
        self.track(self.request(f"workspaces/{scope}/answer",body))
        disclosed = disclosed_files(files, outgoing)
        self.record("answer",text=text,choice=choice,values=values,question=question,files=[item["path"] for item in disclosed],
                    disclosed=disclosed,**self.state)

    def job(self):
        if not self.state["run"]:
            raise SystemExit("Send an opening message first.")
        while True:
            scope = self.state["workspace"] or "home"
            job = self.request(f"workspaces/{scope}/job/{self.state['run']}")
            if not self.state["workspace"] and job["status"] == "complete" and job.get("workspace"):
                self.state["workspace"] = job["workspace"]
                self.state["run"] = job.get("workspace_round", self.state["run"]) or ""
                self.save()
                self.record("entered",**self.state)
                if not self.state["run"]:
                    return job
                continue
            return job

    def wait(self, seconds):
        deadline = time.monotonic()+seconds
        while True:
            job = self.job()
            if job["status"] not in {"running","start"} or time.monotonic()>=deadline:
                (self.directory / "latest.json").write_text(json.dumps(job,ensure_ascii=False,indent=2))
                if job["status"] not in {"running","start"}:
                    self.record("observed",status=job["status"],sequence=job.get("sequence"),
                                failure=job.get("failure"),**self.state)
                return job
            time.sleep(1)

    def freeze(self, stage, data_root):
        job = self.job()
        identifier = self.state["workspace"]
        round_id = self.state["run"]
        if job["status"] != "complete" or not identifier:
            raise SystemExit("A workspace delivery must be complete before it can be frozen.")
        target = self.directory / stage
        if target.exists():
            raise SystemExit("This stage is already frozen.")
        preceding = STAGES if stage == "diagnostic" else STAGES[:STAGES.index(stage)]
        for earlier in preceding:
            previous = self.directory / earlier
            delivery = previous / "delivery.json"
            if not delivery.is_file():
                raise SystemExit(f"Freeze {earlier} before {stage}.")
            manifest = json.loads(delivery.read_text())
            previous_round = manifest.get("round_id")
            if previous_round is None:
                previous_round = latest_round(previous / "trajectories" / "session.jsonl")[0]["round"]
            if manifest["workspace"] != identifier or previous_round == round_id:
                raise SystemExit("Use a new completed round in the same workspace for each stage.")

        path = f"workspaces/{identifier}/view"
        result = self.request(path)
        version = result["workspace"].get("active")
        if not version:
            raise SystemExit("No published version was delivered.")
        draft = result["workspace"]["draft"]
        previous = result["workspace"].get("previous") or None
        revision = result["revision"]
        source = data_root / "workspaces" / identifier
        with tempfile.TemporaryDirectory(prefix=".freeze-", dir=self.directory) as folder:
            snapshot = Path(folder) / stage
            snapshot.mkdir()
            subprocess.run(["git", "archive", "--format=zip",
                            "--output=" + str((snapshot / "app.zip").resolve()), version],
                           cwd=source / "app", check=True)
            bundle = (snapshot / "app.bundle").resolve()
            refs = {ACTIVE: version, "HEAD": draft}
            if previous:
                refs[PREVIOUS] = previous
            subprocess.run(["git", "bundle", "create", str(bundle), *refs],
                           cwd=source / "app", check=True)
            heads = bundle_heads(bundle)
            for name in ("workspace.json", "data.json", "inputs.json", "inputs", "artifacts", "trajectories"):
                item = source / name
                if item.is_dir():
                    shutil.copytree(item, snapshot / name)
                elif item.is_file():
                    shutil.copy2(item, snapshot / name)
            session_path = Path("trajectories/session.jsonl")
            rows = latest_round(snapshot / session_path)
            saved_workspace = json.loads((snapshot / "workspace.json").read_text())
            saved_data = json.loads((snapshot / "data.json").read_text())
            current = self.request(path)
            if (not rows or rows[0]["round"] != round_id or rows[-1]["event"] != "complete"
                    or len(rows) != job["sequence"] or latest_round(source / session_path) != rows
                    or saved_workspace["id"] != identifier or saved_data["revision"] != revision
                    or any(heads.get(ref) != commit for ref, commit in refs.items())
                    or any(current["workspace"].get(key) != result["workspace"].get(key)
                           for key in ("active", "draft", "previous")) or current["revision"] != revision):
                raise SystemExit("The round, project version, or data changed during capture. No delivery was saved.")
            manifest = {"stage": stage, "workspace": identifier, "round_id": round_id,
                        "version": version, "draft": draft, "previous": previous, "revision": revision, "job": job,
                        "started_at": rows[0]["time"], "finished_at": rows[-1]["time"],
                        "elapsed_seconds": round(rows[-1]["time"] - rows[0]["time"], 3),
                        "conversation_model_usage": model_usage(rows),
                        "browser_preview_usage": browser_preview_usage(rows),
                        "context_revisions": context_revisions(rows),
                        "attachments": archived_inputs(snapshot)}
            transcript = self.directory / "transcript.jsonl"
            if transcript.is_file():
                shutil.copy2(transcript, snapshot / transcript.name)
            manifest["evidence_hashes"] = evidence_hashes(snapshot)
            (snapshot / "delivery.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            snapshot.rename(target)
        self.record("delivery",stage=stage,version=version,**self.state)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--url", required=True)
    cli.add_argument("--run-dir",type=Path,required=True)
    cli.add_argument("--wait",type=float,default=90)
    actions = cli.add_subparsers(dest="action",required=True)
    send=actions.add_parser("send")
    send.add_argument("text")
    send.add_argument("--file",type=Path,action="append",default=[])
    answer=actions.add_parser("answer")
    response=answer.add_mutually_exclusive_group(required=True)
    response.add_argument("--text")
    response.add_argument("--choice",type=int)
    answer.add_argument("--values",type=json.loads,help="JSON object with values for the chosen card action")
    answer.add_argument("--file",type=Path,action="append",default=[])
    actions.add_parser("status")
    freeze=actions.add_parser("freeze")
    freeze.add_argument("stage",choices=(*STAGES, "diagnostic"))
    freeze.add_argument("--data-root",type=Path,required=True)
    args=cli.parse_args()
    trial=Trial(args.run_dir,args.url,paid=True)
    if args.action=="freeze":
        trial.freeze(args.stage,args.data_root)
        return
    if args.action=="send":
        trial.send(args.text,args.file)
    if args.action=="answer":
        trial.answer(trial.job(),args.text,args.choice,args.file,args.values)
    job=trial.wait(args.wait)
    print(json.dumps({"workspace":trial.state["workspace"],"status":job["status"],"error":job.get("result"),
                      "failure":job.get("failure"),
                      "pending":job.get("pending"),"cards":job.get("cards",[]),
                      "messages":[turn["text"] for turn in job.get("turns",[]) if turn["text"]]},
                     ensure_ascii=False))


if __name__=="__main__":
    main()
