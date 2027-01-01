"""GitHub Releases auto-updater for ShareMouse PC host."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from version import APP_VERSION, GITHUB_REPO

RELEASES_API_TEMPLATE = "https://api.github.com/repos/{repo}/releases/latest"


@dataclass
class ReleaseInfo:
    version: str
    tag_name: str
    notes: str
    exe_url: str
    apk_url: str
    html_url: str


def parse_version(version_str: str) -> tuple[int, ...]:
    """Parse a version tag like 'v1.2.3' or '1.1.0.42' into a comparable integer tuple."""
    cleaned = version_str.strip().lstrip("vV")
    nums = [int(n) for n in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    a = parse_version(latest)
    b = parse_version(current)
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad > b_pad


def check_latest_release(
    repo: str = GITHUB_REPO,
    current_version: str = APP_VERSION,
    timeout: float = 10.0,
) -> ReleaseInfo | None:
    """Query GitHub Releases latest endpoint and return ReleaseInfo if a newer version exists."""
    url = RELEASES_API_TEMPLATE.format(repo=repo)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"ShareMouse-PC/{current_version}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    tag_name = str(data.get("tag_name", "")).strip()
    if not tag_name or not is_newer_version(tag_name, current_version):
        return None

    exe_url = ""
    apk_url = ""
    for asset in data.get("assets", []) or []:
        name = str(asset.get("name", ""))
        dl = str(asset.get("browser_download_url", ""))
        lower = name.lower()
        if lower == "sharemouse.exe" or (not exe_url and lower.endswith(".exe")):
            exe_url = dl
        elif lower == "sharemouse.apk" or (not apk_url and lower.endswith(".apk")):
            apk_url = dl

    return ReleaseInfo(
        version=tag_name.lstrip("vV"),
        tag_name=tag_name,
        notes=str(data.get("body", "") or "").strip(),
        exe_url=exe_url,
        apk_url=apk_url,
        html_url=str(data.get("html_url", "") or f"https://github.com/{repo}/releases/latest"),
    )


def download_file(
    url: str,
    dest: Path,
    on_progress: Callable[[int, int], None] | None = None,
    timeout: float = 60.0,
) -> Path:
    """Download a release asset to dest with optional progress callback (downloaded, total)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"ShareMouse-PC/{APP_VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length", "0") or 0)
        downloaded = 0
        with dest.open("wb") as fp:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fp.write(chunk)
                downloaded += len(chunk)
                if on_progress:
                    on_progress(downloaded, total)
    return dest


def is_frozen_exe() -> bool:
    return bool(getattr(sys, "frozen", False))


def apply_windows_exe_update(downloaded_exe: Path) -> bool:
    """Schedule self-replacement of the running ShareMouse.exe and relaunch it.

    Uses PowerShell -EncodedCommand (UTF-16LE) so Korean/Unicode folder paths
    never suffer from cmd.exe CP949 encoding corruption, waits for both the
    Python child and PyInstaller --onefile parent bootloader to release the exe
    lock, and clears inherited PyInstaller environment variables before relaunch.
    """
    if not is_frozen_exe():
        return False

    import base64

    current_exe = Path(sys.executable).resolve()
    staged_exe = current_exe.with_suffix(".exe.new")
    shutil.copy2(downloaded_exe, staged_exe)
    try:
        downloaded_exe.unlink(missing_ok=True)
    except Exception:
        pass

    pid = os.getpid()
    ppid = os.getppid() if hasattr(os, "getppid") else 0
    log_path = Path(tempfile.gettempdir()) / "sharemouse_update.log"

    def ps_escape(val: str) -> str:
        return val.replace("'", "''")

    ps_script = f"""
$ErrorActionPreference = 'SilentlyContinue'
$src = '{ps_escape(str(staged_exe))}'
$dst = '{ps_escape(str(current_exe))}'
$log = '{ps_escape(str(log_path))}'
$exeName = '{ps_escape(current_exe.stem)}'
$pids = @({pid}, {ppid}) | Where-Object {{ $_ -gt 0 }}

# Wait up to 15s for the current process (and PyInstaller parent with same name) to exit
for ($i = 0; $i -lt 30; $i++) {{
    $alive = $false
    foreach ($p in $pids) {{
        $proc = Get-Process -Id $p -ErrorAction SilentlyContinue
        if ($proc -and ($p -eq {pid} -or $proc.ProcessName -eq $exeName)) {{
            $alive = $true
        }}
    }}
    if (-not $alive) {{ break }}
    Start-Sleep -Milliseconds 500
}}

# Replace ShareMouse.exe with retry (antivirus / bootloader may briefly hold a lock)
$replaced = $false
for ($i = 0; $i -lt 40; $i++) {{
    try {{
        if (Test-Path -LiteralPath $src) {{
            Move-Item -LiteralPath $src -Destination $dst -Force -ErrorAction Stop
            $replaced = $true
            break
        }}
    }} catch {{
        Start-Sleep -Milliseconds 500
    }}
}}

if (-not $replaced) {{
    "Failed to replace $dst from $src at $(Get-Date)" | Out-File -FilePath $log -Encoding utf8
    exit 1
}}

# Clear PyInstaller onefile env vars so the new exe unpacks its own bundle
foreach ($k in @('_MEIPASS2', '_PYI_APPLICATION_HOME_DIR', '_PYI_ARCHIVE_FILE', '_PYI_PARENT_PROCESS_LEVEL', '_PYI_SPLASH_IPC')) {{
    Remove-Item "Env:$k" -ErrorAction SilentlyContinue
}}

Start-Sleep -Milliseconds 300
Start-Process -FilePath $dst -WorkingDirectory (Split-Path -Parent $dst)
"""

    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("_MEIPASS", "_PYI_"))
    }
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-EncodedCommand",
            encoded,
        ],
        env=clean_env,
        creationflags=creation_flags,
        close_fds=True,
    )
    return True


def try_git_pull_update() -> tuple[bool, str]:
    """When running from a git checkout, attempt a fast-forward git pull."""
    repo_root = Path(__file__).resolve().parent.parent
    if not (repo_root / ".git").exists():
        return False, "Git 저장소가 아닙니다."
    try:
        res = subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0:
            return True, (res.stdout.strip() or "최신 코드로 업데이트되었습니다.")
        return False, (res.stderr.strip() or res.stdout.strip() or "git pull 실패")
    except Exception as exc:
        return False, str(exc)
