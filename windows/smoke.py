"""Exercise the native execution path using disposable Windows workspaces."""
from pathlib import Path
import tempfile

from ergon.apps import Workspaces
from ergon.runtime import run_shell


APP = """
import os
import socket
from pathlib import Path
from ergon_artifacts import write_artifact

def seed():
    return {"count": 0}

def probe(state, args):
    sentinel, port = args["sentinel"], args["port"]
    try:
        Path(sentinel).read_bytes()
        escaped = True
    except PermissionError:
        escaped = False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            online = True
    except OSError:
        online = False
    result = {"escaped": escaped, "online": online, "secret": "DEEPSEEK_API_KEY" in os.environ}
    write_artifact("receipt.txt", b"verified")
    return {"result": result, "state": {"count": state["count"] + 1}}

TOOLS = {"probe": {"description": "Exercise the runner.", "effect": "write",
                   "input_schema": {"type": "object", "properties": {"sentinel": {"type": "string"},
                                    "port": {"type": "integer"}}, "required": ["sentinel", "port"]},
                   "handler": probe}}
"""


def main():
    import os
    import socket
    os.environ["DEEPSEEK_API_KEY"] = "synthetic-test-value"
    with tempfile.TemporaryDirectory(prefix="Ergon Windows smoke ") as folder:
        root = Path(folder)
        sentinel = root / "private.txt"
        sentinel.write_text("outside the workspace")
        workspace = Workspaces(root / "workspaces").create("Windows smoke")
        files = {"app.py": APP.encode(), "site/index.html": b"<!doctype html><title>Ergon smoke</title>"}
        workspace.stage(files, "Create test project")
        first = workspace.release(workspace.info()["draft"])["active"]
        assert workspace.view()["site"]
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            output = workspace.call("probe", {"sentinel": str(sentinel), "port": listener.getsockname()[1]},
                                    version=first, revision=workspace.data()["revision"])
        assert output["result"] == {"escaped": False, "online": False, "secret": False}, output
        assert workspace.data()["state"] == {"count": 1}
        assert output["artifacts"]
        workspace.stage({"site/index.html": b"<!doctype html><title>Next revision</title>"}, "Change the page")
        second = workspace.release(workspace.info()["draft"])["active"]
        assert workspace.rollback(second)["active"] == first
        assert workspace.data()["state"] == {"count": 1}
        workspace.scratch.mkdir(exist_ok=True)
        result, changed, exports = run_shell(files, workspace.root, {},
            'Set-Content -Path proof.txt -Value "native"; Set-Content -Path "$env:ERGON_OUT/report.txt" -Value "saved"',
            15, scratch=workspace.scratch)
        assert result["exit_code"] == 0 and "proof.txt" in changed and "report.txt" in exports, result
    print("Windows sandbox, transaction, artifact, PowerShell and Git rollback passed.")


if __name__ == "__main__":
    main()
