"""ShareMouse PC Host Application (PyQt6).

Allows sharing Windows PC mouse & keyboard with an Android smartphone over:
1. Wi-Fi Direct (P2P virtual adapter — keeps existing Wi-Fi internet connected!)
2. Wi-Fi LAN (same router)
3. Wireless ADB over Wi-Fi Direct / LAN (optional Zero-Accessibility wireless cursor)
"""

from __future__ import annotations

import ctypes
import datetime
import json
import socket
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPointF, QSettings, Qt, QObject, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QDesktopServices, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from adb_bridge import AdbState, WirelessAdbBridge
from clipboard_sync import ClipboardSyncManager
from file_transfer import FileTransferManager, cancel_explorer_drag, get_dragged_explorer_files
from input_hook import InputHookEngine
from protocol import DEFAULT_TCP_PORT
from server import ConnectedClient, ShareMouseServer, get_local_ipv4_addresses
from updater import (
    ReleaseInfo,
    apply_windows_exe_update,
    check_latest_release,
    cleanup_old_exe,
    download_file,
    is_frozen_exe,
    try_git_pull_update,
)
from version import APP_VERSION
from wifi_direct import WiFiDirectState, WindowsWiFiDirectManager


def create_app_icon(active: bool = False) -> QIcon:
    """Draw a sleek gradient + wireless wave + mouse cursor icon."""
    size = 64
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)

    grad = QLinearGradient(0, 0, size, size)
    if active:
        grad.setColorAt(0.0, QColor("#10B981"))
        grad.setColorAt(1.0, QColor("#0284C7"))
    else:
        grad.setColorAt(0.0, QColor("#3B82F6"))
        grad.setColorAt(1.0, QColor("#7C3AED"))

    p.setBrush(grad)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(3, 3, size - 6, size - 6, 16, 16)

    # Wireless arcs (top-right)
    wave_pen = QPen(QColor(255, 255, 255, 210), 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(wave_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawArc(30, 12, 22, 22, 0 * 16, 90 * 16)
    p.drawArc(36, 18, 12, 12, 0 * 16, 90 * 16)

    # Crisp white mouse cursor arrow
    cursor = QPainterPath()
    cursor.moveTo(QPointF(18, 16))
    cursor.lineTo(QPointF(18, 46))
    cursor.lineTo(QPointF(26, 38))
    cursor.lineTo(QPointF(33, 50))
    cursor.lineTo(QPointF(38, 47))
    cursor.lineTo(QPointF(31, 35))
    cursor.lineTo(QPointF(42, 35))
    cursor.closeSubpath()

    p.setPen(QPen(QColor("#0F172A"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.setBrush(QColor("#FFFFFF"))
    p.drawPath(cursor)
    p.end()
    return QIcon(pix)


AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "ShareMouse"


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    py_exe = Path(sys.executable).resolve()
    pyw_exe = py_exe.with_name("pythonw.exe")
    runner = pyw_exe if pyw_exe.is_file() else py_exe
    return f'"{runner}" "{Path(__file__).resolve()}"'


def is_windows_autostart_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
            return bool(str(val).strip())
    except Exception:
        return False


def set_windows_autostart(enabled: bool) -> tuple[bool, str]:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            AUTOSTART_REG_PATH,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True, ""
    except Exception as exc:
        return False, str(exc)


CONTEXT_MENU_REG_PATH = r"Software\Classes\*\shell\ShareMouseSendToPhone"
CONTEXT_MENU_LABEL = "ShareMouse — 폰으로 전송"
LOCAL_IPC_PORT = 27185


def is_context_menu_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            CONTEXT_MENU_REG_PATH + r"\command",
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "")
            return bool(str(val).strip())
    except Exception:
        return False


def set_context_menu_enabled(enabled: bool) -> tuple[bool, str]:
    try:
        import winreg

        if enabled:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CONTEXT_MENU_REG_PATH) as key:
                winreg.SetValueEx(key, "", 0, winreg.REG_SZ, CONTEXT_MENU_LABEL)
                if getattr(sys, "frozen", False):
                    winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, f'"{Path(sys.executable).resolve()}",0')
                else:
                    ico = Path(__file__).resolve().parent / "sharemouse.ico"
                    if ico.is_file():
                        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, str(ico))
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CONTEXT_MENU_REG_PATH + r"\command") as cmd_key:
                cmd = f'{_autostart_command()} --send-file "%1"'
                winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, cmd)
        else:
            for sub in (CONTEXT_MENU_REG_PATH + r"\command", CONTEXT_MENU_REG_PATH):
                try:
                    winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
                except FileNotFoundError:
                    pass
        return True, ""
    except Exception as exc:
        return False, str(exc)


