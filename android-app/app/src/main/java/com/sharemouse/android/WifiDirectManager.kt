package com.sharemouse.android

import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.NetworkInfo
import android.net.wifi.WpsInfo
import android.net.wifi.p2p.WifiP2pConfig
import android.net.wifi.p2p.WifiP2pDevice
import android.net.wifi.p2p.WifiP2pInfo
import android.net.wifi.p2p.WifiP2pManager
import android.os.Build
import android.os.Looper
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.NetworkInterface

/**
 * Manages Android Wi-Fi Direct (P2P) connections via WifiP2pManager.
 *
 * Uses Android's concurrent P2P virtual interface (p2p-wlan0-0), so the phone's
 * existing Wi-Fi router connection (wlan0) stays connected with full internet access!
 */
class WifiDirectManager(
    private val context: Context,
    private val onPeersUpdated: (List<WifiP2pDevice>) -> Unit,
    private val onStatusChanged: (String) -> Unit,
    private val onPeerIpReady: (String) -> Unit
) {
    private val manager: WifiP2pManager? =
        context.getSystemService(Context.WIFI_P2P_SERVICE) as? WifiP2pManager
    private var channel: WifiP2pManager.Channel? = null
    private var registered = false

    private val intentFilter = IntentFilter().apply {
        addAction(WifiP2pManager.WIFI_P2P_STATE_CHANGED_ACTION)
        addAction(WifiP2pManager.WIFI_P2P_PEERS_CHANGED_ACTION)
        addAction(WifiP2pManager.WIFI_P2P_CONNECTION_CHANGED_ACTION)
        addAction(WifiP2pManager.WIFI_P2P_THIS_DEVICE_CHANGED_ACTION)
    }

    private val receiver = object : BroadcastReceiver() {
        @SuppressLint("MissingPermission")
        override fun onReceive(ctx: Context, intent: Intent) {
            when (intent.action) {
                WifiP2pManager.WIFI_P2P_STATE_CHANGED_ACTION -> {
                    val state = intent.getIntExtra(WifiP2pManager.EXTRA_WIFI_STATE, -1)
                    if (state == WifiP2pManager.WIFI_P2P_STATE_ENABLED) {
                        onStatusChanged("Wi-Fi Direct 준비됨 (기존 Wi-Fi 유지 모드)")
                    } else {
                        onStatusChanged("Wi-Fi가 꺼져 있습니다. Wi-Fi를 켜주세요.")
                    }
                }

                WifiP2pManager.WIFI_P2P_PEERS_CHANGED_ACTION -> {
                    val ch = channel ?: return
                    try {
                        manager?.requestPeers(ch) { peerList ->
                            val list = peerList.deviceList.toList()
                            onPeersUpdated(list)
                        }
                    } catch (e: SecurityException) {
                        ShareMouseEventBus.log("[Wi-Fi Direct] 주변 기기 권한 필요: ${e.message}")
                    }
                }

                WifiP2pManager.WIFI_P2P_CONNECTION_CHANGED_ACTION -> {
                    val ch = channel ?: return
                    @Suppress("DEPRECATION")
                    val netInfo = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                        intent.getParcelableExtra(WifiP2pManager.EXTRA_NETWORK_INFO, NetworkInfo::class.java)
                    } else {
                        intent.getParcelableExtra(WifiP2pManager.EXTRA_NETWORK_INFO)
                    }

                    if (netInfo?.isConnected == true) {
                        manager?.requestConnectionInfo(ch) { info: WifiP2pInfo? ->
                            if (info != null && info.groupFormed) {
                                handleGroupFormed(info)
                            }
                        }
                    } else {
                        onStatusChanged("Wi-Fi Direct 연결 대기 중 (기존 Wi-Fi 정상 유지)")
                    }
                }
            }
        }
    }

    fun start() {
        if (manager == null) {
            onStatusChanged("이 기기는 Wi-Fi Direct를 지원하지 않습니다.")
            return
        }
        if (channel == null) {
            channel = manager.initialize(context, Looper.getMainLooper(), null)
        }
        if (!registered) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                context.registerReceiver(receiver, intentFilter, Context.RECEIVER_EXPORTED)
            } else {
                @Suppress("UnspecifiedRegisterReceiverFlag")
                context.registerReceiver(receiver, intentFilter)
            }
            registered = true
        }
    }

    fun stop() {
        if (registered) {
            try {
                context.unregisterReceiver(receiver)
            } catch (_: Exception) {
            }
            registered = false
        }
    }

    @SuppressLint("MissingPermission")
    fun discoverPeers() {
        val m = manager ?: return
        val ch = channel ?: return
        onStatusChanged("주변 Wi-Fi Direct PC 검색 중...")
        ShareMouseEventBus.log("[Wi-Fi Direct] 주변 PC 검색 시작")
        try {
            m.discoverPeers(ch, object : WifiP2pManager.ActionListener {
                override fun onSuccess() {
                    ShareMouseEventBus.log("[Wi-Fi Direct] 검색 요청 성공 — 목록 수신 대기 중")
                }

                override fun onFailure(reason: Int) {
                    val msg = "검색 실패 (코드: $reason)"
                    onStatusChanged(msg)
                    ShareMouseEventBus.log("[Wi-Fi Direct] $msg")
                }
            })
        } catch (e: SecurityException) {
            onStatusChanged("주변 Wi-Fi 기기 권한을 허용해주세요.")
            ShareMouseEventBus.log("[Wi-Fi Direct] 권한 오류: ${e.message}")
        }
    }

    @SuppressLint("MissingPermission")
    fun connectToPeer(device: WifiP2pDevice) {
        val m = manager ?: return
        val ch = channel ?: return

        val config = WifiP2pConfig().apply {
            deviceAddress = device.deviceAddress
            wps.setup = WpsInfo.PBC
            // Prefer PC as Group Owner so Android stays client on p2p-wlan0-0
            // while keeping existing wlan0 router Wi-Fi untouched!
            groupOwnerIntent = 0
        }

        onStatusChanged("${device.deviceName} 에 Wi-Fi Direct 연결 중...")
        ShareMouseEventBus.log("[Wi-Fi Direct] 연결 시도: ${device.deviceName} (${device.deviceAddress})")

        try {
            m.connect(ch, config, object : WifiP2pManager.ActionListener {
                override fun onSuccess() {
                    ShareMouseEventBus.log("[Wi-Fi Direct] 연결 요청 전송 완료")
                }

                override fun onFailure(reason: Int) {
                    val msg = "연결 실패 (코드: $reason)"
                    onStatusChanged(msg)
                    ShareMouseEventBus.log("[Wi-Fi Direct] $msg")
                }
            })
        } catch (e: SecurityException) {
            onStatusChanged("주변 Wi-Fi 기기 권한을 허용해주세요.")
        }
    }

    fun disconnectGroup() {
        val m = manager ?: return
        val ch = channel ?: return
        m.removeGroup(ch, object : WifiP2pManager.ActionListener {
            override fun onSuccess() {
                onStatusChanged("Wi-Fi Direct 그룹 해제됨")
                ShareMouseEventBus.log("[Wi-Fi Direct] P2P 그룹 해제됨")
            }

            override fun onFailure(reason: Int) {
                ShareMouseEventBus.log("[Wi-Fi Direct] P2P 그룹 해제 응답: $reason")
            }
        })
    }

    private fun handleGroupFormed(info: WifiP2pInfo) {
        val goIp = info.groupOwnerAddress?.hostAddress
        if (!info.isGroupOwner && !goIp.isNullOrBlank()) {
            onStatusChanged("Wi-Fi Direct 연결됨! PC IP: $goIp (기존 Wi-Fi 유지됨)")
            ShareMouseEventBus.log("[Wi-Fi Direct] P2P 연결 성공 (PC GO IP=$goIp) — 기존 Wi-Fi 유지됨")
            onPeerIpReady(goIp)
        } else {
            // If Android became Group Owner, broadcast UDP discovery on the p2p subnet
            onStatusChanged("Wi-Fi Direct 그룹 생성됨 — PC IP 자동 탐색 중...")
            ShareMouseEventBus.log("[Wi-Fi Direct] Android가 GO로 연결됨. P2P 대역에서 PC 탐색 시작...")
            CoroutineScope(Dispatchers.IO).launch {
                val foundIp = discoverPcOnP2pInterface()
                if (foundIp != null) {
                    onStatusChanged("Wi-Fi Direct PC 발견: $foundIp (기존 Wi-Fi 유지됨)")
                    ShareMouseEventBus.log("[Wi-Fi Direct] P2P 대역 PC 발견: $foundIp")
                    onPeerIpReady(foundIp)
                } else {
                    onStatusChanged("Wi-Fi Direct 연결됨 — PC IP를 찾지 못했습니다. 수동 IP를 입력하거나 재시도하세요.")
                    ShareMouseEventBus.log("[Wi-Fi Direct] P2P 대역 UDP 탐색 타임아웃")
                }
            }
        }
    }

    private fun discoverPcOnP2pInterface(): String? {
        return try {
            val p2pBroadcast = findP2pBroadcastAddress() ?: InetAddress.getByName("192.168.49.255")
            DatagramSocket().use { sock ->
                sock.broadcast = true
                sock.soTimeout = 2500
                val payload = ShareMouseEventBus.DISCOVERY_MAGIC.toByteArray(Charsets.UTF_8)
                repeat(3) {
                    sock.send(
                        DatagramPacket(
                            payload,
                            payload.size,
                            p2pBroadcast,
                            ShareMouseEventBus.UDP_DISCOVERY_PORT
                        )
                    )
                    val buf = ByteArray(512)
                    val resp = DatagramPacket(buf, buf.size)
                    try {
                        sock.receive(resp)
                        val text = String(resp.data, 0, resp.length, Charsets.UTF_8)
                        val json = JSONObject(text)
                        if (json.optString("magic") == ShareMouseEventBus.DISCOVERY_MAGIC) {
                            return resp.address.hostAddress
                        }
                    } catch (_: Exception) {
                    }
                }
            }
            null
        } catch (_: Exception) {
            null
        }
    }

    private fun findP2pBroadcastAddress(): InetAddress? {
        val interfaces = NetworkInterface.getNetworkInterfaces() ?: return null
        for (nif in interfaces) {
            if (!nif.isUp || nif.isLoopback) continue
            if (nif.name.contains("p2p", ignoreCase = true)) {
                for (ia in nif.interfaceAddresses) {
                    if (ia.address is Inet4Address && ia.broadcast != null) {
                        return ia.broadcast
                    }
                }
            }
        }
        return null
    }
}
