package com.sharemouse.android

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.wifi.p2p.WifiP2pDevice
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.google.android.material.button.MaterialButton
import kotlinx.coroutines.launch

class MainActivity : AppCompatActivity() {

    private lateinit var tvConnectionBadge: TextView
    private lateinit var tvAccessibilityStatus: TextView
    private lateinit var tvWifiDirectStatus: TextView
    private lateinit var peerListContainer: LinearLayout
    private lateinit var etManualIp: EditText
    private lateinit var tvLog: TextView

    private lateinit var wifiDirect: WifiDirectManager

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { results ->
        val denied = results.filterValues { !it }.keys
        if (denied.isEmpty()) {
            ShareMouseEventBus.log("필수 권한이 모두 허용되었습니다.")
        } else {
            ShareMouseEventBus.log("일부 권한 거부됨: ${denied.joinToString()}")
        }
    }

    private val pickFilesLauncher = registerForActivityResult(
        ActivityResultContracts.OpenMultipleDocuments()
    ) { uris ->
        if (!uris.isNullOrEmpty()) {
            ClipboardSyncManager.sendSharedUrisToPc(applicationContext, uris)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        tvConnectionBadge = findViewById(R.id.tvConnectionBadge)
        tvAccessibilityStatus = findViewById(R.id.tvAccessibilityStatus)
        tvWifiDirectStatus = findViewById(R.id.tvWifiDirectStatus)
        peerListContainer = findViewById(R.id.peerListContainer)
        etManualIp = findViewById(R.id.etManualIp)
        tvLog = findViewById(R.id.tvLog)

        wifiDirect = WifiDirectManager(
            context = this,
            onPeersUpdated = { peers -> runOnUiThread { renderPeers(peers) } },
            onStatusChanged = { status -> runOnUiThread { tvWifiDirectStatus.text = status } },
            onPeerIpReady = { pcIp ->
                runOnUiThread {
                    etManualIp.setText(pcIp)
                    ShareMouseConnectionService.startConnect(this, pcIp, "wifidirect")
                }
            }
        )

        findViewById<Button>(R.id.btnOpenAccessibility).setOnClickListener {
            startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS))
        }

        findViewById<Button>(R.id.btnSelectIme).setOnClickListener {
            val imm = getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager
            val enabled = imm.enabledInputMethodList.any { it.packageName == packageName }
            if (!enabled) {
                ShareMouseEventBus.log("[키보드] 먼저 시스템 설정에서 'ShareMouse PC 키보드'를 켠 뒤 다시 눌러 선택하세요.")
                startActivity(Intent(Settings.ACTION_INPUT_METHOD_SETTINGS))
            } else {
                imm.showInputMethodPicker()
            }
        }

        findViewById<Button>(R.id.btnDiscoverP2p).setOnClickListener {
            ensurePermissions()
            wifiDirect.discoverPeers()
        }

        findViewById<Button>(R.id.btnDisconnectP2p).setOnClickListener {
            wifiDirect.disconnectGroup()
        }

        findViewById<Button>(R.id.btnDiscoverLan).setOnClickListener {
            ShareMouseEventBus.log("[LAN] 같은 Wi-Fi 네트워크에서 PC 검색 중...")
            ShareMouseConnectionService.discoverLanPc(
                onFound = { ip, name ->
                    runOnUiThread {
                        ShareMouseEventBus.log("[LAN] PC 발견: $name ($ip)")
                        etManualIp.setText(ip)
                        ShareMouseConnectionService.startConnect(this, ip, "lan")
                    }
                },
                onFail = {
                    runOnUiThread {
                        ShareMouseEventBus.log("[LAN] PC를 찾지 못했습니다. PC 앱이 실행 중인지 확인하세요.")
                    }
                }
            )
        }

        findViewById<Button>(R.id.btnConnectIp).setOnClickListener {
            val ip = etManualIp.text.toString().trim()
            if (ip.isNotEmpty()) {
                val transport = if (ip.startsWith("192.168.137.") || ip.startsWith("192.168.49.")) {
                    "wifidirect"
                } else {
                    "lan"
                }
                ShareMouseConnectionService.startConnect(this, ip, transport)
            }
        }

