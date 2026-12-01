# Ergon for Windows

The x64 setup program installs for the current account. Launch Ergon from the Start menu, then choose the bundled Material Readiness Demo. The Windows notification area menu opens Ergon, configures the DeepSeek API key, or stops the local service. Setup and upgrades keep workspaces in `%USERPROFILE%\.ergon`.

The package supplies Python and its libraries, MinGit, the workspace isolation helper, and agent-browser. Browser automation uses the installed Edge or Chrome. Workspaces run in AppContainer processes with no network capabilities. The Windows backend uses PowerShell for workspace shell calls and does not require Windows Sandbox, WSL, Docker, or administrator access.

Build from a committed checkout on the Windows test machine with `windows/build.sh` from WSL. The builder uses the Windows .NET Framework compiler, uv, curl, Git and unzip. WSL is part of this build route only. Build output goes to the ignored `.tmp/windows-release` directory. This build is unsigned unless the distributor provides a signing certificate. The package includes upstream license notices. MinGit source and redistribution information are available from [Git for Windows](https://gitforwindows.org/mingit.html).

Run `python\python.exe -X utf8 windows\smoke.py` from the installed program directory to exercise isolated execution, app state writes, artifacts and Git rollback.

Existing workspaces remain readable when their page supports the local runtime. Older business programs that hardcode Linux mount paths or Bash commands need to be adapted before those particular actions can run on Windows.
