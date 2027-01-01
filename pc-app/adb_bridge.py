"""Wireless ADB bridge for optional Zero-Accessibility Native Mouse & Keyboard Mode.

Supports connecting to Android Wireless Debugging (`IP:PORT`) over Wi-Fi Direct
or Wi-Fi LAN and launching `sharemouse-agent.dex` via `app_process`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from protocol import DEFAULT_TCP_PORT

REMOTE_DEX_PATH = "/data/local/tmp/sharemouse-agent.dex"


@dataclass
class AdbState:
    adb_available: bool = False
    adb_path: str = ""
    native_agent_running: bool = False
    status_text: str = "무선 ADB 대기 중 (선택 사항)"


def find_adb_executable() -> str | None:
    """Locate adb.exe from PATH or common Android SDK install directories."""
    in_path = shutil.which("adb")
    if in_path:
        return in_path

    candidates: list[Path] = []
    android_home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if android_home:
        candidates.append(Path(android_home) / "platform-tools" / "adb.exe")

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Android" / "Sdk" / "platform-tools" / "adb.exe")

    candidates.append(Path("C:/Android/platform-tools/adb.exe"))

    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def find_agent_dex() -> Path | None:
    """Locate bundled sharemouse-agent.dex (works in both source and PyInstaller exe)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    for candidate in (
        base / "sharemouse-agent.dex",
        Path(__file__).resolve().parent / "sharemouse-agent.dex",
    ):
        if candidate.is_file():
            return candidate
    return None


class WirelessAdbBridge:
    """Manages optional Wireless ADB connections and launches the native agent."""

    def __init__(
        self,
        port: int = DEFAULT_TCP_PORT,
        on_state_changed: Callable[[AdbState], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._port = port
        self._on_state_changed = on_state_changed
        self._on_log = on_log
        self._agent_procs: dict[str, subprocess.Popen] = {}
        self._state = AdbState()
        self._adb_path: str | None = None

    @property
    def state(self) -> AdbState:
        return self._state

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(f"[무선 ADB] {msg}")

    def _emit(self) -> None:
        if self._on_state_changed:
            self._on_state_changed(
                AdbState(
                    adb_available=self._state.adb_available,
                    adb_path=self._state.adb_path,
                    native_agent_running=self._state.native_agent_running,
                    status_text=self._state.status_text,
                )
            )

    def start(self) -> None:
        adb_path = find_adb_executable()
        if not adb_path:
            self._state.adb_available = False
            self._state.status_text = "ADB 미설치 (안드로이드 앱 모드로 사용 가능)"
            self._emit()
            return

        self._adb_path = adb_path
        self._state.adb_available = True
        self._state.adb_path = adb_path
        self._state.status_text = "무선 디버깅 연결 가능 (선택 사항)"
        self._log(f"ADB 감지됨: {adb_path}")
        self._emit()

    def stop(self) -> None:
        for proc in list(self._agent_procs.values()):
            try:
                proc.terminate()
            except Exception:
                pass
        self._agent_procs.clear()
        self._state.native_agent_running = False

    def _run_adb(self, args: list[str], timeout: float = 6.0) -> tuple[int, str]:
        if not self._adb_path:
            return -1, "adb not found"
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [self._adb_path, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creation_flags,
            )
            return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except Exception as exc:
            return -1, str(exc)

    def launch_native_agent(self, serial: str, target_host: str, transport: str) -> bool:
        """Push sharemouse-agent.dex and start it via app_process."""
        dex = find_agent_dex()
        if not dex:
            self._log("sharemouse-agent.dex 파일을 찾을 수 없습니다.")
            return False

        old = self._agent_procs.pop(serial, None)
        if old and old.poll() is None:
            try:
                old.terminate()
            except Exception:
                pass

        rc, out = self._run_adb(["-s", serial, "push", str(dex), REMOTE_DEX_PATH], timeout=8.0)
        if rc != 0:
            self._log(f"에이전트 전송 실패({serial}): {out.strip()}")
            return False

        self._run_adb(["-s", serial, "shell", "pkill -f com.sharemouse.agent.AgentMain"], timeout=3.0)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        cmd = [
            self._adb_path or "adb",
            "-s",
            serial,
            "shell",
            f"CLASSPATH={REMOTE_DEX_PATH} app_process / com.sharemouse.agent.AgentMain {target_host} {self._port} {transport}",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                creationflags=creation_flags,
            )
            self._agent_procs[serial] = proc
            self._state.native_agent_running = True
            self._state.status_text = f"무선 네이티브 커서 실행 중 ({serial})"
            self._log(f"무선 네이티브 제어 에이전트 실행됨 ({serial} -> {target_host}, {transport})")
            self._emit()
            return True
        except Exception as exc:
            self._log(f"네이티브 에이전트 실행 오류: {exc}")
            return False

    def connect_wireless_adb(self, endpoint: str, pc_host: str, transport: str = "wifidirect") -> None:
        """Connect to a phone's wireless ADB (`IP:PORT`) and launch the native agent."""

        def worker() -> None:
            ep = endpoint.strip()
            if not ep:
                return
            if ":" not in ep:
                self._log("무선 디버깅의 'IP:포트' 형식으로 입력하세요 (예: 192.168.0.15:37123).")
                return
            self._log(f"무선 ADB 연결 시도: {ep}")
            rc, out = self._run_adb(["connect", ep], timeout=6.0)
            if rc == 0 and ("connected" in out.lower() or "already connected" in out.lower()):
                self._log(f"무선 ADB 연결 성공: {ep}")
                self.launch_native_agent(ep, pc_host, transport)
            else:
                self._log(f"무선 ADB 연결 실패({ep}): {out.strip()}")

        threading.Thread(target=worker, daemon=True).start()
