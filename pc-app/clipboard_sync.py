"""Bidirectional clipboard synchronization (text, images, and files) for ShareMouse PC host."""

from __future__ import annotations

import base64
import datetime
import hashlib
import mimetypes
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PyQt6.QtCore import QBuffer, QIODevice, QMimeData, QObject, QTimer, QUrl
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from server import ShareMouseServer

CLIP_CHUNK_SIZE = 48 * 1024  # 48 KB raw -> ~64 KB base64 JSON line
MAX_AUTO_FILE_BYTES = 50 * 1024 * 1024  # 50 MB cap for automatic file clipboard sync
MAX_RETAINED_BATCHES = 20


def sanitize_filename(raw_name: str, fallback: str = "clipboard_file") -> str:
    """Return a safe single-segment filename without path traversal characters."""
    name = raw_name.replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch not in '<>:"|?*\0')
    if not name or name in (".", ".."):
        return fallback
    return name


def hash_text(text: str) -> str:
    return "text:" + hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:24]


def hash_bytes(prefix: str, data: bytes) -> str:
    return f"{prefix}:" + hashlib.sha256(data).hexdigest()[:24]


def hash_files(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in paths:
        try:
            st = p.stat()
            h.update(f"{p.name}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8", errors="replace"))
        except OSError:
            h.update(f"{p.name}|0|0\n".encode("utf-8", errors="replace"))
    return "files:" + h.hexdigest()[:24]


@dataclass
class _IncomingClipTransfer:
    transfer_id: str
    batch_id: str
    kind: str  # "image" | "file"
    name: str
    mime: str
    expected_size: int
    clip_hash: str
    index: int
    total: int
    path: Path
    fp: Any
    bytes_written: int = 0


@dataclass
class _IncomingClipBatch:
    batch_id: str
    kind: str
    total: int
    clip_hash: str
    completed_paths: dict[int, Path] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)


