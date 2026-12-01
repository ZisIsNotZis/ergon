"""Run the local Ergon host."""
import argparse
from pathlib import Path

from .app_server import serve_apps
from .engine import configure_paid_trial
from .trial_budget import BUDGET_YUAN


def main():
    parser = argparse.ArgumentParser(prog="ergon")
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("serve")
    server.add_argument("--data", type=Path, default=Path.home() / ".ergon")
    server.add_argument("--port", type=int, default=8795)
    server.add_argument("--trial-ledger", type=Path,
                        help=f"Limit paid benchmark requests to off-peak hours and ¥{BUDGET_YUAN}.")
    options = parser.parse_args()
    if options.trial_ledger is not None:
        configure_paid_trial(options.trial_ledger)
    serve_apps(options.data / "workspaces", options.port)


if __name__ == "__main__":
    main()
