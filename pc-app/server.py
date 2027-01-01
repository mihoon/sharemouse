"""Low-latency TCP server + UDP discovery responder for ShareMouse PC host."""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from protocol import (
    DEFAULT_TCP_PORT,
    DEFAULT_UDP_DISCOVERY_PORT,
    DISCOVERY_MAGIC,
    decode_message,
    encode_message,
)


@dataclass
class ConnectedClient:
    name: str = "Android"
    transport: str = "unknown"  # "usb" | "wifidirect" | "lan"
    remote_ip: str = ""
    width: int = 1080
    height: int = 2400


class ShareMouseServer:
    """Accepts Android companion connections over USB (loopback), Wi-Fi Direct, or LAN."""

    def __init__(
        self,
        tcp_port: int = DEFAULT_TCP_PORT,
        udp_port: int = DEFAULT_UDP_DISCOVERY_PORT,
        on_client_connected: Callable[[ConnectedClient], None] | None = None,
        on_client_disconnected: Callable[[], None] | None = None,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._tcp_port = tcp_port
        self._udp_port = udp_port
        self._on_client_connected = on_client_connected
        self._on_client_disconnected = on_client_disconnected
        self._on_message = on_message
        self._on_log = on_log

        self._stop_event = threading.Event()
        self._tcp_sock: socket.socket | None = None
        self._udp_sock: socket.socket | None = None
        self._tcp_thread: threading.Thread | None = None
        self._udp_thread: threading.Thread | None = None

        self._client_lock = threading.Lock()
        self._client_sock: socket.socket | None = None
        self._client_info: ConnectedClient | None = None
        self._client_udp_addr: tuple[str, int] | None = None

        # Non-blocking outbound queue + ~120Hz mouse_move delta coalescing
        self._send_cond = threading.Condition()
        self._pending_dx = 0
        self._pending_dy = 0
        self._pending_events: list[dict[str, Any]] = []
        self._send_thread: threading.Thread | None = None

    @property
    def is_connected(self) -> bool:
        with self._client_lock:
            return self._client_sock is not None

    @property
    def client_info(self) -> ConnectedClient | None:
        with self._client_lock:
            return self._client_info

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(f"[Server] {msg}")

    def start(self) -> None:
        self._stop_event.clear()

        self._tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp_sock.bind(("0.0.0.0", self._tcp_port))
        self._tcp_sock.listen(4)
        self._tcp_sock.settimeout(1.0)

        self._tcp_thread = threading.Thread(target=self._accept_loop, daemon=True, name="TcpAcceptLoop")
        self._tcp_thread.start()

        self._udp_thread = threading.Thread(target=self._udp_discovery_loop, daemon=True, name="UdpDiscovery")
        self._udp_thread.start()

        self._send_thread = threading.Thread(target=self._send_loop, daemon=True, name="TcpSendLoop")
        self._send_thread.start()

        self._log(f"서버 시작됨 (TCP :{self._tcp_port}, UDP 검색 :{self._udp_port})")

    def stop(self) -> None:
        self._stop_event.set()
        with self._send_cond:
            self._pending_dx = 0
            self._pending_dy = 0
            self._pending_events.clear()
            self._send_cond.notify_all()
        self._close_client()
        for sock in (self._tcp_sock, self._udp_sock):
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
        self._tcp_sock = None
        self._udp_sock = None

    def send(self, msg: dict[str, Any]) -> bool:
        """Queue a message for non-blocking low-latency delivery (coalesces mouse_move)."""
        with self._client_lock:
            if not self._client_sock:
                return False

        msg_type = msg.get("type")
        with self._send_cond:
            if msg_type == "mouse_move":
                self._pending_dx += int(msg.get("dx", 0))
                self._pending_dy += int(msg.get("dy", 0))
            else:
                # Flush accumulated mouse movement before any click/wheel/key so position is exact
                if self._pending_dx != 0 or self._pending_dy != 0:
                    self._pending_events.append(
                        {"type": "mouse_move", "dx": self._pending_dx, "dy": self._pending_dy}
                    )
                    self._pending_dx = 0
                    self._pending_dy = 0
                self._pending_events.append(msg)
            self._send_cond.notify()
        return True

    def _send_loop(self) -> None:
        """Flush events immediately over TCP with zero artificial sleep.

        Any mouse_move deltas that arrive while a previous sendall() is in flight
        automatically coalesce into a single packet (natural backpressure, no 15.6ms
        Windows timer stall and no UDP packet drops on Wi-Fi Direct).
        """
        while not self._stop_event.is_set():
            batch: list[bytes] = []
            with self._send_cond:
                while (
                    not self._stop_event.is_set()
                    and not self._pending_events
                    and self._pending_dx == 0
                    and self._pending_dy == 0
                ):
                    self._send_cond.wait(timeout=0.1)

                if self._stop_event.is_set():
                    break

                if self._pending_events:
                    for ev in self._pending_events:
                        batch.append(encode_message(ev))
                    self._pending_events.clear()

                if self._pending_dx != 0 or self._pending_dy != 0:
                    batch.append(
                        encode_message(
                            {"type": "mouse_move", "dx": self._pending_dx, "dy": self._pending_dy}
                        )
                    )
                    self._pending_dx = 0
                    self._pending_dy = 0

            if not batch:
                continue

            payload = b"".join(batch)
            with self._client_lock:
                sock = self._client_sock
            if sock:
                try:
                    sock.sendall(payload)
                except OSError:
                    pass

    def _close_client(self) -> None:
        had_client = False
        with self._client_lock:
            if self._client_sock:
                had_client = True
                try:
                    self._client_sock.close()
                except Exception:
                    pass
                self._client_sock = None
                self._client_info = None
                self._client_udp_addr = None
        if had_client and self._on_client_disconnected:
            self._on_client_disconnected()

    def _infer_transport(self, remote_ip: str, reported: str) -> str:
        if reported in ("usb", "wifidirect", "lan"):
            return reported
        if remote_ip.startswith("127."):
            return "usb"
        if remote_ip.startswith("192.168.137.") or remote_ip.startswith("192.168.49."):
            return "wifidirect"
        return "lan"

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set() and self._tcp_sock:
            try:
                conn, addr = self._tcp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                conn.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x10)
            except OSError:
                pass
            remote_ip = addr[0]
            self._log(f"클라이언트 접속: {remote_ip}:{addr[1]}")

            # Replace any previous client cleanly
            self._close_client()
            info = ConnectedClient(
                name="Android",
                transport=self._infer_transport(remote_ip, ""),
                remote_ip=remote_ip,
            )
            with self._client_lock:
                self._client_sock = conn
                self._client_info = info

            # Send PC hello immediately
            self.send(
                {
                    "type": "hello",
                    "role": "pc",
                    "name": socket.gethostname(),
                    "version": 1,
                }
            )

            threading.Thread(
                target=self._client_recv_loop,
                args=(conn, remote_ip),
                daemon=True,
                name="ClientRecvLoop",
            ).start()

            if self._on_client_connected:
                self._on_client_connected(info)

    def _client_recv_loop(self, conn: socket.socket, remote_ip: str) -> None:
        buf = b""
        conn.settimeout(5.0)
        try:
            while not self._stop_event.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    msg = decode_message(line)
                    if not msg:
                        continue
                    msg_type = msg.get("type")
                    if msg_type == "hello":
                        udp_port = int(msg.get("udp_port", 0) or 0)
                        with self._client_lock:
                            if self._client_info:
                                self._client_info.name = str(msg.get("name", "Android"))
                                self._client_info.width = int(msg.get("width", 1080))
                                self._client_info.height = int(msg.get("height", 2400))
                                self._client_info.transport = self._infer_transport(
                                    remote_ip, str(msg.get("transport", ""))
                                )
                                if udp_port > 0:
                                    self._client_udp_addr = (remote_ip, udp_port)
                                updated = ConnectedClient(
                                    name=self._client_info.name,
                                    transport=self._client_info.transport,
                                    remote_ip=self._client_info.remote_ip,
                                    width=self._client_info.width,
                                    height=self._client_info.height,
                                )
                        if self._on_client_connected:
                            self._on_client_connected(updated)
                        udp_info = f", UDP :{udp_port}" if udp_port > 0 else ""
                        self._log(
                            f"기기 핸드셰이크 완료: {updated.name} ({updated.transport}, {updated.width}x{updated.height}{udp_info})"
                        )
                    elif msg_type == "ping":
                        self.send({"type": "pong", "ts": msg.get("ts", time.time())})
                    elif self._on_message:
                        self._on_message(msg)
        except OSError:
            pass
        finally:
            with self._client_lock:
                is_current = self._client_sock is conn
            if is_current:
                self._log(f"클라이언트 연결 종료: {remote_ip}")
                self._close_client()
            else:
                try:
                    conn.close()
                except Exception:
                    pass

    def _udp_discovery_loop(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x10)
            except OSError:
                pass
            sock.bind(("0.0.0.0", self._udp_port))
            sock.settimeout(1.0)
            self._udp_sock = sock
        except OSError as exc:
            self._log(f"UDP 검색 소켓 바인딩 실패: {exc}")
            return

        hostname = socket.gethostname()
        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break

            if data.decode("utf-8", errors="ignore").strip() == DISCOVERY_MAGIC:
                reply = json.dumps(
                    {"magic": DISCOVERY_MAGIC, "name": hostname, "port": self._tcp_port}
                ).encode("utf-8")
                try:
                    sock.sendto(reply, addr)
                except OSError:
                    pass


def get_local_ipv4_addresses() -> list[str]:
    """Return non-loopback IPv4 addresses on this PC (Wi-Fi, Wi-Fi Direct, Ethernet)."""
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips
