"""Open a frozen benchmark delivery in a separate Ergon data directory."""

import argparse
import json
import re
import shutil
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from ergon.apps import ACTIVE, ID, PREVIOUS, Workspaces

from .trial import archived_inputs, bundle_heads, evidence_hashes, latest_round


def reopen(directory, data_root, source_data=None, *, preserve_session=False):
    directory = directory.resolve()
    delivery = json.loads((directory / "delivery.json").read_text())
    metadata = json.loads((directory / "workspace.json").read_text())
    data = json.loads((directory / "data.json").read_text())
    workspace_id, version = delivery["workspace"], delivery["version"]
    if (not ID.fullmatch(workspace_id) or not re.fullmatch(r"[0-9a-f]{40}", version)
            or metadata["id"] != workspace_id or data["revision"] != delivery.get("revision", data["revision"])):
        raise ValueError("The delivery does not match the archived workspace.")
    inputs = archived_inputs(directory)
    if inputs != delivery.get("attachments", inputs):
        raise ValueError("Attachments differ from the archived evidence.")
    if "evidence_hashes" in delivery and evidence_hashes(directory) != delivery["evidence_hashes"]:
        raise ValueError("Files in the delivery differ from the archived evidence.")

    source, ref = directory / "app.bundle", ACTIVE
    if not source.is_file():
        if source_data is None:
            raise ValueError("This older delivery requires --source-data for the original Git version.")
        source, ref = source_data / "workspaces" / workspace_id / "app", version
    if preserve_session:
        trajectory = directory / "trajectories/session.jsonl"
        if "evidence_hashes" not in delivery or source_data is not None or not trajectory.is_file():
            raise ValueError("Continuing a trial requires the frozen Git bundle and verified trajectory.")
        rows = latest_round(trajectory)
        if not rows or rows[0]["round"] != delivery.get("round_id") or rows[-1]["event"] != "complete":
            raise ValueError("The trajectory must end with the completed delivery round.")
        if draft := delivery.get("draft"):
            refs = bundle_heads(source)
            if refs.get("HEAD") != draft or refs.get(PREVIOUS) != delivery.get("previous"):
                raise ValueError("Recorded project versions differ from the Git bundle.")

    workspaces = (data_root / "workspaces").resolve()
    if workspaces in directory.parents or workspaces in source.resolve().parents or (
            source_data is not None and data_root.resolve() == source_data.resolve()):
        raise ValueError("Use a separate Ergon data directory for independent review.")
    workspaces.mkdir(parents=True, exist_ok=True)
    if preserve_session and (workspaces / workspace_id).exists():
        raise ValueError("The destination already has this workspace ID.")
    with tempfile.TemporaryDirectory(prefix=".review-", dir=workspaces) as folder:
        title = metadata["title"] if preserve_session else f"{metadata['title'][:130]} — {delivery['stage']} review"
        workspace = Workspaces(Path(folder)).create(title, identifier=workspace_id if preserve_session else None)
        workspace.git("fetch", "--no-tags", str(source.resolve()), ref)
        workspace.git("reset", "--hard", "FETCH_HEAD")
        if workspace.info()["draft"] != version:
            raise ValueError("The fetched Git commit does not match the frozen version.")
        with ZipFile(directory / "app.zip") as archive:
            files = {item.filename: archive.read(item) for item in archive.infolist() if not item.is_dir()}
        if files != workspace.snapshot(version):
            raise ValueError("The published source differs from the archived files.")
        workspace.git("update-ref", ACTIVE, version)
        for name in ("data.json", "inputs.json"):
            shutil.copy2(directory / name, workspace.root / name)
        for name in ("inputs", "artifacts"):
            if (directory / name).is_dir():
                shutil.copytree(directory / name, workspace.root / name, dirs_exist_ok=True)
        if preserve_session:
            shutil.copy2(directory / "workspace.json", workspace.root / "workspace.json")
            shutil.copytree(directory / "trajectories", workspace.traces, dirs_exist_ok=True)
            previous = delivery.get("previous")
            if draft := delivery.get("draft"):
                refs = ["HEAD"]
                if previous:
                    refs.append(PREVIOUS)
                workspace.git("fetch", "--no-tags", str(source.resolve()), *refs)
                workspace.git("reset", "--hard", draft)
            else:
                log = workspace.traces / "workspace.jsonl"
                if log.is_file():
                    for line in log.read_text().splitlines():
                        row = json.loads(line)
                        if row["event"] == "release" and row.get("version") == version:
                            previous = row.get("previous")
            if previous and workspace.git("cat-file", "-t", previous, optional=True) == "commit":
                workspace.git("update-ref", PREVIOUS, previous)
        identifier = workspace.root.name
        workspace.root.rename(workspaces / identifier)
    return {"workspace": identifier, "version": version, "revision": data["revision"], "path": f"/#{identifier}"}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("delivery", type=Path, help="Path to the frozen stage directory")
    cli.add_argument("--data", type=Path, required=True, help="Independent Ergon data directory")
    cli.add_argument("--source-data", type=Path, help="Original Ergon data directory for an older archive")
    cli.add_argument("--preserve-session", action="store_true", help="Restore the same ID and conversation for a trial continuation")
    args = cli.parse_args()
    try:
        result = reopen(args.delivery, args.data, args.source_data, preserve_session=args.preserve_session)
    except (OSError, ValueError, KeyError, BadZipFile) as error:
        cli.exit(1, f"{error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