        findViewById<Button>(R.id.btnDisconnect).setOnClickListener {
            ShareMouseConnectionService.stopConnect(this)
        }

        findViewById<Button>(R.id.btnSendClipboard).setOnClickListener {
            ClipboardSyncManager.syncFromAndroid(this, force = true)
        }

        findViewById<Button>(R.id.btnCheckUpdate).setOnClickListener {
            AutoUpdater.checkForUpdate(this, silentIfUpToDate = false)
        }

        findViewById<Button>(R.id.btnPickFilesToPc).setOnClickListener {
            pickFilesLauncher.launch(arrayOf("*/*"))
        }

        observeBus()
        ensurePermissions()
        AutoUpdater.checkForUpdate(this, silentIfUpToDate = true)
    }

    override fun onResume() {
        super.onResume()
        wifiDirect.start()
        refreshAccessibilityStatus()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus && ShareMouseEventBus.connectionState.value.connected) {
            ClipboardSyncManager.syncFromAndroid(this, force = false)
        }
    }

    override fun onPause() {
        super.onPause()
        wifiDirect.stop()
    }

    private fun refreshAccessibilityStatus() {
        val enabled = ShareMouseEventBus.activeAccessibilityService != null
        if (enabled) {
            tvAccessibilityStatus.text = "접근성 보조 모드: 켜짐 ✓ (ADB 없이도 제어 가능)"
            tvAccessibilityStatus.setTextColor(Color.parseColor("#6EE7B7"))
        } else {
            tvAccessibilityStatus.text = "접근성 보조 모드: 꺼짐 — PC에서 무선 ADB로 연결하거나 접근성을 켜서 제어할 수 있습니다."
            tvAccessibilityStatus.setTextColor(Color.parseColor("#94A3B8"))
        }
    }

    private fun renderPeers(peers: List<WifiP2pDevice>) {
        peerListContainer.removeAllViews()
        if (peers.isEmpty()) {
            val empty = TextView(this).apply {
                text = "검색된 Wi-Fi Direct 기기가 없습니다. PC에서 ShareMouse가 실행 중인지 확인하세요."
                setTextColor(Color.parseColor("#94A3B8"))
                textSize = 12f
                setPadding(4, 6, 4, 6)
            }
            peerListContainer.addView(empty)
            return
        }

        for (device in peers) {
            val statusStr = when (device.status) {
                WifiP2pDevice.CONNECTED -> "연결됨"
                WifiP2pDevice.INVITED -> "초대 중"
                WifiP2pDevice.AVAILABLE -> "연결 가능"
                else -> "대기"
            }
            val btn = MaterialButton(this).apply {
                text = "${device.deviceName.ifBlank { device.deviceAddress }} ($statusStr) — 터치하여 연결"
                isAllCaps = false
                setOnClickListener { wifiDirect.connectToPeer(device) }
            }
            peerListContainer.addView(btn)
        }
    }

    private fun observeBus() {
        lifecycleScope.launch {
            ShareMouseEventBus.connectionState.collect { st ->
                tvConnectionBadge.text = st.statusText
                if (st.connected) {
                    tvConnectionBadge.setBackgroundColor(Color.parseColor("#064E3B"))
                    tvConnectionBadge.setTextColor(Color.parseColor("#6EE7B7"))
                } else {
                    tvConnectionBadge.setBackgroundColor(Color.parseColor("#1E293B"))
                    tvConnectionBadge.setTextColor(Color.parseColor("#94A3B8"))
                }
            }
        }
        lifecycleScope.launch {
            ShareMouseEventBus.logs.collect { line ->
                tvLog.append("$line\n")
            }
        }
    }

    private fun ensurePermissions() {
        val needed = mutableListOf<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.NEARBY_WIFI_DEVICES)
                != PackageManager.PERMISSION_GRANTED
            ) {
                needed.add(Manifest.permission.NEARBY_WIFI_DEVICES)
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED
            ) {
                needed.add(Manifest.permission.POST_NOTIFICATIONS)
            }
        } else {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION)
                != PackageManager.PERMISSION_GRANTED
            ) {
                needed.add(Manifest.permission.ACCESS_FINE_LOCATION)
            }
        }
        if (needed.isNotEmpty()) {
            permissionLauncher.launch(needed.toTypedArray())
        }
    }
}