class ClipboardSyncManager(QObject):
    """Automatically syncs Windows clipboard (text, images, files) <-> Android."""

    def __init__(
        self,
        server: ShareMouseServer,
        on_log: Callable[[str], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._server = server
        self._on_log = on_log

        self._auto_sync_enabled = True
        self._last_sent_hash = ""
        self._last_remote_hash = ""
        self._ignore_local_until = 0.0

        self._send_lock = threading.Lock()
        self._sending_binary = False

        self._temp_root = Path(tempfile.gettempdir()) / "ShareMouseClipboard"
        self._temp_root.mkdir(parents=True, exist_ok=True)
        self._active_transfers: dict[str, _IncomingClipTransfer] = {}
        self._batches: dict[str, _IncomingClipBatch] = {}

        # Debounce Windows dataChanged bursts (apps often update multiple MIME formats sequentially)
        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(160)
        self._debounce_timer.timeout.connect(self._on_local_clipboard_debounced)

        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.dataChanged.connect(self._on_local_clipboard_changed)

    @property
    def auto_sync_enabled(self) -> bool:
        return self._auto_sync_enabled

    def set_auto_sync_enabled(self, enabled: bool) -> None:
        self._auto_sync_enabled = bool(enabled)

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(f"[클립보드] {msg}")

    def _on_local_clipboard_changed(self) -> None:
        if not self._auto_sync_enabled or not self._server.is_connected:
            return
        if time.monotonic() < self._ignore_local_until:
            return
        self._debounce_timer.start()

    def _on_local_clipboard_debounced(self) -> None:
        if not self._auto_sync_enabled or not self._server.is_connected:
            return
        if time.monotonic() < self._ignore_local_until:
            return
        self.sync_local_to_phone(force=False, allow_large_files=False)

    def sync_local_to_phone(self, force: bool = False, allow_large_files: bool = False) -> bool:
        """Inspect current Windows clipboard (files, image, or text) and send to Android."""
        if not self._server.is_connected:
            if force:
                self._log("스마트폰이 연결되어 있지 않아 클립보드를 전송할 수 없습니다.")
            return False

        clipboard = QApplication.clipboard()
        if clipboard is None:
            return False
        mime = clipboard.mimeData()
        if mime is None:
            return False

        # 1. Copied files (Windows Explorer Ctrl+C -> CF_HDROP / text/uri-list)
        if mime.hasUrls():
            file_paths: list[Path] = []
            for url in mime.urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_file():
                        file_paths.append(p)
            if file_paths:
                # Do NOT auto-send every Explorer Ctrl+C file copy; files are sent explicitly
                # via the Explorer right-click menu ("ShareMouse — 폰으로 전송"), drag-and-drop,
                # or the manual clipboard send button.
                if not force:
                    return False

                digest = hash_files(file_paths)
                total_bytes = sum(p.stat().st_size for p in file_paths)
                if not allow_large_files and total_bytes > MAX_AUTO_FILE_BYTES:
                    mb = total_bytes / (1024 * 1024)
                    self._log(
                        f"복사된 파일({len(file_paths)}개, {mb:.1f} MB)이 자동 동기화 한도(50 MB)를 초과합니다. "
                        "'클립보드 폰으로 전송' 버튼 또는 우클릭 메뉴로 전송하세요."
                    )
                    self._last_sent_hash = digest
                    return False

                self._last_sent_hash = digest
                self._send_files_async(file_paths, digest)
                return True

        # 2. Copied image (Win+Shift+S screenshot, browser Copy Image, Paint, etc.)
        if mime.hasImage():
            qimg = clipboard.image()
            if not qimg.isNull():
                buf = QBuffer()
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                ok = qimg.save(buf, "PNG")
                png_bytes = bytes(buf.data()) if ok else b""
                buf.close()
                if png_bytes:
                    digest = hash_bytes("img", png_bytes)
                    if not force and digest in (self._last_sent_hash, self._last_remote_hash):
                        return False
                    self._last_sent_hash = digest
                    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                    self._send_image_bytes_async(png_bytes, f"clipboard_{ts}.png", digest)
                    return True

        # 3. Copied plain text
        if mime.hasText():
            text = mime.text()
            if text:
                digest = hash_text(text)
                if not force and digest in (self._last_sent_hash, self._last_remote_hash):
                    return False
                if self._server.send({"type": "clipboard", "kind": "text", "text": text, "hash": digest}):
                    self._last_sent_hash = digest
                    self._log(f"PC → 스마트폰 텍스트 전송 ({len(text)}자)")
                    return True
                return False

        if force:
            self._log("PC 클립보드가 비어 있습니다.")
        return False

    def send_files_explicit(self, paths: list[Path]) -> bool:
        """Explicitly send selected files (e.g. from Explorer right-click menu) to phone clipboard & Downloads."""
        valid = [p for p in paths if p.is_file()]
        if not valid:
            self._log("전송할 일반 파일이 없습니다 (폴더는 압축 후 전송해 주세요).")
            return False
        if not self._server.is_connected:
            self._log("스마트폰이 연결되어 있지 않아 파일을 전송할 수 없습니다.")
            return False
        digest = hash_files(valid)
        self._last_sent_hash = digest
        self._send_files_async(valid, digest)
        return True

    def _is_in_temp_root(self, p: Path) -> bool:
        try:
            p.resolve().relative_to(self._temp_root.resolve())
            return True
        except Exception:
            return False

    def _send_image_bytes_async(self, png_bytes: bytes, name: str, digest: str) -> None:
        threading.Thread(
            target=self._send_binary_items_worker,
            args=([("image", name, "image/png", png_bytes, None)], digest),
            daemon=True,
            name="ClipSendImage",
        ).start()

    def _send_files_async(self, paths: list[Path], digest: str) -> None:
        items: list[tuple[str, str, str, bytes | None, Path | None]] = []
        for p in paths:
            mime_type, _ = mimetypes.guess_type(p.name)
            items.append(("file", p.name, mime_type or "application/octet-stream", None, p))
        threading.Thread(
            target=self._send_binary_items_worker,
            args=(items, digest),
            daemon=True,
            name="ClipSendFiles",
        ).start()

    def _send_binary_items_worker(
        self,
        items: list[tuple[str, str, str, bytes | None, Path | None]],
        digest: str,
    ) -> None:
        with self._send_lock:
            if self._sending_binary:
                self._log("이전 클립보드 파일/이미지 전송이 진행 중입니다.")
                return
            self._sending_binary = True

        batch_id = uuid.uuid4().hex[:10]
        total = len(items)
        try:
            for idx, (kind, name, mime_type, raw_bytes, file_path) in enumerate(items):
                if not self._server.is_connected:
                    break
                transfer_id = uuid.uuid4().hex[:10]
                size = len(raw_bytes) if raw_bytes is not None else (file_path.stat().st_size if file_path else 0)
                kb = size / 1024.0
                kind_label = "이미지" if kind == "image" else "파일"
                self._log(f"PC → 스마트폰 {kind_label} 전송 시작: {name} ({kb:.1f} KB)")

                if not self._server.send(
                    {
                        "type": "clip_bin_start",
                        "id": transfer_id,
                        "batch_id": batch_id,
                        "kind": kind,
                        "name": name,
                        "mime": mime_type,
                        "size": size,
                        "hash": digest,
                        "index": idx,
                        "total": total,
                    }
                ):
                    break

                sent = 0
                if raw_bytes is not None:
                    for off in range(0, len(raw_bytes), CLIP_CHUNK_SIZE):
                        chunk = raw_bytes[off : off + CLIP_CHUNK_SIZE]
                        if not self._server.send(
                            {
                                "type": "clip_bin_chunk",
                                "id": transfer_id,
                                "data": base64.b64encode(chunk).decode("ascii"),
                            }
                        ):
                            return
                        sent += len(chunk)
                        time.sleep(0.001)
                elif file_path is not None:
                    with file_path.open("rb") as f:
                        while True:
                            chunk = f.read(CLIP_CHUNK_SIZE)
                            if not chunk:
                                break
                            if not self._server.send(
                                {
                                    "type": "clip_bin_chunk",
                                    "id": transfer_id,
                                    "data": base64.b64encode(chunk).decode("ascii"),
                                }
                            ):
                                return
                            sent += len(chunk)
                            time.sleep(0.001)

                self._server.send(
                    {
                        "type": "clip_bin_end",
                        "id": transfer_id,
                        "batch_id": batch_id,
                        "name": name,
                        "size": sent,
                        "hash": digest,
                    }
                )
        except Exception as exc:
            self._log(f"클립보드 전송 오류: {exc}")
        finally:
            with self._send_lock:
                self._sending_binary = False

    # ------------------------------------------------------------------
    # Incoming clipboard messages (Android -> PC, called on Qt main thread)
    # ------------------------------------------------------------------

    def handle_message(self, msg: dict[str, Any]) -> bool:
        """Handle incoming clipboard protocol messages. Returns True if consumed."""
        msg_type = msg.get("type")
        if msg_type == "clipboard":
            self._handle_incoming_text(msg)
            return True
        if msg_type == "clip_bin_start":
            self._handle_bin_start(msg)
            return True
        if msg_type == "clip_bin_chunk":
            self._handle_bin_chunk(msg)
            return True
        if msg_type == "clip_bin_end":
            self._handle_bin_end(msg)
            return True
        if msg_type == "clip_ack":
            ok = bool(msg.get("ok", False))
            name = str(msg.get("name", ""))
            kind = str(msg.get("kind", "file"))
            if ok:
                label = "이미지" if kind == "image" else "파일"
                self._log(f"✅ 스마트폰 클립보드 복사 완료 ({label}: {name})")
            else:
                err = str(msg.get("error", "알 수 없는 오류"))
                self._log(f"❌ 스마트폰 클립보드 복사 실패 ({name}): {err}")
            return True
        return False

    def _handle_incoming_text(self, msg: dict[str, Any]) -> None:
        text = str(msg.get("text", ""))
        if not text:
            return
        digest = str(msg.get("hash", "")) or hash_text(text)
        if digest == self._last_remote_hash:
            return
        self._last_remote_hash = digest
        self._last_sent_hash = digest
        self._ignore_local_until = time.monotonic() + 1.5
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
            self._log(f"스마트폰 → PC 텍스트 복사됨 ({len(text)}자)")

    def _handle_bin_start(self, msg: dict[str, Any]) -> None:
        transfer_id = str(msg.get("id", "")).strip() or uuid.uuid4().hex[:10]
        batch_id = str(msg.get("batch_id", "")).strip() or transfer_id
        kind = str(msg.get("kind", "file"))
        raw_name = str(msg.get("name", "clipboard_file"))
        safe_name = sanitize_filename(raw_name, fallback="clipboard_image.png" if kind == "image" else "clipboard_file")
        mime_type = str(msg.get("mime", "application/octet-stream"))
        expected_size = int(msg.get("size", 0) or 0)
        clip_hash = str(msg.get("hash", ""))
        index = int(msg.get("index", 0) or 0)
        total = max(1, int(msg.get("total", 1) or 1))

        try:
            batch_dir = self._temp_root / sanitize_filename(batch_id, fallback="batch")
            batch_dir.mkdir(parents=True, exist_ok=True)
            out_path = batch_dir / safe_name
            # Avoid colliding filenames within the same batch
            if out_path.exists():
                stem, suffix = out_path.stem, out_path.suffix
                out_path = batch_dir / f"{stem}_{index}{suffix}"
            fp = out_path.open("wb")
            self._active_transfers[transfer_id] = _IncomingClipTransfer(
                transfer_id=transfer_id,
                batch_id=batch_id,
                kind=kind,
                name=safe_name,
                mime=mime_type,
                expected_size=expected_size,
                clip_hash=clip_hash,
                index=index,
                total=total,
                path=out_path,
                fp=fp,
            )
            if batch_id not in self._batches:
                self._batches[batch_id] = _IncomingClipBatch(
                    batch_id=batch_id,
                    kind=kind,
                    total=total,
                    clip_hash=clip_hash,
                )
        except Exception as exc:
            self._log(f"스마트폰 클립보드 수신 시작 실패({safe_name}): {exc}")

    def _handle_bin_chunk(self, msg: dict[str, Any]) -> None:
        transfer_id = str(msg.get("id", ""))
        tr = self._active_transfers.get(transfer_id)
        if tr is None:
            return
        data_b64 = msg.get("data", "")
        if not data_b64:
            return
        try:
            raw = base64.b64decode(data_b64)
            tr.fp.write(raw)
            tr.bytes_written += len(raw)
        except Exception as exc:
            self._log(f"스마트폰 클립보드 수신 오류({tr.name}): {exc}")
            self._abort_transfer(transfer_id)

    def _handle_bin_end(self, msg: dict[str, Any]) -> None:
        transfer_id = str(msg.get("id", ""))
        tr = self._active_transfers.pop(transfer_id, None)
        if tr is None:
            return
        try:
            tr.fp.flush()
            tr.fp.close()
        except Exception as exc:
            self._log(f"스마트폰 클립보드 저장 마무리 오류({tr.name}): {exc}")
            return

        batch = self._batches.get(tr.batch_id)
        if batch is None:
            return
        batch.completed_paths[tr.index] = tr.path
        if len(batch.completed_paths) < batch.total:
            return

        # All items in the batch arrived -> apply to Windows clipboard
        self._batches.pop(tr.batch_id, None)
        ordered_paths = [batch.completed_paths[i] for i in sorted(batch.completed_paths)]
        self._apply_received_batch_to_clipboard(batch.kind, ordered_paths, batch.clip_hash)
        self._cleanup_old_temp_batches()

    def _apply_received_batch_to_clipboard(
        self,
        kind: str,
        paths: list[Path],
        clip_hash: str,
    ) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is None or not paths:
            return

        mime_data = QMimeData()
        urls = [QUrl.fromLocalFile(str(p)) for p in paths]

        if kind == "image" and len(paths) == 1:
            img = QImage(str(paths[0]))
            if not img.isNull():
                # Provide BOTH image bitmap (for Paint/Word/KakaoTalk/Chrome) AND file URL (for Explorer)
                mime_data.setImageData(img)
                mime_data.setUrls(urls)
                digest = clip_hash or hash_bytes("img", paths[0].read_bytes())
                self._last_remote_hash = digest
                self._last_sent_hash = digest
                self._ignore_local_until = time.monotonic() + 2.0
                clipboard.setMimeData(mime_data)
                self._log(
                    f"스마트폰 → PC 이미지 복사됨 ({paths[0].name}, {img.width()}×{img.height()}) — Ctrl+V로 붙여넣기 가능"
                )
                return

        # Generic file(s) -> Windows CF_HDROP via text/uri-list
        mime_data.setUrls(urls)
        digest = clip_hash or hash_files(paths)
        self._last_remote_hash = digest
        self._last_sent_hash = digest
        self._ignore_local_until = time.monotonic() + 2.0
        clipboard.setMimeData(mime_data)
        names = ", ".join(p.name for p in paths[:3])
        if len(paths) > 3:
            names += f" 외 {len(paths) - 3}개"
        self._log(f"스마트폰 → PC 파일 복사됨 ({names}) — 탐색기/앱에서 Ctrl+V로 붙여넣기 가능")

    def _abort_transfer(self, transfer_id: str) -> None:
        tr = self._active_transfers.pop(transfer_id, None)
        if tr is None:
            return
        try:
            tr.fp.close()
        except Exception:
            pass
        try:
            tr.path.unlink(missing_ok=True)
        except Exception:
            pass

    def _cleanup_old_temp_batches(self) -> None:
        try:
            subdirs = sorted(
                [d for d in self._temp_root.iterdir() if d.is_dir()],
                key=lambda d: d.stat().st_mtime,
                reverse=True,
            )
            for old_dir in subdirs[MAX_RETAINED_BATCHES:]:
                shutil.rmtree(old_dir, ignore_errors=True)
        except Exception:
            pass

    def reset_transfers(self) -> None:
        for tid in list(self._active_transfers):
            self._abort_transfer(tid)
        self._batches.clear()
