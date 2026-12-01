"""Launch workspace subprocesses through the bundled Windows AppContainer helper."""
import os
import subprocess
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent


def executable(name):
    return PACKAGE / "windows" / name


def git_command():
    return str(executable("git/cmd/git.exe")) if sys.platform == "win32" else "git"


def powershell():
    return str(Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe")


def command(root, project, program, arguments, *, reads=(), writes=(), timeout):
    python = Path(sys.executable).resolve()
    return [
        str(executable("Sandbox.exe")), str(timeout), str(project),
        "-" + str(python.parent), "-" + str(root),
        *("-" + str(path) for path in reads if path is not None),
        *("+" + str(path) for path in writes),
        "--", str(program), *map(str, arguments),
    ]


def environment(root, project, inputs, manifest, artifacts, output, scratch=None):
    system = os.environ["SystemRoot"]
    return {
        "SystemRoot": system,
        "LOCALAPPDATA": os.environ["LOCALAPPDATA"],
        "APPDATA": os.environ["APPDATA"],
        "USERPROFILE": os.environ["USERPROFILE"],
        "WINDIR": system,
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), str(Path(system) / "System32")]),
        "TEMP": str(root / "tmp"),
        "TMP": str(root / "tmp"),
        "HOME": str(root / "tmp"),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(root / "tmp"),
        "OPENBLAS_NUM_THREADS": "1",
        "ERGON_APP": str(project),
        "ERGON_INPUTS": str(inputs),
        "ERGON_INPUT_MANIFEST": str(manifest),
        "ERGON_ARTIFACTS": str(artifacts),
        "ERGON_OUT": str(output),
        "ERGON_SCRATCH": str(scratch or root / "tmp"),
    }


def run(args, **options):
    return subprocess.run(args, creationflags=subprocess.CREATE_NO_WINDOW, **options)
