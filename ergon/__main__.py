"""Run the local Ergon host."""
import argparse
from pathlib import Path

from .app_server import serve_apps
from .apps import Workspaces
from .bundles import install
from .engine import configure_paid_trial
from .trial_budget import BUDGET_YUAN


def main():
    parser = argparse.ArgumentParser(prog="ergon")
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve")
    server.add_argument("--data", type=Path, default=Path.home() / ".ergon")
    server.add_argument("--port", type=int, default=8795)
    server.add_argument("--demo", action="store_true", help="Install the bundled synthetic example if missing.")
    server.add_argument("--trial-ledger", type=Path,
                        help=f"Limit paid benchmark requests to off-peak hours and ¥{BUDGET_YUAN}.")
    options = parser.parse_args()
    if options.trial_ledger is not None:
        configure_paid_trial(options.trial_ledger)
    root = options.data / "workspaces"
    if options.demo:
        store = Workspaces(root)
        title = "Material Readiness Demo"
        project = store.match(title)
        if not project:
            example = Path(__file__).parent.parent / "examples" / "material-readiness.ergon"
            project = install(store, example.read_bytes(), ["workspace"], title=title)
        workspace = store.get(project["id"])
        if not (info := workspace.info())["active"]:
            workspace.release(info["draft"])
    serve_apps(root, options.port)


if __name__ == "__main__":
    main()