def send_files_via_ipc(paths: list[str], timeout: float = 2.5) -> bool:
    """Forward file paths from Explorer --send-file invocation to the running ShareMouse instance."""
    payload = (json.dumps({"type": "send_files", "paths": paths}, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with socket.create_connection(("127.0.0.1", LOCAL_IPC_PORT), timeout=timeout) as sock:
            sock.sendall(payload)
            sock.settimeout(timeout)
            resp = sock.recv(64)
            return b"ok" in resp
    except OSError:
        return False


class UiSignals(QObject):
    log_msg = pyqtSignal(str)
    wfd_state = pyqtSignal(object)
    adb_state = pyqtSignal(object)
    client_connected = pyqtSignal(object)
    client_disconnected = pyqtSignal()
    phone_mode_changed = pyqtSignal(bool)
    incoming_message = pyqtSignal(dict)
    update_available = pyqtSignal(object)
    update_status = pyqtSignal(str)
    restore_update_btn = pyqtSignal()
    open_url = pyqtSignal(str)
    quit_requested = pyqtSignal()
    ipc_files_received = pyqtSignal(list)


DARK_QSS = """
QMainWindow, QWidget {
    background-color: #0F172A;
    color: #E2E8F0;
    font-family: 'Malgun Gothic', 'Segoe UI', sans-serif;
    font-size: 13px;
}
QGroupBox {
    border: 1px solid #334155;
    border-radius: 10px;
    margin-top: 12px;
    padding: 12px 10px 10px 10px;
    font-weight: bold;
    color: #93C5FD;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
}
QLineEdit {
    background-color: #020617;
    color: #F8FAFC;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 6px 10px;
}
QPushButton {
    background-color: #2563EB;
    color: #FFFFFF;
    border: none;
    border-radius: 8px;
    padding: 7px 14px;
    font-weight: bold;
}
QPushButton:hover { background-color: #1D4ED8; }
QPushButton:disabled { background-color: #334155; color: #64748B; }
QPushButton#secondary {
    background-color: #1E293B;
    border: 1px solid #475569;
    color: #E2E8F0;
}
QPushButton#secondary:hover { background-color: #334155; }
QPushButton#activeMode {
    background-color: #059669;
}
QPlainTextEdit {
    background-color: #020617;
    color: #94A3B8;
    border: 1px solid #1E293B;
    border-radius: 8px;
    font-family: 'Consolas', 'Malgun Gothic', monospace;
    font-size: 12px;
}
QLabel#badgeDisconnected {
    background-color: #1E293B;
    color: #94A3B8;
    border: 1px solid #334155;
    border-radius: 12px;
    padding: 4px 12px;
    font-weight: bold;
}
QLabel#badgeConnected {
    background-color: #064E3B;
    color: #6EE7B7;
    border: 1px solid #10B981;
    border-radius: 12px;
    padding: 4px 12px;
    font-weight: bold;
}
QLabel#badgeControl {
    background-color: #7C2D12;
    color: #FDBA74;
    border: 1px solid #F97316;
    border-radius: 12px;
    padding: 4px 12px;
    font-weight: bold;
}
"""


class ShareMouseWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"ShareMouse v{APP_VERSION} — PC ↔ 스마트폰 마우스·키보드·클립보드 공유")
        self.setMinimumSize(660, 760)
        self.setWindowIcon(create_app_icon(False))
        self.setAcceptDrops(True)

        self.signals = UiSignals()
        self.signals.log_msg.connect(self._append_log)
        self.signals.wfd_state.connect(self._on_wfd_state)
        self.signals.adb_state.connect(self._on_adb_state)
        self.signals.client_connected.connect(self._on_client_connected)
        self.signals.client_disconnected.connect(self._on_client_disconnected)
        self.signals.phone_mode_changed.connect(self._on_phone_mode_changed)
        self.signals.incoming_message.connect(self._on_incoming_message)
        self.signals.update_available.connect(self._on_update_available)
        self.signals.update_status.connect(self._on_update_status)
        self.signals.restore_update_btn.connect(self._restore_update_button)
        self.signals.open_url.connect(lambda u: QDesktopServices.openUrl(QUrl(u)))
        self.signals.quit_requested.connect(self._quit_app)
        self.signals.ipc_files_received.connect(self._on_ipc_files_received)

        self._last_auto_wfd_peer_ip = ""
        self._force_quit = False
        self._tray_notified = False
        self._settings = QSettings("ShareMouse", "ShareMouse")
        self._loading_settings = False
        self._checking_update = False
        self._ipc_stop = threading.Event()
        self._ipc_sock: socket.socket | None = None
        self._pending_ipc_files: list[Path] = []
        self._ipc_flush_timer = QTimer(self)
        self._ipc_flush_timer.setSingleShot(True)
        self._ipc_flush_timer.setInterval(260)
        self._ipc_flush_timer.timeout.connect(self._flush_pending_ipc_files)

        # Core engines
        self.server = ShareMouseServer(
            tcp_port=DEFAULT_TCP_PORT,
            on_client_connected=lambda c: self.signals.client_connected.emit(c),
            on_client_disconnected=lambda: self.signals.client_disconnected.emit(),
            on_message=lambda m: self.signals.incoming_message.emit(m),
            on_log=lambda s: self.signals.log_msg.emit(s),
        )
        self.wfd = WindowsWiFiDirectManager(
            on_state_changed=lambda s: self.signals.wfd_state.emit(s),
            on_log=lambda s: self.signals.log_msg.emit(s),
        )
        self.adb = WirelessAdbBridge(
            port=DEFAULT_TCP_PORT,
            on_state_changed=lambda s: self.signals.adb_state.emit(s),
            on_log=lambda s: self.signals.log_msg.emit(s),
        )
        self.file_transfer = FileTransferManager(
            server=self.server,
            on_log=lambda s: self.signals.log_msg.emit(s),
        )
        self.clipboard_sync = ClipboardSyncManager(
            server=self.server,
            on_log=lambda s: self.signals.log_msg.emit(s),
            parent=self,
        )
        self.hook = InputHookEngine(
            on_event=self._handle_hook_event,
            on_mode_changed=lambda active: self.signals.phone_mode_changed.emit(active),
            can_switch_to_phone=lambda: self.server.is_connected,
            on_edge_drag=self._on_edge_drag_detected,
        )

        self._build_ui()
        self._load_settings()
        self._build_tray()

        self.server.start()
        self.wfd.start()
        self.adb.start()
        self.hook.start()
        self._start_ipc_server()
        self._append_log(f"ShareMouse v{APP_VERSION} 준비 완료! 스마트폰 앱에서 Wi-Fi Direct 또는 같은 Wi-Fi로 연결하세요.")
        QTimer.singleShot(3000, lambda: self._check_updates_async(silent=True))

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setSpacing(10)
        layout.setContentsMargins(16, 16, 16, 16)

        # Header
        header = QHBoxLayout()
        title = QLabel(f"ShareMouse v{APP_VERSION}")
        title.setStyleSheet("font-size: 20px; font-weight: bold; color: #F8FAFC;")
        self.btn_update = QPushButton("업데이트 확인")
        self.btn_update.setObjectName("secondary")
        self.btn_update.clicked.connect(lambda: self._check_updates_async(silent=False))
        self.status_badge = QLabel("연결 대기 중")
        self.status_badge.setObjectName("badgeDisconnected")
        header.addWidget(title)
        header.addStretch()
        header.addWidget(self.btn_update)
        header.addWidget(self.status_badge)
        layout.addLayout(header)

        # Connection status group
        conn_box = QGroupBox("무선 연결 상태 (Wi-Fi Direct 기존 Wi-Fi 유지 + Wi-Fi LAN)")
        conn_grid = QGridLayout(conn_box)
        conn_grid.setVerticalSpacing(8)

        self.lbl_wfd_status = QLabel("초기화 중...")
        self.btn_wfd_toggle = QPushButton("Wi-Fi Direct 중지")
        self.btn_wfd_toggle.setObjectName("secondary")
        self.btn_wfd_toggle.clicked.connect(self._toggle_wfd)

        self.lbl_adb_status = QLabel("확인 중...")

        self.lbl_lan_ips = QLabel(", ".join(get_local_ipv4_addresses()) or "없음")
        self.lbl_lan_ips.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.btn_firewall = QPushButton("방화벽 허용 (1회)")
        self.btn_firewall.setObjectName("secondary")
        self.btn_firewall.clicked.connect(self._allow_windows_firewall)
        self.lbl_client = QLabel("연결된 스마트폰 없음")

        wireless_row = QHBoxLayout()
        self.et_wireless_adb = QLineEdit()
        self.et_wireless_adb.setPlaceholderText("무선 디버깅 IP:포트 입력 (예: 192.168.0.15:37123, 선택 사항)")
        self.btn_connect_wadb = QPushButton("무선 네이티브 연결")
        self.btn_connect_wadb.clicked.connect(self._connect_wireless_adb_clicked)
        wireless_row.addWidget(self.et_wireless_adb)
        wireless_row.addWidget(self.btn_connect_wadb)

        conn_grid.addWidget(QLabel("Wi-Fi Direct (기존 Wi-Fi 유지):"), 0, 0)
        conn_grid.addWidget(self.lbl_wfd_status, 0, 1)
        conn_grid.addWidget(self.btn_wfd_toggle, 0, 2)

        conn_grid.addWidget(QLabel("무선 ADB (선택 사항):"), 1, 0)
        conn_grid.addWidget(self.lbl_adb_status, 1, 1, 1, 2)

        conn_grid.addWidget(QLabel("PC IP (포트 27183):"), 2, 0)
        conn_grid.addWidget(self.lbl_lan_ips, 2, 1)
        conn_grid.addWidget(self.btn_firewall, 2, 2)

        conn_grid.addWidget(QLabel("연결된 스마트폰:"), 3, 0)
        conn_grid.addWidget(self.lbl_client, 3, 1, 1, 2)

        conn_grid.addLayout(wireless_row, 4, 0, 1, 3)

        layout.addWidget(conn_box)

        # Control settings group
        ctrl_box = QGroupBox("화면 전환 및 제어 설정")
        ctrl_layout = QVBoxLayout(ctrl_box)

        edge_row = QHBoxLayout()
        edge_row.addWidget(QLabel("스마트폰 배치 위치 (화면 가장자리 자동 전환):"))
        self.edge_group = QButtonGroup(self)
        for text, val in [("왼쪽", "left"), ("오른쪽", "right"), ("위", "top"), ("아래", "bottom"), ("끄기", "none")]:
            rb = QRadioButton(text)
            rb.setProperty("edge_val", val)
            if val == "right":
                rb.setChecked(True)
            rb.toggled.connect(self._on_edge_selected)
            self.edge_group.addButton(rb)
            edge_row.addWidget(rb)
        ctrl_layout.addLayout(edge_row)

        sens_row = QHBoxLayout()
        sens_row.addWidget(QLabel("마우스 감도:"))
        self.slider_sens = QSlider(Qt.Orientation.Horizontal)
        self.slider_sens.setRange(5, 30)
        self.slider_sens.setValue(14)
        self.lbl_sens = QLabel("1.4x")
        self.slider_sens.valueChanged.connect(self._on_sens_changed)
        sens_row.addWidget(self.slider_sens)
        sens_row.addWidget(self.lbl_sens)
        ctrl_layout.addLayout(sens_row)

        wheel_row = QHBoxLayout()
        wheel_row.addWidget(QLabel("휠 스크롤 범위:"))
        self.slider_wheel = QSlider(Qt.Orientation.Horizontal)
        self.slider_wheel.setRange(3, 45)
        self.slider_wheel.setValue(12)
        self.lbl_wheel = QLabel("12% (보통)")
        self.slider_wheel.valueChanged.connect(self._on_wheel_sens_changed)
        wheel_row.addWidget(self.slider_wheel)
        wheel_row.addWidget(self.lbl_wheel)
        ctrl_layout.addLayout(wheel_row)

        self.chk_auto_clip = QCheckBox("양방향 클립보드 자동 동기화 (텍스트 · 이미지 자동, 파일은 우클릭 메뉴로 전송)")
        self.chk_auto_clip.setChecked(True)
        self.chk_auto_clip.toggled.connect(self._on_auto_clip_toggled)
        ctrl_layout.addWidget(self.chk_auto_clip)

        self.chk_context_menu = QCheckBox("탐색기 파일 우클릭 'ShareMouse — 폰으로 전송' 메뉴 등록")
        self.chk_context_menu.toggled.connect(self._on_context_menu_toggled)
        ctrl_layout.addWidget(self.chk_context_menu)

        self.chk_autostart = QCheckBox("Windows 부팅 시 자동 실행 (트레이로 시작)")
        self.chk_autostart.toggled.connect(self._on_autostart_toggled)
        ctrl_layout.addWidget(self.chk_autostart)

        hint = QLabel(
            "💡 전환: Ctrl+Alt+S (복귀: Esc×2) | 📋 텍스트·이미지는 자동 클립보드 공유 | 📁 파일은 탐색기 우클릭 → 'ShareMouse — 폰으로 전송' (또는 드래그)으로 폰에 복사됩니다."
        )
        hint.setStyleSheet("color: #93C5FD; font-size: 12px;")
        hint.setWordWrap(True)
        ctrl_layout.addWidget(hint)

        action_row = QHBoxLayout()
        self.btn_switch = QPushButton("스마트폰 제어 시작 (Ctrl+Alt+S)")
        self.btn_switch.setEnabled(False)
        self.btn_switch.clicked.connect(lambda: self.hook.set_phone_mode(not self.hook.phone_mode))

        self.btn_clip = QPushButton("클립보드 폰으로 전송 (텍스트·이미지·파일)")
        self.btn_clip.setObjectName("secondary")
        self.btn_clip.setEnabled(False)
        self.btn_clip.clicked.connect(self._send_clipboard)

        action_row.addWidget(self.btn_switch)
        action_row.addWidget(self.btn_clip)
        ctrl_layout.addLayout(action_row)

        nav_row = QHBoxLayout()
        nav_row.addWidget(QLabel("빠른 버튼:"))
        self.nav_buttons: list[QPushButton] = []
        for label, action in [("◀ 뒤로", "back"), ("● 홈", "home"), ("■ 최근 앱", "recents"), ("▼ 알림창", "notifications")]:
            b = QPushButton(label)
            b.setObjectName("secondary")
            b.setEnabled(False)
            b.clicked.connect(lambda _checked=False, a=action: self.server.send({"type": "nav", "action": a}))
            nav_row.addWidget(b)
            self.nav_buttons.append(b)
        ctrl_layout.addLayout(nav_row)

        layout.addWidget(ctrl_box)

        # Log area
        log_box = QGroupBox("실시간 연결 로그")
        log_layout = QVBoxLayout(log_box)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        log_layout.addWidget(self.log_view)
        layout.addWidget(log_box, stretch=1)

        self.setCentralWidget(root)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(create_app_icon(False), self)
        menu = QMenu()
        act_show = QAction("창 열기", self)
        act_show.triggered.connect(self.showNormal)
        act_update = QAction("업데이트 확인", self)
        act_update.triggered.connect(lambda: self._check_updates_async(silent=False))
        act_quit = QAction("종료", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_show)
        menu.addAction(act_update)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.showNormal()
            self.raise_()
            self.activateWindow()

    def _append_log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{ts}] {msg}")

    def _toggle_wfd(self) -> None:
        if self.wfd.state.active:
            self.wfd.stop()
            self.btn_wfd_toggle.setText("Wi-Fi Direct 시작")
        else:
            self.wfd.start()
            self.btn_wfd_toggle.setText("Wi-Fi Direct 중지")

    def _allow_windows_firewall(self) -> None:
        """Request UAC once to open TCP 27183 & UDP 27184 on all profiles (including Wi-Fi Direct Public)."""
        cmd = (
            'netsh advfirewall firewall delete rule name="ShareMouse TCP 27183" >nul 2>&1 & '
            'netsh advfirewall firewall delete rule name="ShareMouse UDP 27184" >nul 2>&1 & '
            'netsh advfirewall firewall add rule name="ShareMouse TCP 27183" dir=in action=allow '
            'protocol=TCP localport=27183 profile=any & '
            'netsh advfirewall firewall add rule name="ShareMouse UDP 27184" dir=in action=allow '
            'protocol=UDP localport=27184 profile=any'
        )
        res = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", f"/c {cmd}", None, 0)
        if res > 32:
            self._append_log("Windows 방화벽 허용 규칙(TCP 27183 / UDP 27184, 공용/개인 모두) 추가 요청됨!")
        else:
            self._append_log("방화벽 허용이 취소되었습니다. 무선 연결이 막히면 방화벽에서 포트 27183을 허용해주세요.")

    def _connect_wireless_adb_clicked(self) -> None:
        ep = self.et_wireless_adb.text().strip()
        if not ep:
            self._append_log("스마트폰 IP 또는 IP:포트를 입력하세요.")
            return
        self._settings.setValue("wireless_adb", ep)
        self._settings.sync()
        pc_ip = self.wfd.state.local_ip or (get_local_ipv4_addresses()[0] if get_local_ipv4_addresses() else "127.0.0.1")
        transport = "wifidirect" if ep.startswith(("192.168.137.", "192.168.49.")) else "lan"
        self.adb.connect_wireless_adb(ep, pc_ip, transport)

    def _on_wfd_state(self, state: WiFiDirectState) -> None:
        info = f"{state.status_text} (PC명: {state.device_name})"
        if state.local_ip:
            info += f" | P2P IP: {state.local_ip}"
        self.lbl_wfd_status.setText(info)
        self.btn_wfd_toggle.setText("Wi-Fi Direct 중지" if state.active else "Wi-Fi Direct 시작")
        ips = get_local_ipv4_addresses()
        if state.local_ip and state.local_ip not in ips:
            ips.insert(0, state.local_ip)
        self.lbl_lan_ips.setText(", ".join(ips) or "없음")

        # Remember the connected Wi-Fi Direct peer IP without forcing port 5555 ADB connect
        if state.remote_ip and state.remote_ip != self._last_auto_wfd_peer_ip:
            self._last_auto_wfd_peer_ip = state.remote_ip

    def _on_adb_state(self, state: AdbState) -> None:
        self.lbl_adb_status.setText(state.status_text)

    def _on_client_connected(self, client: ConnectedClient) -> None:
        transport_label = {
            "wifidirect": "Wi-Fi Direct (무선)",
            "lan": "Wi-Fi LAN",
        }.get(client.transport, client.transport)
        self.lbl_client.setText(f"{client.name} — {transport_label} ({client.remote_ip}, {client.width}x{client.height})")
        self.status_badge.setText(f"연결됨 ({transport_label})")
        self.status_badge.setObjectName("badgeConnected")
        self.status_badge.style().polish(self.status_badge)
        self.btn_switch.setEnabled(True)
        self.btn_clip.setEnabled(True)
        for b in self.nav_buttons:
            b.setEnabled(True)
        self.setWindowIcon(create_app_icon(True))
        self.tray.setIcon(create_app_icon(True))

    def _on_client_disconnected(self) -> None:
        self.clipboard_sync.reset_transfers()
        self.hook.set_phone_mode(False)
        self.lbl_client.setText("연결된 스마트폰 없음")
        self.status_badge.setText("연결 대기 중")
        self.status_badge.setObjectName("badgeDisconnected")
        self.status_badge.style().polish(self.status_badge)
        self.btn_switch.setEnabled(False)
        self.btn_clip.setEnabled(False)
        for b in self.nav_buttons:
            b.setEnabled(False)
        self.setWindowIcon(create_app_icon(False))
        self.tray.setIcon(create_app_icon(False))

    def _load_settings(self) -> None:
        self._loading_settings = True
        try:
            saved_sens = int(self._settings.value("sensitivity", 14))
            saved_sens = max(5, min(30, saved_sens))
            self.slider_sens.setValue(saved_sens)
            self._on_sens_changed(saved_sens)

            saved_wheel = int(self._settings.value("wheel_scroll_pct", 12))
            saved_wheel = max(3, min(45, saved_wheel))
            self.slider_wheel.setValue(saved_wheel)
            self._on_wheel_sens_changed(saved_wheel)

            saved_edge = str(self._settings.value("edge", "right"))
            matched = False
            for btn in self.edge_group.buttons():
                if btn.property("edge_val") == saved_edge:
                    btn.setChecked(True)
                    matched = True
                    break
            if not matched:
                saved_edge = "right"
            self.hook.set_edge(saved_edge)

            saved_wadb = str(self._settings.value("wireless_adb", ""))
            if saved_wadb:
                self.et_wireless_adb.setText(saved_wadb)

            auto_clip_val = self._settings.value("auto_clipboard_sync", True)
            auto_clip = str(auto_clip_val).lower() not in ("false", "0", "no")
            self.chk_auto_clip.setChecked(auto_clip)
            self.clipboard_sync.set_auto_sync_enabled(auto_clip)

            autostart_on = is_windows_autostart_enabled()
            self.chk_autostart.setChecked(autostart_on)
            if autostart_on:
                # Keep registered exe path up to date if ShareMouse.exe was moved
                set_windows_autostart(True)

            ctx_pref = self._settings.value("explorer_context_menu", True)
            ctx_wanted = str(ctx_pref).lower() not in ("false", "0", "no")
            if ctx_wanted:
                ok_ctx, _ = set_context_menu_enabled(True)
                self.chk_context_menu.setChecked(ok_ctx or is_context_menu_enabled())
            else:
                self.chk_context_menu.setChecked(is_context_menu_enabled())
        finally:
            self._loading_settings = False

    def _on_context_menu_toggled(self, checked: bool) -> None:
        if self._loading_settings:
            return
        ok, err = set_context_menu_enabled(checked)
        if ok:
            self._settings.setValue("explorer_context_menu", checked)
            self._settings.sync()
            state_str = "등록됨 (탐색기 우클릭 → 'ShareMouse — 폰으로 전송')" if checked else "해제됨"
            self._append_log(f"탐색기 우클릭 메뉴: {state_str}")
        else:
            self._append_log(f"탐색기 우클릭 메뉴 설정 실패: {err}")
            self._loading_settings = True
            try:
                self.chk_context_menu.setChecked(not checked)
            finally:
                self._loading_settings = False

    def _on_autostart_toggled(self, checked: bool) -> None:
        if self._loading_settings:
            return
        ok, err = set_windows_autostart(checked)
        if ok:
            state_str = "켜짐 (다음 부팅 시 트레이로 자동 실행)" if checked else "꺼짐"
            self._append_log(f"Windows 부팅 시 자동 실행: {state_str}")
        else:
            self._append_log(f"부팅 시 자동 실행 설정 실패: {err}")
            self._loading_settings = True
            try:
                self.chk_autostart.setChecked(not checked)
            finally:
                self._loading_settings = False

    def _on_auto_clip_toggled(self, checked: bool) -> None:
        self.clipboard_sync.set_auto_sync_enabled(checked)
        if not self._loading_settings:
            self._settings.setValue("auto_clipboard_sync", checked)
            self._settings.sync()
            state_str = "켜짐" if checked else "꺼짐"
            self._append_log(f"양방향 클립보드 자동 동기화: {state_str}")

    def _on_edge_selected(self, checked: bool) -> None:
        if not checked:
            return
        btn = self.edge_group.checkedButton()
        if btn:
            edge = btn.property("edge_val")
            self.hook.set_edge(edge)
            if not self._loading_settings:
                self._settings.setValue("edge", edge)
                self._settings.sync()
                self._append_log(f"화면 가장자리 전환 방향 변경: {btn.text()}")

    def _on_sens_changed(self, value: int) -> None:
        sens = value / 10.0
        self.lbl_sens.setText(f"{sens:.1f}x")
        self.hook.set_sensitivity(sens)
        if not self._loading_settings:
            self._settings.setValue("sensitivity", int(value))
            self._settings.sync()

    def _on_wheel_sens_changed(self, value: int) -> None:
        pct = max(3, min(45, int(value)))
        tag = "정밀" if pct <= 8 else ("보통" if pct <= 20 else "넓게")
        self.lbl_wheel.setText(f"{pct}% ({tag})")
        self.hook.set_wheel_scroll_pct(pct)
        if not self._loading_settings:
            self._settings.setValue("wheel_scroll_pct", pct)
            self._settings.sync()

    def _handle_hook_event(self, event: dict[str, Any]) -> None:
        self.server.send(event)

    def _on_phone_mode_changed(self, active: bool) -> None:
        btn = self.edge_group.checkedButton()
        edge = btn.property("edge_val") if btn else "right"
        self.server.send({"type": "mode", "active": active, "edge": edge})
        if active:
            if self.clipboard_sync.auto_sync_enabled:
                self.clipboard_sync.sync_local_to_phone(force=False, allow_large_files=False)
            self.status_badge.setText("스마트폰 제어 중 (Ctrl+Alt+S / Esc×2 복귀)")
            self.status_badge.setObjectName("badgeControl")
            self.btn_switch.setText("PC 제어로 복귀 (Ctrl+Alt+S)")
            self.btn_switch.setObjectName("activeMode")
            self._append_log("▶ 스마트폰 제어 모드 시작")
        else:
            if self.server.is_connected:
                self.status_badge.setText("연결됨 (PC 제어 중)")
                self.status_badge.setObjectName("badgeConnected")
            else:
                self.status_badge.setText("연결 대기 중")
                self.status_badge.setObjectName("badgeDisconnected")
            self.btn_switch.setText("스마트폰 제어 시작 (Ctrl+Alt+S)")
            self.btn_switch.setObjectName("")
            self._append_log("◀ PC 제어 모드로 복귀")
        self.status_badge.style().polish(self.status_badge)
        self.btn_switch.style().polish(self.btn_switch)

    def _on_edge_drag_detected(self) -> None:
        """Called from the hook thread when user drags with LButton into the phone edge."""

        def worker() -> None:
            files = get_dragged_explorer_files()
            if not files:
                return
            cancel_explorer_drag()
            self.signals.log_msg.emit(
                f"[파일 전송] 드래그 감지됨 ({len(files)}개): {', '.join(p.name for p in files)}"
            )
            self.file_transfer.send_files_async(files)

        threading.Thread(target=worker, daemon=True, name="EdgeDragDetector").start()

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        urls = event.mimeData().urls()
        paths = [Path(u.toLocalFile()) for u in urls if u.isLocalFile()]
        if paths:
            self.file_transfer.send_files_async(paths)
            event.acceptProposedAction()

    def _on_incoming_message(self, msg: dict[str, Any]) -> None:
        if self.clipboard_sync.handle_message(msg):
            return
        msg_type = msg.get("type")
        if msg_type == "edge_return":
            ratio = msg.get("y_ratio")
            self.hook.set_phone_mode(False, return_y_ratio=float(ratio) if ratio is not None else None)
        elif msg_type == "file_ack":
            name = str(msg.get("name", ""))
            ok = bool(msg.get("ok", False))
            if ok:
                self._append_log(f"[파일 전송] ✅ 스마트폰 저장 완료: Download/ShareMouse/{name}")
            else:
                err = str(msg.get("error", "알 수 없는 오류"))
                self._append_log(f"[파일 전송] ❌ 스마트폰 저장 실패({name}): {err}")

    def _send_clipboard(self) -> None:
        self.clipboard_sync.sync_local_to_phone(force=True, allow_large_files=True)

    # ------------------------------------------------------------------
    # Auto-update (GitHub Releases)
    # ------------------------------------------------------------------

    def _check_updates_async(self, silent: bool = True) -> None:
        if self._checking_update:
            return
        self._checking_update = True
        if not silent:
            self.btn_update.setEnabled(False)
            self.btn_update.setText("확인 중...")

        def worker() -> None:
            try:
                release = check_latest_release()
                if release is not None:
                    self.signals.update_available.emit(release)
                elif not silent:
                    self.signals.update_status.emit(f"현재 최신 버전입니다 (v{APP_VERSION}).")
            except Exception as exc:
                if not silent:
                    self.signals.update_status.emit(f"업데이트 확인 실패: {exc}")
            finally:
                self._checking_update = False
                if not silent:
                    self.signals.restore_update_btn.emit()

        threading.Thread(target=worker, daemon=True, name="UpdateChecker").start()

    def _restore_update_button(self) -> None:
        self.btn_update.setEnabled(True)
        self.btn_update.setText("업데이트 확인")

    def _on_update_status(self, message: str) -> None:
        self._append_log(f"[업데이트] {message}")
        QMessageBox.information(self, "ShareMouse 업데이트", message)

    def _on_update_available(self, release: ReleaseInfo) -> None:
        self._append_log(f"[업데이트] 새 버전 발견: {release.tag_name} (현재 v{APP_VERSION})")
        notes_preview = f"\n\n{release.notes[:400]}" if release.notes else ""
        reply = QMessageBox.question(
            self,
            "ShareMouse 업데이트 가능",
            f"새 버전 {release.tag_name}이(가) 출시되었습니다.\n"
            f"현재 버전: v{APP_VERSION}{notes_preview}\n\n"
            "지금 자동으로 업데이트할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self._perform_update_async(release)

    def _perform_update_async(self, release: ReleaseInfo) -> None:
        self.btn_update.setEnabled(False)
        self.btn_update.setText("업데이트 중...")

        if not is_frozen_exe():
            def git_worker() -> None:
                ok, out = try_git_pull_update()
                if ok:
                    self.signals.update_status.emit(f"소스 업데이트 완료:\n{out}\n프로그램을 다시 시작해 주세요.")
                else:
                    self.signals.log_msg.emit(f"[업데이트] git pull 건너뜀({out}) — 릴리스 페이지를 엽니다.")
                    self.signals.open_url.emit(release.html_url)
                self.signals.restore_update_btn.emit()

            threading.Thread(target=git_worker, daemon=True, name="GitUpdater").start()
            return

        if not release.exe_url:
            QDesktopServices.openUrl(QUrl(release.html_url))
            self._restore_update_button()
            return

        def exe_worker() -> None:
            try:
                self.signals.log_msg.emit(f"[업데이트] {release.tag_name} ShareMouse.exe 다운로드 중...")
                tmp_exe = Path(tempfile.gettempdir()) / f"ShareMouse_{release.version}.exe"
                download_file(release.exe_url, tmp_exe)
                self.signals.log_msg.emit("[업데이트] 다운로드 완료 — 새 버전으로 교체 후 재실행합니다...")
                # Release TCP/UDP ports and input hooks before launching the new executable
                self._stop_ipc_server()
                self.hook.stop()
                self.server.stop()
                if apply_windows_exe_update(tmp_exe):
                    self.signals.quit_requested.emit()
                else:
                    self.signals.update_status.emit("자동 교체를 시작하지 못했습니다. 릴리스 페이지에서 직접 받아주세요.")
                    self.signals.restore_update_btn.emit()
            except Exception as exc:
                self.signals.update_status.emit(f"업데이트 다운로드/적용 실패: {exc}")
                self.signals.restore_update_btn.emit()

        threading.Thread(target=exe_worker, daemon=True, name="ExeUpdater").start()

    # ------------------------------------------------------------------
    # Local IPC server for Windows Explorer right-click "ShareMouse — 폰으로 전송"
    # ------------------------------------------------------------------

    def _start_ipc_server(self) -> None:
        self._ipc_stop.clear()
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", LOCAL_IPC_PORT))
            sock.listen(8)
            sock.settimeout(1.0)
            self._ipc_sock = sock
        except OSError:
            self._ipc_sock = None
            return

        def loop() -> None:
            while not self._ipc_stop.is_set() and self._ipc_sock:
                try:
                    conn, _ = self._ipc_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(2.0)
                    raw = b""
                    while b"\n" not in raw and len(raw) < 262144:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    obj = json.loads(raw.decode("utf-8", errors="replace").strip() or "{}")
                    if isinstance(obj, dict) and obj.get("type") == "send_files":
                        paths = [str(p) for p in (obj.get("paths") or []) if p]
                        if paths:
                            self.signals.ipc_files_received.emit(paths)
                    conn.sendall(b"ok\n")
                except Exception:
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

        threading.Thread(target=loop, daemon=True, name="LocalIpcServer").start()

    def _stop_ipc_server(self) -> None:
        self._ipc_stop.set()
        if self._ipc_sock:
            try:
                self._ipc_sock.close()
            except Exception:
                pass
            self._ipc_sock = None

    def _on_ipc_files_received(self, raw_paths: list[str]) -> None:
        for raw in raw_paths:
            p = Path(raw)
            if p.is_file() and p not in self._pending_ipc_files:
                self._pending_ipc_files.append(p)
        if self._pending_ipc_files:
            self._ipc_flush_timer.start()

    def _flush_pending_ipc_files(self) -> None:
        if not self._pending_ipc_files:
            return
        batch = list(self._pending_ipc_files)
        self._pending_ipc_files.clear()
        self._append_log(
            f"[우클릭 전송] {len(batch)}개 파일 폰으로 전송 요청: {', '.join(p.name for p in batch[:3])}"
            + (f" 외 {len(batch) - 3}개" if len(batch) > 3 else "")
        )
        self.clipboard_sync.send_files_explicit(batch)

    def _quit_app(self) -> None:
        self._force_quit = True
        self._stop_ipc_server()
        self.hook.stop()
        self.adb.stop()
        self.wfd.stop()
        self.server.stop()
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event) -> None:
        if self._force_quit:
            event.accept()
            return
        # Silently minimize to system tray when clicking the window X button
        event.ignore()
        self.hide()


