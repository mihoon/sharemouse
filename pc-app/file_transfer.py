"""PC -> Android drag-and-drop file detection and chunked streaming transfer."""

from __future__ import annotations

import base64
import ctypes
import mimetypes
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from server import ShareMouseServer

user32 = ctypes.WinDLL("user32", use_last_error=True)

VK_ESCAPE = 0x1B
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
GA_ROOT = 2

CHUNK_SIZE = 48 * 1024  # 48 KB raw -> ~64 KB base64 JSON line


def _get_window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def get_dragged_explorer_files() -> list[Path]:
    """Return selected file paths from the foreground Windows Explorer or Desktop window."""
    try:
        import pythoncom
        import win32com.client
    except Exception:
        return []

    fg = int(user32.GetForegroundWindow())
    if not fg:
        return []
    root_fg = int(user32.GetAncestor(fg, GA_ROOT)) or fg
    cls_name = _get_window_class(root_fg)

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        target_doc = None

        # 1. Check active Explorer windows
        windows = shell.Windows()
        for i in range(windows.Count):
            try:
                win = windows.Item(i)
                if win is None:
                    continue
                hwnd = int(win.HWND)
                if hwnd in (fg, root_fg):
                    target_doc = win.Document
                    break
            except Exception:
                continue

        # 2. Check Desktop (Progman / WorkerW)
        if target_doc is None and cls_name in ("Progman", "WorkerW"):
            try:
                desk = windows.FindWindowSW(0, 0, 8, 0, 1)  # SWC_DESKTOP = 8
                if desk is not None:
                    target_doc = desk.Document
            except Exception:
                pass

        if target_doc is None:
            return []

        items = target_doc.SelectedItems()
        paths: list[Path] = []
        for i in range(items.Count):
            try:
                p = Path(items.Item(i).Path)
                if p.is_file():
                    paths.append(p)
            except Exception:
                continue
        return paths
    except Exception:
        return []
    finally:
        pythoncom.CoUninitialize()


def cancel_explorer_drag() -> None:
    """Cancel an in-progress Explorer drag cleanly so the file is not dropped on the PC."""
    try:
        user32.keybd_event(VK_ESCAPE, 0, 0, 0)
        user32.keybd_event(VK_ESCAPE, 0, KEYEVENTF_KEYUP, 0)
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    except Exception:
        pass


class FileTransferManager:
    """Streams files from PC to Android in the background without blocking mouse/keyboard."""

    def __init__(
        self,
        server: ShareMouseServer,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._server = server
        self._on_log = on_log
        self._lock = threading.Lock()
        self._active = False

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(f"[파일 전송] {msg}")

    def send_files_async(self, paths: list[Path]) -> None:
        valid = [p for p in paths if p.is_file()]
        if not valid:
            self._log("전송할 일반 파일이 없습니다 (폴더는 압축 후 전송해 주세요).")
            return
        if not self._server.is_connected:
            self._log("스마트폰이 연결되어 있지 않아 파일을 전송할 수 없습니다.")
            return

        threading.Thread(
            target=self._send_worker,
            args=(valid,),
            daemon=True,
            name="FileTransferWorker",
        ).start()

    def _send_worker(self, paths: list[Path]) -> None:
        with self._lock:
            if self._active:
                self._log("이미 파일 전송이 진행 중입니다. 완료 후 다시 시도해 주세요.")
                return
            self._active = True

        try:
            for path in paths:
                if not self._server.is_connected:
                    self._log("연결이 끊겨 파일 전송이 중단되었습니다.")
                    break
                self._send_single_file(path)
        finally:
            with self._lock:
                self._active = False

    def _send_single_file(self, path: Path) -> None:
        try:
            size = path.stat().st_size
            mime, _ = mimetypes.guess_type(path.name)
            mime = mime or "application/octet-stream"
            file_id = uuid.uuid4().hex[:8]
            size_mb = size / (1024 * 1024)
            self._log(f"전송 시작: {path.name} ({size_mb:.2f} MB)")

            if not self._server.send(
                {
                    "type": "file_start",
                    "id": file_id,
                    "name": path.name,
                    "size": size,
                    "mime": mime,
                }
            ):
                self._log(f"전송 실패(연결 끊김): {path.name}")
                return

            sent = 0
            with path.open("rb") as f:
                while True:
                    chunk = f.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    if not self._server.send(
                        {
                            "type": "file_chunk",
                            "id": file_id,
                            "data": base64.b64encode(chunk).decode("ascii"),
                        }
                    ):
                        self._log(f"전송 중단: {path.name}")
                        return
                    sent += len(chunk)
                    # Tiny yield so mouse/keyboard events interleave smoothly during large transfers
                    time.sleep(0.001)

            self._server.send({"type": "file_end", "id": file_id, "name": path.name, "size": sent})
            self._log(f"전송 요청 완료: {path.name} (스마트폰 저장 확인 대기 중...)")
        except Exception as exc:
            self._log(f"파일 읽기/전송 오류({path.name}): {exc}")
