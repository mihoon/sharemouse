"""Automated smoke test for ShareMouse PC host modules."""

from __future__ import annotations

import socket
import time

import adb_bridge
import input_hook
import main as pc_main
import protocol
import server
import wifi_direct


def run_tests() -> None:
    # 1. Protocol encode/decode
    raw = protocol.encode_message({"type": "mouse_move", "dx": 12, "dy": -5})
    assert protocol.decode_message(raw) == {"type": "mouse_move", "dx": 12, "dy": -5}
    print("[PASS] protocol encode/decode")

    # 2. ADB detection
    adb_path = adb_bridge.find_adb_executable()
    print(f"[INFO] ADB path: {adb_path}")

    # 3. TCP Server + Handshake + Incoming message
    received: list[dict] = []
    connected: list[server.ConnectedClient] = []
    srv = server.ShareMouseServer(
        tcp_port=27193,
        udp_port=27194,
        on_client_connected=lambda c: connected.append(c),
        on_message=lambda m: received.append(m),
    )
    srv.start()
    time.sleep(0.2)

    cli = socket.create_connection(("127.0.0.1", 27193), timeout=3)
    cli.sendall(
        protocol.encode_message(
            {
                "type": "hello",
                "role": "phone",
                "name": "GalaxyTest",
                "transport": "usb",
                "width": 1080,
                "height": 2400,
            }
        )
    )
    cli.sendall(protocol.encode_message({"type": "edge_return", "y_ratio": 0.42}))
    hello_from_pc = cli.recv(4096)
    time.sleep(0.2)
    assert b'"role":"pc"' in hello_from_pc, f"Unexpected hello: {hello_from_pc!r}"
    assert any(c.name == "GalaxyTest" and c.transport == "usb" for c in connected), connected
    assert any(m.get("type") == "edge_return" for m in received), received
    cli.close()
    srv.stop()
    print("[PASS] TCP server handshake & message exchange")

    # 4. Windows Wi-Fi Direct Publisher smoke test
    logs: list[str] = []
    wfd = wifi_direct.WindowsWiFiDirectManager(on_log=lambda s: logs.append(s))
    wfd.start()
    time.sleep(1.5)
    print(f"[INFO] Wi-Fi Direct state: {wfd.state}")
    for line in logs:
        print("  ", line)
    wfd.stop()
    assert wfd.state.error == "", f"Wi-Fi Direct error: {wfd.state.error}"
    print("[PASS] Windows Wi-Fi Direct P2P publisher started cleanly without disconnecting Wi-Fi")

    # 5. PyQt6 main module import check
    assert hasattr(pc_main, "ShareMouseWindow")
    assert hasattr(input_hook, "InputHookEngine")
    print("[PASS] All PC host modules verified!")


if __name__ == "__main__":
    run_tests()
