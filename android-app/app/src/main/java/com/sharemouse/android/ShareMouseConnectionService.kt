package com.sharemouse.android

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.MediaStore
import android.util.Base64
import android.widget.Toast
import androidx.core.app.NotificationCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.io.BufferedReader
import java.io.File
import java.io.FileOutputStream
import java.io.InputStreamReader
import java.io.OutputStream
import java.io.OutputStreamWriter
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket

/**
 * Foreground service maintaining a low-latency TCP connection to the ShareMouse PC host
 * over USB (127.0.0.1 via ADB reverse), Wi-Fi Direct (P2P IP), or Wi-Fi LAN.
 */
class ShareMouseConnectionService : Service() {

    companion object {
        const val ACTION_CONNECT = "com.sharemouse.android.CONNECT"
        const val ACTION_DISCONNECT = "com.sharemouse.android.DISCONNECT"
        const val EXTRA_HOST = "host"
        const val EXTRA_TRANSPORT = "transport"
        private const val CHANNEL_ID = "sharemouse_connection"
        private const val NOTIF_ID = 1001

        fun startConnect(context: Context, host: String, transport: String) {
            val intent = Intent(context, ShareMouseConnectionService::class.java).apply {
                action = ACTION_CONNECT
                putExtra(EXTRA_HOST, host)
                putExtra(EXTRA_TRANSPORT, transport)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun stopConnect(context: Context) {
            val intent = Intent(context, ShareMouseConnectionService::class.java).apply {
                action = ACTION_DISCONNECT
            }
            context.startService(intent)
        }

        fun discoverLanPc(onFound: (ip: String, name: String) -> Unit, onFail: () -> Unit) {
            CoroutineScope(Dispatchers.IO).launch {
                try {
                    DatagramSocket().use { sock ->
                        sock.broadcast = true
                        sock.soTimeout = 2000
                        val data = ShareMouseEventBus.DISCOVERY_MAGIC.toByteArray(Charsets.UTF_8)
                        val bcast = InetAddress.getByName("255.255.255.255")
                        repeat(2) {
                            sock.send(DatagramPacket(data, data.size, bcast, ShareMouseEventBus.UDP_DISCOVERY_PORT))
                            val buf = ByteArray(512)
                            val pkt = DatagramPacket(buf, buf.size)
                            try {
                                sock.receive(pkt)
                                val json = JSONObject(String(pkt.data, 0, pkt.length, Charsets.UTF_8))
                                if (json.optString("magic") == ShareMouseEventBus.DISCOVERY_MAGIC) {
                                    val ip = pkt.address.hostAddress ?: return@launch
                                    val name = json.optString("name", "Windows PC")
                                    onFound(ip, name)
                                    return@launch
                                }
                            } catch (_: Exception) {
                            }
                        }
                    }
                } catch (_: Exception) {
                }
                onFail()
            }
        }
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mainHandler = Handler(Looper.getMainLooper())
    private var connJob: Job? = null
    private var activeSocket: Socket? = null
    private var activeUdpSocket: DatagramSocket? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private val writerLock = Any()

    @Volatile
    private var activeWriter: OutputStreamWriter? = null
    private var clipboardListener: android.content.ClipboardManager.OnPrimaryClipChangedListener? = null

    private data class IncomingFile(
        val id: String,
        val name: String,
        val uri: Uri?,
        val stream: OutputStream,
        var bytesWritten: Long = 0L
    )

    private var activeIncomingFile: IncomingFile? = null

    fun sendJsonBlocking(obj: JSONObject): Boolean {
        return try {
            synchronized(writerLock) {
                val w = activeWriter ?: return false
                w.write(obj.toString() + "\n")
                w.flush()
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        ShareMouseEventBus.activeConnectionService = this
        clipboardListener = ClipboardSyncManager.registerListener(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_CONNECT -> {
                val host = intent.getStringExtra(EXTRA_HOST) ?: "127.0.0.1"
                val transport = intent.getStringExtra(EXTRA_TRANSPORT) ?: "wifidirect"
                startForeground(NOTIF_ID, buildNotification("PC 연결 시도 중 ($host)..."))
                connectLoop(host, transport)
            }
            ACTION_DISCONNECT -> {
                disconnectNow()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        ClipboardSyncManager.unregisterListener(this, clipboardListener)
        clipboardListener = null
        if (ShareMouseEventBus.activeConnectionService === this) {
            ShareMouseEventBus.activeConnectionService = null
        }
        disconnectNow()
        scope.cancel()
        super.onDestroy()
    }

    private fun acquireLowLatencyWifiLock() {
        try {
            if (wifiLock?.isHeld == true) return
            val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager ?: return
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                @Suppress("DEPRECATION")
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            wifiLock = wm.createWifiLock(mode, "ShareMouse:LowLatency").apply {
                setReferenceCounted(false)
                acquire()
            }
        } catch (_: Exception) {
        }
    }

    private fun releaseWifiLock() {
        try {
            if (wifiLock?.isHeld == true) {
                wifiLock?.release()
            }
        } catch (_: Exception) {
        }
        wifiLock = null
    }

    private fun disconnectNow() {
        connJob?.cancel()
        connJob = null
        try {
            activeSocket?.close()
        } catch (_: Exception) {
        }
        activeSocket = null
        try {
            activeUdpSocket?.close()
        } catch (_: Exception) {
        }
        activeUdpSocket = null
        releaseWifiLock()
        ShareMouseEventBus.connectionState.value = ConnectionState(
            connected = false,
            statusText = "연결 안 됨"
        )
    }

    private fun connectLoop(host: String, transport: String) {
        connJob?.cancel()
        connJob = scope.launch {
            val label = when (transport) {
                "usb" -> "USB 유선"
                "wifidirect" -> "Wi-Fi Direct"
                else -> "Wi-Fi LAN"
            }

            while (isActive) {
                ShareMouseEventBus.connectionState.value = ConnectionState(
                    connected = false,
                    transport = transport,
                    host = host,
                    statusText = "$label 연결 시도 중 ($host)..."
                )
                ShareMouseEventBus.log("[$label] PC 접속 시도: $host:${ShareMouseEventBus.TCP_PORT}")

                var socket: Socket? = null
                var udpSock: DatagramSocket? = null
                var udpJob: Job? = null
                try {
                    socket = connectSmart(host, transport)
                    activeSocket = socket
                    acquireLowLatencyWifiLock()

                    // Open UDP fast-path socket for zero-HoL-blocking mouse_move packets
                    var udpPort = 0
                    try {
                        udpSock = DatagramSocket().apply {
                            try {
                                trafficClass = 0x10
                            } catch (_: Exception) {
                            }
                        }
                        activeUdpSocket = udpSock
                        udpPort = udpSock.localPort
                        // Send 1 tiny punch packet to PC's UDP port so stateful firewalls allow return packets
                        try {
                            val punch = "P".toByteArray(Charsets.US_ASCII)
                            udpSock.send(
                                DatagramPacket(
                                    punch,
                                    punch.size,
                                    InetAddress.getByName(host),
                                    ShareMouseEventBus.UDP_DISCOVERY_PORT
                                )
                            )
                        } catch (_: Exception) {
                        }
                        val uSock = udpSock
                        udpJob = launch(Dispatchers.IO) {
                            val buf = ByteArray(64)
                            val pkt = DatagramPacket(buf, buf.size)
                            while (isActive && !uSock.isClosed) {
                                try {
                                    uSock.receive(pkt)
                                    val len = pkt.length
                                    if (len >= 5 && buf[0] == 'M'.code.toByte() && buf[1] == ' '.code.toByte()) {
                                        // Parse "M <dx> <dy>" with zero JSON / regex overhead
                                        var idx = 2
                                        var sign = 1
                                        if (idx < len && buf[idx] == '-'.code.toByte()) {
                                            sign = -1
                                            idx++
                                        }
                                        var dx = 0
                                        while (idx < len && buf[idx] != ' '.code.toByte()) {
                                            dx = dx * 10 + (buf[idx] - '0'.code.toByte())
                                            idx++
                                        }
                                        dx *= sign
                                        idx++ // skip space
                                        sign = 1
                                        if (idx < len && buf[idx] == '-'.code.toByte()) {
                                            sign = -1
                                            idx++
                                        }
                                        var dy = 0
                                        while (idx < len) {
                                            val b = buf[idx]
                                            if (b < '0'.code.toByte() || b > '9'.code.toByte()) break
                                            dy = dy * 10 + (b - '0'.code.toByte())
                                            idx++
                                        }
                                        dy *= sign
                                        if (dx != 0 || dy != 0) {
                                            ShareMouseEventBus.activeAccessibilityService?.postFastMouseMove(dx, dy)
                                        }
                                    }
                                } catch (_: Exception) {
                                    if (uSock.isClosed) break
                                }
                            }
                        }
                    } catch (_: Exception) {
                        udpPort = 0
                    }

                    val writer = OutputStreamWriter(socket.getOutputStream(), Charsets.UTF_8)
                    val reader = BufferedReader(InputStreamReader(socket.getInputStream(), Charsets.UTF_8))
                    synchronized(writerLock) {
                        activeWriter = writer
                    }

                    // Send Android hello with real display metrics + UDP fast-path port
                    val dm = resources.displayMetrics
                    val hello = JSONObject().apply {
                        put("type", "hello")
                        put("role", "phone")
                        put("name", Build.MODEL ?: "Android")
                        put("transport", transport)
                        put("width", dm.widthPixels)
                        put("height", dm.heightPixels)
                        if (udpPort > 0) {
                            put("udp_port", udpPort)
                        }
                    }
                    sendJsonBlocking(hello)

                    ShareMouseEventBus.connectionState.value = ConnectionState(
                        connected = true,
                        transport = transport,
                        host = host,
                        statusText = "연결됨 ($label · $host)"
                    )
                    updateNotification("PC 연결됨 ($label)")
                    ShareMouseEventBus.log("[$label] PC 연결 성공!")

                    // Forward outgoing events (e.g., edge_return, clipboard)
                    val sendJob = launch {
                        ShareMouseEventBus.outgoingMessages.collect { outObj ->
                            sendJsonBlocking(outObj)
                        }
                    }

                    // Read incoming mouse/keyboard/clipboard/file events
                    while (isActive) {
                        val line = reader.readLine() ?: break
                        if (line.isBlank()) continue
                        try {
                            val obj = JSONObject(line)
                            when (obj.optString("type")) {
                                "mouse_move" -> {
                                    // Direct zero-SharedFlow fast path into coalesced UI frame handler
                                    val dx = obj.optInt("dx", 0)
                                    val dy = obj.optInt("dy", 0)
                                    if (dx != 0 || dy != 0) {
                                        ShareMouseEventBus.activeAccessibilityService?.postFastMouseMove(dx, dy)
                                    }
                                }
                                "hello" -> {
                                    val pcName = obj.optString("name", "Windows PC")
                                    ShareMouseEventBus.connectionState.value =
                                        ShareMouseEventBus.connectionState.value.copy(
                                            pcName = pcName,
                                            statusText = "연결됨: $pcName ($label)"
                                        )
                                    updateNotification("$pcName 연결됨 ($label)")
                                }
                                "clipboard" -> ClipboardSyncManager.handleIncomingText(this@ShareMouseConnectionService, obj)
                                "clip_bin_start" -> ClipboardSyncManager.handleBinStart(this@ShareMouseConnectionService, obj)
                                "clip_bin_chunk" -> ClipboardSyncManager.handleBinChunk(obj)
                                "clip_bin_end" -> ClipboardSyncManager.handleBinEnd(this@ShareMouseConnectionService, obj)
                                "file_start" -> handleFileStart(obj)
                                "file_chunk" -> handleFileChunk(obj)
                                "file_end" -> handleFileEnd(obj)
                                "mode" -> {
                                    if (obj.optBoolean("active", false) &&
                                        ShareMouseEventBus.activeAccessibilityService == null
                                    ) {
                                        ShareMouseEventBus.log("[경고] 접근성 서비스가 꺼져 있어 마우스 커서를 표시할 수 없습니다. '접근성 설정 열기'에서 켜주세요.")
                                        showToast("⚠️ 접근성 서비스가 꺼져 있어 커서가 보이지 않습니다. 설정에서 ShareMouse 접근성을 켜주세요.")
                                    }
                                    ShareMouseEventBus.incomingMessages.tryEmit(obj)
                                }
                                else -> {
                                    ShareMouseEventBus.incomingMessages.tryEmit(obj)
                                }
                            }
                        } catch (_: Exception) {
                        }
                    }
                    sendJob.cancel()
                } catch (e: Exception) {
                    ShareMouseEventBus.log("[$label] 연결 실패/종료: ${e.message}")
                } finally {
                    synchronized(writerLock) {
                        activeWriter = null
                    }
                    abortIncomingFile()
                    ClipboardSyncManager.abortAllIncoming()
                    udpJob?.cancel()
                    try {
                        udpSock?.close()
                    } catch (_: Exception) {
                    }
                    activeUdpSocket = null
                    try {
                        socket?.close()
                    } catch (_: Exception) {
                    }
                    activeSocket = null
                    releaseWifiLock()
                    ShareMouseEventBus.connectionState.value = ConnectionState(
                        connected = false,
                        transport = transport,
                        host = host,
                        statusText = "재연결 대기 중 ($label)..."
                    )
                    // Notify accessibility overlay to hide cursor on disconnect
                    ShareMouseEventBus.incomingMessages.tryEmit(
                        JSONObject().put("type", "mode").put("active", false)
                    )
                }

                delay(2500)
            }
        }
    }

    private fun showToast(msg: String) {
        mainHandler.post {
            Toast.makeText(applicationContext, msg, Toast.LENGTH_SHORT).show()
        }
    }

    private fun handleFileStart(obj: JSONObject) {
        abortIncomingFile()
        val id = obj.optString("id", "")
        val rawName = obj.optString("name", "file")
        val safeName = rawName.substringAfterLast('/').substringAfterLast('\\').ifBlank { "file" }
        val mime = obj.optString("mime", "application/octet-stream").ifBlank { "application/octet-stream" }

        try {
            val incoming = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, safeName)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/ShareMouse")
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    ?: throw IllegalStateException("MediaStore 파일 생성 실패")
                val os = contentResolver.openOutputStream(uri)
                    ?: throw IllegalStateException("출력 스트림 열기 실패")
                IncomingFile(id = id, name = safeName, uri = uri, stream = os)
            } else {
                @Suppress("DEPRECATION")
                val dir = File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
                    "ShareMouse"
                )
                dir.mkdirs()
                val outFile = File(dir, safeName)
                IncomingFile(id = id, name = safeName, uri = null, stream = FileOutputStream(outFile))
            }
            activeIncomingFile = incoming
            ShareMouseEventBus.log("[파일] 수신 시작: $safeName")
            showToast("📥 파일 받는 중: $safeName")
        } catch (e: Exception) {
            ShareMouseEventBus.log("[파일] 수신 시작 실패($safeName): ${e.message}")
            ShareMouseEventBus.sendToPc(
                JSONObject()
                    .put("type", "file_ack")
                    .put("name", safeName)
                    .put("ok", false)
                    .put("error", e.message ?: "open failed")
            )
        }
    }

    private fun handleFileChunk(obj: JSONObject) {
        val incoming = activeIncomingFile ?: return
        val id = obj.optString("id", "")
        if (id.isNotEmpty() && id != incoming.id) return
        val data = obj.optString("data", "")
        if (data.isEmpty()) return
        try {
            val bytes = Base64.decode(data, Base64.DEFAULT)
            incoming.stream.write(bytes)
            incoming.bytesWritten += bytes.size
        } catch (e: Exception) {
            ShareMouseEventBus.log("[파일] 쓰기 오류(${incoming.name}): ${e.message}")
            abortIncomingFile()
        }
    }

    private fun handleFileEnd(obj: JSONObject) {
        val incoming = activeIncomingFile ?: return
        val id = obj.optString("id", "")
        if (id.isNotEmpty() && id != incoming.id) return
        activeIncomingFile = null

        try {
            incoming.stream.flush()
            incoming.stream.close()
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && incoming.uri != null) {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.IS_PENDING, 0)
                }
                contentResolver.update(incoming.uri, values, null, null)
            }
            ShareMouseEventBus.log("[파일] 저장 완료: Download/ShareMouse/${incoming.name} (${incoming.bytesWritten} bytes)")
            showToast("✅ 저장 완료: Download/ShareMouse/${incoming.name}")
            ShareMouseEventBus.sendToPc(
                JSONObject()
                    .put("type", "file_ack")
                    .put("name", incoming.name)
                    .put("ok", true)
            )
        } catch (e: Exception) {
            ShareMouseEventBus.log("[파일] 저장 마무리 실패(${incoming.name}): ${e.message}")
            ShareMouseEventBus.sendToPc(
                JSONObject()
                    .put("type", "file_ack")
                    .put("name", incoming.name)
                    .put("ok", false)
                    .put("error", e.message ?: "close failed")
            )
        }
    }

    private fun abortIncomingFile() {
        val incoming = activeIncomingFile ?: return
        activeIncomingFile = null
        try {
            incoming.stream.close()
        } catch (_: Exception) {
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && incoming.uri != null) {
            try {
                contentResolver.delete(incoming.uri, null, null)
            } catch (_: Exception) {
            }
        }
    }

    private fun connectSmart(host: String, transport: String): Socket {
        // 1. Try standard connect first (works cleanly on Android 10-16 via kernel subnet routing
        //    without triggering Knox/SELinux bind restrictions)
        try {
            val s = Socket()
            s.tcpNoDelay = true
            try {
                s.trafficClass = 0x10 // IPTOS_LOWDELAY
            } catch (_: Exception) {
            }
            s.connect(InetSocketAddress(host, ShareMouseEventBus.TCP_PORT), 3500)
            return s
        } catch (firstErr: Exception) {
            // 2. If Wi-Fi Direct failed on default route, retry explicitly bound to p2p-wlan0-* IP
            if (transport == "wifidirect") {
                val p2pAddr = findP2pLocalIpv4()
                if (p2pAddr != null) {
                    ShareMouseEventBus.log("[Wi-Fi Direct] P2P 인터페이스 재시도: ${p2pAddr.hostAddress}")
                    val s2 = Socket()
                    s2.tcpNoDelay = true
                    try {
                        s2.trafficClass = 0x10
                    } catch (_: Exception) {
                    }
                    s2.bind(InetSocketAddress(p2pAddr, 0))
                    s2.connect(InetSocketAddress(host, ShareMouseEventBus.TCP_PORT), 3500)
                    return s2
                }
            }
            throw firstErr
        }
    }

    private fun findP2pLocalIpv4(): Inet4Address? {
        return try {
            val interfaces = NetworkInterface.getNetworkInterfaces() ?: return null
            for (nif in interfaces) {
                if (!nif.isUp || nif.isLoopback) continue
                if (nif.name.contains("p2p", ignoreCase = true)) {
                    for (addr in nif.inetAddresses) {
                        if (addr is Inet4Address) return addr
                    }
                }
            }
            null
        } catch (_: Exception) {
            null
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            val ch = NotificationChannel(
                CHANNEL_ID,
                "ShareMouse 연결 상태",
                NotificationManager.IMPORTANCE_LOW
            )
            nm.createNotificationChannel(ch)
        }
    }

    private fun buildNotification(text: String): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val disconnectIntent = PendingIntent.getService(
            this,
            1,
            Intent(this, ShareMouseConnectionService::class.java).apply {
                action = ACTION_DISCONNECT
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("ShareMouse")
            .setContentText(text)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentIntent(openIntent)
            .addAction(android.R.drawable.ic_menu_close_clear_cancel, "연결 끊기", disconnectIntent)
            .setOngoing(true)
            .build()
    }

    private fun updateNotification(text: String) {
        val nm = getSystemService(NotificationManager::class.java)
        nm.notify(NOTIF_ID, buildNotification(text))
    }
}
