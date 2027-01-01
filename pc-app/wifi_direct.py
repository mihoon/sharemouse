"""Windows native Wi-Fi Direct (P2P) manager using WinRT.

Uses Windows.Devices.WiFiDirect so that a virtual P2P adapter is created
concurrently alongside the PC's existing Wi-Fi connection without
disconnecting the internet.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from dataclasses import dataclass
from typing import Callable


@dataclass
class WiFiDirectState:
    active: bool = False
    status_text: str = "대기 중"
    device_name: str = ""
    local_ip: str = ""
    remote_ip: str = ""
    connected_peer: str = ""
    error: str = ""


class WindowsWiFiDirectManager:
    """Manages Windows Wi-Fi Direct advertisement and incoming P2P connections."""

    def __init__(
        self,
        on_state_changed: Callable[[WiFiDirectState], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._on_state_changed = on_state_changed
        self._on_log = on_log
        self._state = WiFiDirectState(device_name=socket.gethostname())
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._publisher = None
        self._listener = None
        self._devices: list = []

    @property
    def state(self) -> WiFiDirectState:
        return self._state

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(f"[Wi-Fi Direct] {msg}")

    def _emit_state(self) -> None:
        if self._on_state_changed:
            self._on_state_changed(
                WiFiDirectState(
                    active=self._state.active,
                    status_text=self._state.status_text,
                    device_name=self._state.device_name,
                    local_ip=self._state.local_ip,
                    remote_ip=self._state.remote_ip,
                    connected_peer=self._state.connected_peer,
                    error=self._state.error,
                )
            )

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="WiFiDirectThread")
        self._thread.start()

    def stop(self) -> None:
        if self._loop and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None

    def _run_thread(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._stop_event = asyncio.Event()
        try:
            self._loop.run_until_complete(self._async_main())
        except Exception as exc:
            self._state.active = False
            self._state.error = str(exc)
            self._state.status_text = f"오류: {exc}"
            self._log(f"Wi-Fi Direct 실행 오류: {exc}")
            self._emit_state()
        finally:
            self._loop.close()
            self._loop = None

    async def _async_main(self) -> None:
        try:
            from winrt.windows.devices.wifidirect import (
                WiFiDirectAdvertisementListenStateDiscoverability,
                WiFiDirectAdvertisementPublisher,
                WiFiDirectAdvertisementPublisherStatus,
                WiFiDirectConfigurationMethod,
                WiFiDirectConnectionListener,
                WiFiDirectConnectionParameters,
                WiFiDirectDevice,
            )
        except ImportError as exc:
            self._state.active = False
            self._state.error = "WinRT Wi-Fi Direct 모듈이 설치되어 있지 않습니다."
            self._state.status_text = "WinRT 모듈 없음"
            self._log(f"WinRT import 실패: {exc}")
            self._emit_state()
            return

        publisher = WiFiDirectAdvertisementPublisher()
        self._publisher = publisher

        adv = publisher.advertisement
        # True concurrent Wi-Fi Direct P2P (not legacy hotspot):
        # Keeps existing PC Wi-Fi and Android Wi-Fi connected to their routers!
        adv.is_autonomous_group_owner_enabled = True
        adv.listen_state_discoverability = WiFiDirectAdvertisementListenStateDiscoverability.NORMAL
        try:
            adv.legacy_settings.is_enabled = False
        except Exception:
            pass

        try:
            adv.supported_configuration_methods.clear()
            adv.supported_configuration_methods.append(WiFiDirectConfigurationMethod.PUSH_BUTTON)
            adv.supported_configuration_methods.append(WiFiDirectConfigurationMethod.PROVIDE_PIN)
            adv.supported_configuration_methods.append(WiFiDirectConfigurationMethod.DISPLAY_PIN)
        except Exception:
            pass

        def on_status_changed(sender, args) -> None:
            status = sender.status
            err = args.error
            if status == WiFiDirectAdvertisementPublisherStatus.STARTED:
                self._state.active = True
                self._state.error = ""
                self._state.status_text = "검색 가능 (기존 Wi-Fi 유지됨)"
                self._log(f"Wi-Fi Direct P2P 광고 시작됨 (기기명: {self._state.device_name})")
            elif status == WiFiDirectAdvertisementPublisherStatus.STOPPED:
                self._state.active = False
                self._state.status_text = "중지됨"
                self._log("Wi-Fi Direct P2P 광고 중지됨")
            elif status == WiFiDirectAdvertisementPublisherStatus.ABORTED:
                self._state.active = False
                self._state.error = f"중단됨 ({err})"
                self._state.status_text = f"중단됨 ({err}) - Wi-Fi가 켜져 있는지 확인하세요"
                self._log(f"Wi-Fi Direct 광고 중단: {err}")
            self._emit_state()

        status_token = publisher.add_status_changed(on_status_changed)

        listener = WiFiDirectConnectionListener()
        self._listener = listener

        async def handle_connection_request(dev_id: str, peer_name: str) -> None:
            try:
                self._log(f"스마트폰 Wi-Fi Direct 연결 요청 수락 중: {peer_name}")

                # Close stale P2P handles so reconnection succeeds cleanly
                for old_dev in self._devices:
                    try:
                        old_dev.close()
                    except Exception:
                        pass
                self._devices.clear()

                params = WiFiDirectConnectionParameters()
                params.group_owner_intent = 15  # Prefer Windows as Group Owner
                try:
                    params.preference_ordered_configuration_methods.append(
                        WiFiDirectConfigurationMethod.PUSH_BUTTON
                    )
                except Exception:
                    pass

                wfd_device = await WiFiDirectDevice.from_id_async(dev_id, params)
                if not wfd_device:
                    self._log(f"Wi-Fi Direct 연결 수락 실패: {peer_name}")
                    return

                self._devices.append(wfd_device)
                pairs = wfd_device.get_connection_endpoint_pairs()
                local_ip = ""
                remote_ip = ""
                if pairs and len(pairs) > 0:
                    pair = pairs[0]
                    local_ip = pair.local_host_name.canonical_name if pair.local_host_name else ""
                    remote_ip = pair.remote_host_name.canonical_name if pair.remote_host_name else ""

                self._state.connected_peer = peer_name
                self._state.local_ip = local_ip
                self._state.remote_ip = remote_ip
                self._state.status_text = f"연결됨: {peer_name} ({local_ip})"
                self._log(f"Wi-Fi Direct P2P 연결 완료! PC P2P IP={local_ip}, 폰 IP={remote_ip}")
                self._emit_state()

                def on_conn_status(dev, _event) -> None:
                    self._log(f"Wi-Fi Direct 상태 변경 ({peer_name}): {dev.connection_status}")

                wfd_device.add_connection_status_changed(on_conn_status)
            except Exception as exc:
                self._log(f"연결 요청 처리 중 오류: {exc}")

        def on_connection_requested(_sender, args) -> None:
            # Extract DeviceInformation synchronously before WinRT callback returns!
            try:
                req = args.get_connection_request()
                dev_info = req.device_information
                dev_id = dev_info.id
                peer_name = getattr(dev_info, "name", "") or dev_id
            except Exception as exc:
                self._log(f"연결 요청 정보 읽기 실패: {exc}")
                return
            if self._loop and not self._loop.is_closed():
                asyncio.run_coroutine_threadsafe(
                    handle_connection_request(dev_id, peer_name), self._loop
                )

        conn_token = listener.add_connection_requested(on_connection_requested)

        publisher.start()
        self._log("Wi-Fi Direct P2P 서비스 초기화 완료")

        if self._stop_event:
            await self._stop_event.wait()

        # Cleanup
        try:
            publisher.remove_status_changed(status_token)
        except Exception:
            pass
        try:
            listener.remove_connection_requested(conn_token)
        except Exception:
            pass
        try:
            publisher.stop()
        except Exception:
            pass
        for dev in self._devices:
            try:
                dev.close()
            except Exception:
                pass
        self._devices.clear()
        self._state.active = False
        self._state.connected_peer = ""
        self._state.local_ip = ""
        self._state.remote_ip = ""
        self._state.status_text = "중지됨"
        self._emit_state()
