"""Repeat a frozen delivery with the same opening material and prior workbench actions."""

import argparse
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from ergon.apps import Workspaces

from .audit import append_only_history
from .reopen import reopen
from .trial import STAGES, Trial, archived_inputs, evidence_hashes, latest_round


def opening_intake(reference, delivery, inputs):
    if evidence_hashes(reference) != delivery.get("evidence_hashes") or inputs != delivery.get("attachments"):
        raise ValueError("The first delivery differs from its recorded evidence.")
    with (reference / "transcript.jsonl").open() as transcript:
        first = json.loads(next(transcript, "{}"))
    if first.get("event") != "message" or first.get("workspace") != "" or not isinstance(first.get("text"), str):
        raise ValueError("The first delivery must have started with a message in the workspace list.")
    disclosed = first.get("disclosed")
    if not isinstance(disclosed, list):
        raise ValueError("The first delivery lacks its original attachment fingerprints.")
    identifiers = {(row["name"], row["sha256"]): key for key, row in inputs.items()}
    try:
        input_ids = [identifiers[item["name"], item["sha256"]] for item in disclosed]
    except KeyError as exc:
        raise ValueError("An opening attachment is missing from the archived inputs.") from exc
    return {"prompt": first["text"], "input_ids": input_ids}


def follow_up(reference):
    stage = json.loads((reference / "delivery.json").read_text())
    name = stage["stage"]
    if name not in (*STAGES[1:], "diagnostic"):
        raise ValueError("Choose a frozen second, third, or diagnostic delivery.")
    if evidence_hashes(reference) != stage.get("evidence_hashes"):
        raise ValueError("The follow-up archive differs from its recorded evidence.")
    rows = latest_round(reference / "trajectories/session.jsonl")
    if not rows or rows[0]["round"] != stage["round_id"] or rows[-1]["event"] != "complete":
        raise ValueError("The archive does not contain its completed follow-up.")
    start = rows[0]
    if start.get("annotations"):
        raise ValueError("This follow-up used page annotations. Reproduce those in the browser.")

    stages = STAGES if name == "diagnostic" else STAGES[:STAGES.index(name)]
    previous = reference.parent / stages[-1]
    previous_delivery = json.loads((previous / "delivery.json").read_text())
    if (previous_delivery["workspace"] != stage["workspace"] or previous_delivery["stage"] != stages[-1]
            or not append_only_history(previous, reference, "session.jsonl")):
        raise ValueError("The previous conversation must belong to the same workspace and precede the follow-up.")
    old_log = (previous / "trajectories/workspace.jsonl").read_bytes()
    log = (reference / "trajectories/workspace.jsonl").read_bytes()
    if not log.startswith(old_log):
        raise ValueError("The previous workspace history must be a prefix of the follow-up.")
    actions = []
    for line in log[len(old_log):].splitlines():
        row = json.loads(line)
        if row["time"] > start["time"]:
            break
        if row["event"] != "action" or row.get("source") != "workbench" or row.get("teaching"):
            raise ValueError("Reproduce the intervening workspace events explicitly.")
        actions.append(row)
    return name, stages, start, actions


def rebind_ids(value, identifiers):
    if isinstance(value, str):
        return identifiers.get(value, value)
    if isinstance(value, list):
        return [rebind_ids(item, identifiers) for item in value]
    if isinstance(value, dict):
        return {key: rebind_ids(item, identifiers) for key, item in value.items()}
    return value


def replay_actions(workspace, actions, references):
    values = {}
    receipts = []
    for index, row in enumerate(actions, 1):
        original = row["payload"]
        arguments = rebind_ids(original, values)
        receipt = workspace.call(row["action"], arguments, source="workbench")
        if receipt["revision"] != row["revision"]:
            raise ValueError(f"The recorded {row['action']} action did not reproduce its data revision.")
        event = {"operation": row["action"], "arguments": arguments, "receipt": receipt}
        if arguments != original:
            event["archived_arguments"] = original
        for old, binding in references.items():
            if binding["after"] != index:
                continue
            value = workspace.data()
            try:
                for key in binding["path"]:
                    value = value[key]
            except (KeyError, TypeError, IndexError) as exc:
                raise ValueError(f"Cannot resolve reference {old} after action {index}.") from exc
            if not isinstance(value, str) or not value:
                raise ValueError(f"Reference {old} did not resolve to a record ID.")
            values[old] = value
            event.setdefault("references", {})[old] = value
        receipts.append(event)
    return receipts


