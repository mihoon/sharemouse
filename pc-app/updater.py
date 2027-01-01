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
    """Schedule self-replacement of the running ShareMouse.exe and relaunch it."""
    if not is_frozen_exe():
        return False

    current_exe = Path(sys.executable).resolve()
    staged_exe = current_exe.with_suffix(".exe.new")
    shutil.copy2(downloaded_exe, staged_exe)
    try:
        downloaded_exe.unlink(missing_ok=True)
    except Exception:
        pass

    pid = os.getpid()
    bat_path = Path(tempfile.gettempdir()) / "sharemouse_self_update.bat"
    bat_content = (
        "@echo off\r\n"
        "setlocal\r\n"
        f"set PID={pid}\r\n"
        f'set "SRC={staged_exe}"\r\n'
        f'set "DST={current_exe}"\r\n'
        ":waitloop\r\n"
        'tasklist /FI "PID eq %PID%" 2>NUL | find /I "%PID%" >NUL\r\n'
        "if not errorlevel 1 (\r\n"
        "    timeout /t 1 /nobreak >NUL\r\n"
        "    goto waitloop\r\n"
        ")\r\n"
        "set RETRIES=0\r\n"
        ":moveloop\r\n"
        'move /Y "%SRC%" "%DST%" >NUL 2>&1\r\n'
        "if errorlevel 1 (\r\n"
        "    set /a RETRIES+=1\r\n"
        "    if %RETRIES% LSS 15 (\r\n"
        "        timeout /t 1 /nobreak >NUL\r\n"
        "        goto moveloop\r\n"
        "    )\r\n"
        "    exit /b 1\r\n"
        ")\r\n"
        'start "" "%DST%"\r\n'
        '(goto) 2>nul & del "%~f0"\r\n'
    )
    bat_path.write_text(bat_content, encoding="utf-8")

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        ["cmd.exe", "/c", str(bat_path)],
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
