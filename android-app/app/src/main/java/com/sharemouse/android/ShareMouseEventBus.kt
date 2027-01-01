package com.sharemouse.android

import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import org.json.JSONObject

data class ConnectionState(
    val connected: Boolean = false,
    val transport: String = "", // "usb" | "wifidirect" | "lan"
    val host: String = "",
    val pcName: String = "",
    val statusText: String = "연결 안 됨"
)

object ShareMouseEventBus {
    const val TCP_PORT = 27183
    const val UDP_DISCOVERY_PORT = 27184
    const val DISCOVERY_MAGIC = "SHAREMOUSE_DISCOVER_V1"

    val connectionState = MutableStateFlow(ConnectionState())
    val logs = MutableSharedFlow<String>(extraBufferCapacity = 128)
    val incomingMessages = MutableSharedFlow<JSONObject>(extraBufferCapacity = 512)
    val outgoingMessages = MutableSharedFlow<JSONObject>(extraBufferCapacity = 128)

    @Volatile
    var activeImeService: ShareMouseImeService? = null

    @Volatile
    var activeAccessibilityService: ShareMouseAccessibilityService? = null

    @Volatile
    var activeConnectionService: ShareMouseConnectionService? = null

    fun log(msg: String) {
        logs.tryEmit(msg)
    }

    fun sendToPc(obj: JSONObject) {
        outgoingMessages.tryEmit(obj)
    }
}
