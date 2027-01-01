"""ShareMouse PC Host Application (PyQt6).

Allows sharing Windows PC mouse & keyboard with an Android smartphone over:
1. Wi-Fi Direct (P2P virtual adapter — keeps existing Wi-Fi internet connected!)
2. Wi-Fi LAN (same router)
3. Wireless ADB over Wi-Fi Direct / LAN (optional Zero-Accessibility wireless cursor)
"""

from __future__ import annotations

import ctypes
import datetime
import sys
import threading
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPointF, QSettings, Qt, QObject, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from adb_bridge import AdbState, WirelessAdbBridge
from file_transfer import FileTransferManager, cancel_explorer_drag, get_dragged_explorer_files
from input_hook import InputHookEngine
from protocol import DEFAULT_TCP_PORT
from server import ConnectedClient, ShareMouseServer, get_local_ipv4_addresses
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


class UiSignals(QObject):
    log_msg = pyqtSignal(str)
    wfd_state = pyqtSignal(object)
    adb_state = pyqtSignal(object)
    client_connected = pyqtSignal(object)
    client_disconnected = pyqtSignal()
    phone_mode_changed = pyqtSignal(bool)
    incoming_message = pyqtSignal(dict)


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
        self.setWindowTitle("ShareMouse — PC ↔ 스마트폰 마우스·키보드 공유")
        self.setMinimumSize(660, 740)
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

        self._last_auto_wfd_peer_ip = ""
        self._force_quit = False
        self._tray_notified = False
        self._settings = QSettings("ShareMouse", "ShareMouse")
        self._loading_settings = False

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
        self._append_log("ShareMouse 준비 완료! 스마트폰 앱에서 Wi-Fi Direct 또는 같은 Wi-Fi로 연결하세요.")

    def _build_ui(self) -> None:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setSpacing(10)
        layout.setContentsMargins(16, 16, 16, 16)

        # Header
        header = QHBoxLayout()
        title = QLabel("ShareMouse")
        title.setStyleSheet("font-size: 20px; font-weight: bold; color: #F8FAFC;")
        self.status_badge = QLabel("연결 대기 중")
        self.status_badge.setObjectName("badgeDisconnected")
        header.addWidget(title)
        header.addStretch()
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

        hint = QLabel(
            "💡 전환: Ctrl+Alt+S (복귀: Esc×2) | 폰 탐색: Esc (뒤로), F1 (홈), F2 (최근 앱), F3 (알림창) | 📁 탐색기 파일을 폰 방향 가장자리(또는 이 창)로 드래그하면 폰(Download/ShareMouse)으로 복사됩니다."
        )
        hint.setStyleSheet("color: #93C5FD; font-size: 12px;")
        hint.setWordWrap(True)
        ctrl_layout.addWidget(hint)

        action_row = QHBoxLayout()
        self.btn_switch = QPushButton("스마트폰 제어 시작 (Ctrl+Alt+S)")
        self.btn_switch.setEnabled(False)
        self.btn_switch.clicked.connect(lambda: self.hook.set_phone_mode(not self.hook.phone_mode))

        self.btn_clip = QPushButton("클립보드 폰으로 전송")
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
        act_quit = QAction("종료", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_show)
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
        finally:
            self._loading_settings = False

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

    def _handle_hook_event(self, event: dict[str, Any]) -> None:
        self.server.send(event)

    def _on_phone_mode_changed(self, active: bool) -> None:
        btn = self.edge_group.checkedButton()
        edge = btn.property("edge_val") if btn else "right"
        self.server.send({"type": "mode", "active": active, "edge": edge})
        if active:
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
        msg_type = msg.get("type")
        if msg_type == "edge_return":
            ratio = msg.get("y_ratio")
            self.hook.set_phone_mode(False, return_y_ratio=float(ratio) if ratio is not None else None)
        elif msg_type == "clipboard":
            text = str(msg.get("text", ""))
            if text:
                QApplication.clipboard().setText(text)
                self._append_log(f"스마트폰 클립보드 수신 ({len(text)}자)")
        elif msg_type == "file_ack":
            name = str(msg.get("name", ""))
            ok = bool(msg.get("ok", False))
            if ok:
                self._append_log(f"[파일 전송] ✅ 스마트폰 저장 완료: Download/ShareMouse/{name}")
            else:
                err = str(msg.get("error", "알 수 없는 오류"))
                self._append_log(f"[파일 전송] ❌ 스마트폰 저장 실패({name}): {err}")

    def _send_clipboard(self) -> None:
        text = QApplication.clipboard().text()
        if not text:
            self._append_log("PC 클립보드가 비어 있습니다.")
            return
        if self.server.send({"type": "clipboard", "text": text}):
            self._append_log(f"클립보드 전송 완료 ({len(text)}자)")

    def _quit_app(self) -> None:
        self._force_quit = True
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
        # Minimize to system tray when clicking the window X button
        event.ignore()
        self.hide()
        if not self._tray_notified:
            self._tray_notified = True
            self.tray.showMessage(
                "ShareMouse",
                "트레이로 최소화되었습니다. 완전히 종료하려면 트레이 아이콘을 우클릭 후 '종료'를 누르세요.",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )


def main() -> int:
    # Boost process priority slightly so background media playback doesn't starve the mouse hook
    try:
        ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
        kernel32 = ctypes.windll.kernel32
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), ABOVE_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass

    app = QApplication(sys.argv)
    app.setStyleSheet(DARK_QSS)
    win = ShareMouseWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
