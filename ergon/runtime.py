"""Execute project code in a disposable platform sandbox."""
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from .engine import compact_json
from .ergon_artifacts import ARTIFACT, ARTIFACT_NAME
from . import windows_runtime

PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9][A-Za-z0-9_.+!-]*")
PYTHON_REQUIREMENTS = ("For Python packages, save pinned package==version entries in requirements.txt, "
                       "including dependencies of those packages. Ergon supplies the pins before the next command. "
                       "See the project reference for known working sets. A missing import from /packages means "
                       "the package is installed but one of its imports still needs a pin.")
SDK_DIRECTORY = "/workspace-sdk"
SDK_MOUNT = (
    "--ro-bind", str(Path(__file__).with_name("ergon_artifacts.py")),
    f"{SDK_DIRECTORY}/ergon_artifacts.py",
)
MAX_OUTPUT = 8 * 1024 * 1024
MAX_STATE = 64 * 1024 * 1024
SHELL_DISPLAY = 24_000
CPU_SECONDS = 60
RUNNER = """import base64, contextlib, json, os, pathlib, re, runpy, sys, traceback
if sys.platform != 'win32':
    import resource
    cpu_seconds = int(sys.argv[1])
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    resource.setrlimit(resource.RLIMIT_AS, (1024*1024*1024, 1024*1024*1024))
project = pathlib.Path(os.environ.get('ERGON_APP', '/app'))
sys.path[:0] = [sys.argv[2], str(project), os.environ.get('ERGON_PACKAGES', '/packages')]
request = json.load(sys.stdin)
entry = request.pop('entry')
method = request.pop('method')
file_limit = int(sys.argv[3] if method == '_call' else sys.argv[4])
if sys.platform != "win32":
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_limit, file_limit))
collect = request.pop('collect')
artifact_pattern = request.pop('artifact_pattern')
rejection = None
with contextlib.redirect_stdout(sys.stderr):
    module = runpy.run_path(str(project / entry))
    if method == '_tools':
        value = {}
        for name, operation in module.get('TOOLS', {}).items():
            if not callable(operation.get('handler')):
                raise ValueError(f'Missing callable handler for {name}.')
            value[name] = {key: val for key, val in operation.items() if key != 'handler'}
    elif method == '_call':
        name = request.pop('name')
        try:
            value = module['TOOLS'][name]['handler'](**request)
        except ValueError as error:
            rejection = str(error)
            traceback.print_exc()
    elif method == '_check':
        validate = module.get('validate_state')
        value = validate(**request) if validate else True
    elif method == '_seed':
        seed = module.get('seed')
        try:
            value = seed() if seed else {}
        except TypeError as error:
            if error.__traceback__.tb_next is not None:
                raise
            raise TypeError('Define seed() with no required arguments. It returns the initial data.') from error
    else:
        value = module[method](**request)
if rejection is not None:
    print(json.dumps(rejection, ensure_ascii=False))
    sys.exit(2)
if method == '_call' and isinstance(value, dict) and 'state' in value:
    with open(os.environ.get('ERGON_STATE', '/transaction-state.json'), 'w', encoding='utf-8') as state_file:
        json.dump(value.pop('state'), state_file, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
if collect:
    files = {}
    total = 0
    for path in pathlib.Path(os.environ.get('ERGON_OUT', '/out')).iterdir():
        if path.is_symlink() or not path.is_file() or not re.fullmatch(artifact_pattern, path.name):
            raise ValueError('Save each deliverable as a regular file directly under /out with a readable file name.')
        total += path.stat().st_size
        if total > 4 * 1024 * 1024 or len(files) >= 16:
            raise ValueError('A workspace operation can return up to 16 files totaling 4 MiB.')
        files[path.name] = base64.b64encode(path.read_bytes()).decode()
    value = [value, files]
print(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')))
"""

class OperationFailure(ValueError):
    def __init__(self, message, diagnostic):
        super().__init__(message)
        self.diagnostic = diagnostic


def pins(content):
    values = [line.split("#", 1)[0].strip() for line in content.splitlines()]
    values = [value for value in values if value]
    if any(not PIN.fullmatch(value) for value in values):
        raise ValueError("Pin each direct and transitive dependency in requirements.txt as package==version.")
    names = [re.sub(r"[-_.]+", "-", value.split("==")[0]).lower() for value in values]
    if len(set(names)) != len(names):
        raise ValueError("requirements.txt contains duplicate dependencies.")
    return values


