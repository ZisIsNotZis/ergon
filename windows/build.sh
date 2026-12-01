#!/usr/bin/env bash
# Build on the Windows development machine through WSL. The generated installer is native.
set -euo pipefail
cd "$(dirname -- "${BASH_SOURCE[0]}")/.."
root=$PWD
output=${1:-"$root/.tmp/windows-release"}
mkdir -p "$output"
output=$(realpath "$output")
local_app=$(powershell.exe -NoProfile -NonInteractive -Command '$env:LOCALAPPDATA' | tr -d '\r')
cache="$(wslpath -u "$local_app")/Temp/ergon-native-build"
mkdir -p "$cache"
stage=$(mktemp -d "$cache/package-XXXXXX")
trap 'python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1])" "$stage"' EXIT
compiler=/mnt/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe

download() {
    local url=$1 checksum=$2 target=$3
    if ! printf '%s  %s\n' "$checksum" "$target" | sha256sum -c - >/dev/null 2>&1; then
        curl -fLsS --retry 2 "$url" -o "$target"
    fi
    printf '%s  %s\n' "$checksum" "$target" | sha256sum -c -
}

download https://www.python.org/ftp/python/3.13.11/python-3.13.11-embed-amd64.zip \
    1ec066fb61ba5e8c73e29e048cd07c26850f74585e3a116005135b31b8004890 "$cache/python.zip"
download https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-64-bit.zip \
    e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28 "$cache/mingit.zip"
download https://github.com/vercel-labs/agent-browser/releases/download/v0.45.0/agent-browser-win32-x64.exe \
    191a4a04bed6fbecc0260eb0fe73f1ab3779a9595bb74e414606b4f57a0ff120 "$cache/agent-browser.exe"

product="$stage/product"
mkdir -p "$product/python" "$product/windows/git"
git archive HEAD ergon web examples .agents LICENSE README.md CHANGELOG.md windows | tar -xf - -C "$product"
unzip -oq "$cache/python.zip" -d "$product/python"
unzip -oq "$cache/mingit.zip" -d "$product/windows/git"
cp "$cache/agent-browser.exe" "$product/windows/"
printf 'python313.zip\n.\n..\n../packages\nimport site\n' > "$product/python/python313._pth"
cp windows/sitecustomize.py "$product/python/"
UV_CACHE_DIR="$root/.tmp/windows-uv-cache" uv pip install --no-deps --link-mode copy --python-version 3.13 \
    --python-platform x86_64-pc-windows-msvc --target "$product/packages" -r windows/requirements.txt
"$compiler" /nologo /platform:x64 "/out:$(wslpath -w "$product/windows/Sandbox.exe")" \
    "$(wslpath -w "$product/windows/Sandbox.cs")"
desktop=(/nologo /platform:x64 /target:winexe /r:System.Windows.Forms.dll /r:System.Drawing.dll \
    /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll)
"$compiler" "${desktop[@]}" "/out:$(wslpath -w "$product/Ergon.exe")" "$(wslpath -w "$product/windows/Desktop.cs")"
python3 - "$product" "$stage/payload" <<'PY'
import shutil
import sys
shutil.make_archive(sys.argv[2], "zip", sys.argv[1])
PY
"$compiler" "${desktop[@]}" /define:INSTALLER "/resource:$(wslpath -w "$stage/payload.zip"),ErgonPayload" \
    "/out:$(wslpath -w "$stage/Ergon-Windows-x64-Setup.exe")" "$(wslpath -w "$product/windows/Desktop.cs")"
cp "$stage/Ergon-Windows-x64-Setup.exe" "$output/"
(cd "$output" && sha256sum Ergon-Windows-x64-Setup.exe > SHA256SUMS)