def send_message(client, reference, data_root, start, inputs):
    with TemporaryDirectory(prefix=".attachments-", dir=data_root.resolve()) as folder:
        files = []
        for identifier in start.get("input_ids", []):
            filename = inputs[identifier]["name"]
            if Path(filename).name != filename or filename in ("", ".", ".."):
                raise ValueError("The archive contains an invalid attachment name.")
            material = Path(folder) / identifier / filename
            material.parent.mkdir(exist_ok=True)
            shutil.copyfile(reference / "inputs" / identifier, material)
            files.append(material)
        client.send(start["prompt"], files)


def rerun(reference, data_root, directory, url, *, wait=90, references=None):
    address = urlsplit(url)
    if (address.scheme != "http" or not address.port or address.netloc != f"127.0.0.1:{address.port}"
            or address.path not in ("", "/") or address.query or address.fragment):
        raise ValueError("Use the address of your isolated local Ergon server.")
    reference = reference.absolute()
    directory = directory.absolute()
    if directory.exists():
        raise ValueError("Use a new evidence directory for the repeated trial.")
    names = archived_inputs(reference)
    delivery = json.loads((reference / "delivery.json").read_text())
    if delivery["stage"] == "first":
        if references is not None:
            raise ValueError("A first delivery has no prior workbench actions to bind.")
        start = opening_intake(reference, delivery, names)
        if not data_root.is_dir() or Workspaces(data_root / "workspaces").list():
            raise ValueError("Use a running Ergon instance with an empty data directory.")
        client = Trial(directory, url, paid=True)
        if client.request("workspaces"):
            raise ValueError("The local server already has workspaces.")
        send_message(client, reference, data_root, start, names)
        job = client.wait(wait)
        if job["status"] == "complete":
            client.freeze("first", data_root)
        return {"workspace": client.state["workspace"], "stage": "first", "status": job["status"],
                "run": client.state["run"], "role_actions": 0}

    name, stages, start, actions = follow_up(reference)
    references = {} if references is None else references
    if not isinstance(references, dict) or any(
        not isinstance(old, str) or not old or old in start["prompt"]
        or not isinstance(binding, dict) or binding.keys() != {"after", "path"}
        or type(binding["after"]) is not int or not 1 <= binding["after"] < len(actions)
        or not isinstance(binding["path"], list) or not binding["path"]
        or any(not isinstance(key, str) and not (type(key) is int and key >= 0) for key in binding["path"])
        for old, binding in references.items()
    ):
        raise ValueError("Map an archived ID outside the opening message to an earlier action and a state path.")
    previous = reference.parent / stages[-1]
    restored = reopen(previous, data_root, preserve_session=True)
    workspace = Workspaces(data_root / "workspaces").get(restored["workspace"])
    client = Trial(directory, url, paid=True)
    client.state["workspace"] = restored["workspace"]
    client.save()
    info = client.request(f"workspaces/{restored['workspace']}/view")
    if info["workspace"].get("active") != restored["version"] or info["revision"] != restored["revision"]:
        raise ValueError("The local server is using a different workspace copy.")
    for stage in stages:
        (directory / stage).symlink_to((reference.parent / stage).resolve(), target_is_directory=True)
    shutil.copyfile(previous / "transcript.jsonl", directory / "transcript.jsonl")
    receipts = replay_actions(workspace, actions, references)
    (directory / "role-receipts.json").write_text(json.dumps(receipts, ensure_ascii=False, indent=2) + "\n")
    if references:
        (directory / "reference-bindings.json").write_text(json.dumps(references, ensure_ascii=False, indent=2) + "\n")

    send_message(client, reference, data_root, start, names)
    job = client.wait(wait)
    if job["status"] == "complete":
        client.freeze(name, data_root)
    return {"workspace": restored["workspace"], "stage": name, "status": job["status"],
            "run": client.state["run"], "role_actions": len(receipts)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("reference", type=Path)
    cli.add_argument("--data", type=Path, required=True)
    cli.add_argument("--run-dir", type=Path, required=True)
    cli.add_argument("--url", required=True)
    cli.add_argument("--wait", type=float, default=90)
    cli.add_argument("--references", type=Path, help="JSON bindings for record IDs regenerated by replayed actions")
    args = cli.parse_args()
    try:
        references = json.loads(args.references.read_text()) if args.references is not None else None
        result = rerun(args.reference, args.data, args.run_dir, args.url, wait=args.wait, references=references)
    except (KeyError, OSError, ValueError) as error:
        cli.error(str(error))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