def dependencies(cache, values):
    if not values:
        return None
    key = hashlib.sha256(compact_json([sys.version, sorted(values)]).encode()).hexdigest()
    cache.mkdir(exist_ok=True)
    target = cache / key
    if target.is_dir():
        return target
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        staged = Path(folder) / "packages"
        try:
            if importlib.util.find_spec("pip"):
                installer = [sys.executable, "-I", "-m", "pip", "--isolated", "install",
                             "--disable-pip-version-check", "--no-compile"]
            elif uv := shutil.which("uv"):
                installer = [uv, "--no-config", "pip", "install", "--python", sys.executable]
            else:
                raise ValueError("Installing project dependencies requires pip or uv.")
            proc = subprocess.run(
                [*installer, "--only-binary=:all:", "--no-deps", "--index-url", "https://pypi.org/simple",
                 "--target", str(staged), *values], cwd=folder,
                env={"PATH": os.defpath, "HOME": folder, "TMPDIR": folder, "PIP_CONFIG_FILE": os.devnull,
                     **({"SystemRoot": os.environ["SystemRoot"], "TEMP": folder, "TMP": folder}
                        if os.name == "nt" else {})},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=85,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Installing project dependencies failed or timed out.") from exc
        if proc.returncode:
            raise ValueError("Installing project dependencies failed.\n" + proc.stdout.decode(errors="replace"))
        try:
            staged.rename(target)
        except FileExistsError:
            pass
    return target


def artifact_directory(workspace, temporary, preview_artifacts=None, *, copy=False):
    directory = workspace / "artifacts"
    if preview_artifacts is not None:
        combined = temporary / "preview-artifacts"
        combined.mkdir()
        for folder in (preview_artifacts, directory):
            if folder.is_dir():
                for path in folder.iterdir():
                    target = combined / path.name
                    if (ARTIFACT_NAME.fullmatch(path.name) and not path.is_symlink()
                            and path.is_file() and not target.exists()):
                        if copy:
                            shutil.copyfile(path, target)
                        else:
                            os.link(path, target, follow_symlinks=False)
        directory = combined
    if not directory.is_dir():
        directory = temporary / "empty-artifacts"
        directory.mkdir()
    return directory


def artifact_mount(workspace, temporary, preview_artifacts=None):
    return ["--ro-bind", str(artifact_directory(workspace, temporary, preview_artifacts)), "/artifacts"]


def execute(project, workspace_root, inventory, entry, method, arguments, artifacts=None, include_inputs=True,
            *, input_directory=None, preview_artifacts=None):
    requirements = project / "requirements.txt"
    values = pins(requirements.read_text()) if requirements.exists() else []
    packages = dependencies(workspace_root / "packages", values)
    with tempfile.TemporaryDirectory(prefix="run-", dir=project.parent) as folder:
        root = Path(folder)
        (root / "run.py").write_text(RUNNER)
        inputs = (input_directory or workspace_root / "inputs") if include_inputs else root / "empty-inputs"
        if not include_inputs:
            inputs.mkdir()
        (root / "manifest.json").write_text(compact_json(inventory if include_inputs else {}))
        env = None
        launch = subprocess.run
        if sys.platform == "win32":
            state_dir = root / "state"
            state_dir.mkdir()
            state_file = state_dir / "transaction-state.json"
            inputs_copy = root / "inputs"
            shutil.copytree(inputs, inputs_copy)
            artifact_copy = root / "artifacts"
            shutil.copytree(artifact_directory(workspace_root, root, preview_artifacts, copy=True), artifact_copy)
            output, temporary = root / "out", root / "tmp"
            output.mkdir()
            temporary.mkdir()
            sdk = root / "sdk"
            sdk.mkdir()
            shutil.copyfile(Path(__file__).with_name("ergon_artifacts.py"), sdk / "ergon_artifacts.py")
            arguments_cli = ["-I", "-X", "utf8", root / "run.py", CPU_SECONDS, sdk, MAX_STATE, MAX_OUTPUT]
            command = windows_runtime.command(root, project, sys.executable, arguments_cli,
                                              reads=(project, packages), writes=(state_dir, output, temporary),
                                              timeout=75)
            env = windows_runtime.environment(root, project, inputs_copy, root / "manifest.json", artifact_copy, output)
            env.update(ERGON_STATE=str(state_file), ERGON_PACKAGES=str(packages or sdk))
            launch = windows_runtime.run
        else:
            command = [
                "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
                "--ro-bind-try", "/lib64", "/lib64", "--ro-bind", str(project), "/app",
                "--ro-bind", str(root / "run.py"), "/run.py", "--size", "67108864", "--tmpfs", "/tmp", "--dev", "/dev",
                "--ro-bind", str(inputs), "/inputs",
                "--ro-bind", str(root / "manifest.json"), "/input-manifest.json",
                "--ro-bind-try", "/etc/localtime", "/etc/localtime",
                "--setenv", "HOME", "/tmp", "--setenv", "MPLCONFIGDIR", "/tmp",
                "--setenv", "MPLBACKEND", "Agg", "--setenv", "OPENBLAS_NUM_THREADS", "1",
            ]
            if timezone := os.environ.get("TZ"):
                command.extend(["--setenv", "TZ", timezone])
            if packages:
                command.extend(["--ro-bind", str(packages), "/packages"])
            command.extend(SDK_MOUNT)
            command.extend(artifact_mount(workspace_root, root, preview_artifacts))
            if artifacts is not None:
                command.extend(["--size", "16777216", "--tmpfs", "/out"])
            state_file = root / "transaction-state.json"
            if method == "_call":
                state_file.touch()
                command.extend(["--bind", str(state_file), "/transaction-state.json"])
            python = Path(sys._base_executable).resolve()
            prefix = Path(sys.base_prefix).resolve()
            if not python.is_relative_to("/usr"):
                command.extend(["--ro-bind", str(prefix), str(prefix)])
            command.extend(["--chdir", "/app", str(python), "-I", "/run.py", str(CPU_SECONDS), SDK_DIRECTORY,
                            str(MAX_STATE), str(MAX_OUTPUT)])
        with tempfile.TemporaryFile(dir=root) as log, tempfile.TemporaryFile(dir=root) as errors:
            try:
                proc = launch(command, env=env, input=compact_json(dict(entry=entry, method=method, collect=artifacts is not None,
                                                                                     artifact_pattern=ARTIFACT.pattern, **arguments)).encode(),
                                      stdout=log, stderr=errors, timeout=80)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("The workspace operation took too long to finish.") from exc
            except OSError as exc:
                raise ValueError("The workspace operation could not start in the sandbox.") from exc
            if proc.returncode:
                if sys.platform == "win32" and proc.returncode == 124:
                    raise ValueError("The workspace operation took too long to finish.")
                if hasattr(signal, "SIGXCPU") and proc.returncode in {-signal.SIGXCPU, 128 + signal.SIGXCPU}:
                    raise ValueError(f"The workspace operation exceeded its {CPU_SECONDS}-second CPU limit.")
                errors.seek(0)
                diagnostic = errors.read(MAX_OUTPUT).decode(errors="replace")
                if method == "_call":
                    message = "The workspace operation failed."
                    if proc.returncode == 2:
                        log.seek(0)
                        try:
                            rejection = json.loads(log.read(MAX_OUTPUT))
                        except ValueError:
                            rejection = None
                        if isinstance(rejection, str) and rejection:
                            message = rejection
                    raise OperationFailure(message, diagnostic)
                raise ValueError(diagnostic or "The workspace operation failed.")
            log.seek(0)
            result = log.read(MAX_OUTPUT + 1)
        if len(result) > MAX_OUTPUT:
            raise ValueError("The result is too large. Use pagination, a summary, or an output file.")
        try:
            value = json.loads(result)
            if state_file.is_file() and state_file.stat().st_size:
                if state_file.stat().st_size > MAX_STATE:
                    raise ValueError("The workspace state exceeds its size limit.")
                with state_file.open(encoding="utf-8") as saved:
                    operation = value if artifacts is None else value[0]
                    operation["state"] = json.load(saved)
        except ValueError as exc:
            raise ValueError("The project entry point must return JSON.") from exc
        if artifacts is None:
            return value
        result, exports = value
        return result, {name: base64.b64decode(content) for name, content in exports.items()}


def run_shell(files, workspace, inventory, command, timeout, *, scratch, shared_scratch=None):
    """Run a command against a disposable copy, returning files for a host commit."""
    if sys.platform not in {"linux", "win32"}:
        raise ValueError("A Linux or Windows workspace sandbox is required.")
    if not command.strip() or not 1 <= timeout <= 300:
        raise ValueError("Enter a command and a timeout between 1 and 300 seconds.")
    with tempfile.TemporaryDirectory(prefix="shell-", dir=scratch) as folder:
        root = Path(folder)
        project, output = root / "app", root / "out"
        project.mkdir()
        output.mkdir()
        for name, content in files.items():
            path = project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        manifest = root / "input-manifest.json"
        manifest.write_text(compact_json(inventory))
        env = None
        launch = subprocess.run
        if sys.platform == "win32":
            temporary, inputs, artifacts = root / "tmp", root / "inputs", root / "artifacts"
            temporary.mkdir()
            shutil.copytree(workspace / "inputs", inputs)
            shutil.copytree(artifact_directory(workspace, root), artifacts)
            sdk = root / "sdk"
            sdk.mkdir()
            shutil.copyfile(Path(__file__).with_name("ergon_artifacts.py"), sdk / "ergon_artifacts.py")
            packages = dependencies(workspace / "packages", pins(files["requirements.txt"].decode())) if "requirements.txt" in files else None
            writes = [project, output, temporary]
            if shared_scratch:
                writes.append(shared_scratch)
            script = ("$ErrorActionPreference = 'Stop'\n"
                      "$ProgressPreference = 'SilentlyContinue'\n"
                      "New-PSDrive -Name Workspace -PSProvider FileSystem -Root $env:ERGON_APP | Out-Null\n"
                      "Set-Location Workspace:/\n" + command)
            encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
            args = windows_runtime.command(root, project, windows_runtime.powershell(),
                ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                reads=(packages,), writes=writes, timeout=timeout)
            env = windows_runtime.environment(root, project, inputs, manifest, artifacts, output, shared_scratch)
            env["ERGON_PYTHONPATH"] = os.pathsep.join(map(str, (sdk, packages))) if packages else str(sdk)
            launch = windows_runtime.run
        else:
            args = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                    "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
                    "--symlink", "/usr/bin", "/bin", "--dev", "/dev", "--size", "67108864", "--tmpfs", "/tmp",
                    "--bind", str(project), "/app", "--bind", str(output), "/out",
                    "--ro-bind", str(workspace / "inputs"), "/inputs", "--ro-bind", str(manifest), "/input-manifest.json",
                    "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/tools:/usr/bin",
                    "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--chdir", "/app"]
            args.extend(SDK_MOUNT)
            args.extend(artifact_mount(workspace, root))
            if shared_scratch is not None:
                args.extend(["--bind", str(shared_scratch), "/scratch"])
            for name in ("node", "rg"):
                executable = shutil.which(name)
                if executable and not Path(executable).resolve().is_relative_to("/usr"):
                    args.extend(["--ro-bind", str(Path(executable).resolve()), f"/tools/{name}"])
            python = Path(sys._base_executable).resolve()
            prefix = Path(sys.base_prefix).resolve()
            if not python.is_relative_to("/usr"):
                args.extend(["--ro-bind",str(prefix),str(prefix)])
            for name in ("python","python3"):
                args.extend(["--symlink",str(python),f"/tools/{name}"])
            python_path = SDK_DIRECTORY
            if "requirements.txt" in files:
                installed = dependencies(workspace / "packages", pins(files["requirements.txt"].decode()))
                if installed:
                    args.extend(["--ro-bind", str(installed), "/packages"])
                    python_path += ":/packages"
            args.extend(["--setenv", "PYTHONPATH", python_path])
            args.extend(["/usr/bin/bash", "-c", 'ulimit -f 24576; ulimit -v 3145728; exec bash -c "$1"',
                         "ergon-shell", command])
        with tempfile.TemporaryFile(dir=root) as stdout, tempfile.TemporaryFile(dir=root) as stderr:
            timed_out = False
            try:
                process = launch(args, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, timeout=timeout + (5 if env else 0))
                timed_out = env is not None and process.returncode == 124
                code = None if timed_out else process.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                code = None
            stdout.seek(0)
            stderr.seek(0)
            logs = {"stdout":stdout.read(MAX_OUTPUT).decode(errors="replace"),
                    "stderr":stderr.read(MAX_OUTPUT).decode(errors="replace")}
        result = {"exit_code": code, "timed_out":timed_out, **{key:val[:SHELL_DISPLAY] for key,val in logs.items()}}
        if any("ModuleNotFoundError: No module named " in log for log in logs.values()):
            result["dependency_hint"] = PYTHON_REQUIREMENTS
        exports = collect_files(output, max_count=20)
        if any(len(text) > SHELL_DISPLAY for text in logs.values()):
            exports["shell-output.json"] = compact_json(logs).encode()
        return result, collect_files(project) if not timed_out else files, exports


def collect_files(directory, max_count=500):
    files = {}
    size = 0
    for folder, directories, names in os.walk(directory):
        directories[:] = [name for name in directories if name not in {"__pycache__", "node_modules", ".pytest_cache"}]
        for name in [*directories, *names]:
            path = Path(folder) / name
            mode = path.lstat().st_mode
            if (path.is_symlink() or name.casefold() == ".git"
                    or (os.name == "nt" and path.is_junction())):
                raise ValueError("Symbolic links and nested Git metadata are not workspace files.")
            if name in directories:
                continue
            if not stat.S_ISREG(mode) or (os.name == "nt" and path.stat().st_nlink != 1):
                raise ValueError("Only regular files can be saved from a command.")
            size += path.stat().st_size
            if len(files) >= max_count or size > 24 * 1024 * 1024:
                raise ValueError("The command produced too many workspace files or exceeded 24 MB.")
            files[path.relative_to(directory).as_posix()] = path.read_bytes()
    return files