def _handle_send_file_cli() -> int | None:
    """Fast path for Explorer right-click '--send-file <path>' without starting a second GUI."""
    if "--send-file" not in sys.argv:
        return None
    idx = sys.argv.index("--send-file")
    paths = [str(Path(a).resolve()) for a in sys.argv[idx + 1 :] if a and not a.startswith("--")]
    if not paths:
        return 0
    if send_files_via_ipc(paths):
        return 0
    try:
        ctypes.windll.user32.MessageBoxW(
            None,
            "ShareMouse가 실행 중이 아닙니다.\n먼저 ShareMouse를 실행하고 스마트폰과 연결한 뒤 다시 시도해 주세요.",
            "ShareMouse — 폰으로 전송",
            0x30,  # MB_ICONWARNING
        )
    except Exception:
        pass
    return 1


def main() -> int:
    cli_rc = _handle_send_file_cli()
    if cli_rc is not None:
        return cli_rc

    cleanup_old_exe()
    # Boost process priority slightly so background media playback doesn't starve the mouse hook
    try:
        ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
        kernel32 = ctypes.windll.kernel32
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), ABOVE_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(DARK_QSS)
    win = ShareMouseWindow()
    QTimer.singleShot(2500, cleanup_old_exe)
    # Start directly in the system tray (click tray icon to open window)
    _ = win
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
