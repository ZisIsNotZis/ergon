"""Capture a workspace page with a local Chromium installation."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def find_browser():
    browser = os.getenv("ERGON_BROWSER") or next(
        (path for name in ("chromium", "google-chrome", "chrome") if (path := shutil.which(name))), None)
    if not browser and os.name == "nt":
        browser = next((candidate for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")
                        if (value := os.environ.get(variable))
                        for suffix in ("Microsoft/Edge/Application/msedge.exe",
                                       "Google/Chrome/Application/chrome.exe")
                        if (candidate := Path(value) / suffix).is_file()), None)
    if not browser:
        browser = next((path for directory in (Path.home()/".agent-browser", Path.home()/".cache")
                        if directory.is_dir() for path in directory.glob("**/chrome-linux64/chrome")), None)
    return browser


def capture(url, *, scratch=None):
    browser = find_browser()
    if not browser:
        raise ValueError("Install Chromium or set ERGON_BROWSER to its executable to take screenshots.")
    with tempfile.TemporaryDirectory(prefix="ergon-shot-", dir=scratch) as folder:
        root = Path(folder).absolute()
        image = root / "workspace.png"
        args = [str(browser), "--headless", "--no-first-run", "--disable-background-networking",
                "--no-proxy-server", "--disable-dev-shm-usage", "--hide-scrollbars",
                "--window-size=1440,1000", "--virtual-time-budget=5000", f"--user-data-dir={root / 'profile'}",
                f"--screenshot={image}", url]
        env = {"HOME":str(root),"TMPDIR":".","PATH":os.defpath,"LANG":"C.UTF-8"}
        if os.name == "nt":
            env.update({key: os.environ[key] for key in ("SystemRoot", "LOCALAPPDATA", "APPDATA", "USERPROFILE")})
            env.update(TEMP=str(root), TMP=str(root))
        try:
            process = subprocess.run(args,cwd=root,env=env,capture_output=True,timeout=25)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("The browser did not render the workspace in time.") from exc
        if process.returncode or not image.is_file():
            raise ValueError("The local browser could not capture the workspace.")
        return image.read_bytes()
