package com.sharemouse.android

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.widget.Toast

/**
 * Transparent Share Target so the user can tap "Share -> ShareMouse (PC 클립보드 복사)"
 * from My Files (APK/PDF/ZIP), Gallery, Chrome, etc. to copy files/images/text directly
 * onto the Windows PC clipboard for immediate Ctrl+V pasting.
 */
class ShareToPcClipboardActivity : Activity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        handleShareIntent(intent)
        finish()
    }

    private fun handleShareIntent(intent: Intent?) {
        if (intent == null) return
        if (!ShareMouseEventBus.connectionState.value.connected) {
            Toast.makeText(
                applicationContext,
                "⚠️ PC에 연결되어 있지 않습니다. ShareMouse를 먼저 연결해 주세요.",
                Toast.LENGTH_SHORT
            ).show()
            return
        }

        val action = intent.action
        val uris = mutableListOf<Uri>()

        when (action) {
            Intent.ACTION_SEND -> {
                val streamUri = getUriExtraCompat(intent, Intent.EXTRA_STREAM)
                if (streamUri != null) {
                    uris.add(streamUri)
                } else {
                    val text = intent.getStringExtra(Intent.EXTRA_TEXT)
                    if (!text.isNullOrEmpty()) {
                        ClipboardSyncManager.sendTextToPc(applicationContext, text, force = true)
                        return
                    }
                }
            }
            Intent.ACTION_SEND_MULTIPLE -> {
                val list = getUriListExtraCompat(intent, Intent.EXTRA_STREAM)
                if (list != null) {
                    uris.addAll(list)
                }
            }
        }

        // Fallback to ClipData if EXTRA_STREAM was empty
        if (uris.isEmpty()) {
            val clip = intent.clipData
            if (clip != null) {
                for (i in 0 until clip.itemCount) {
                    clip.getItemAt(i).uri?.let { uris.add(it) }
                }
            }
        }

        if (uris.isNotEmpty()) {
            ClipboardSyncManager.sendSharedUrisToPc(applicationContext, uris, intent.type)
        } else {
            Toast.makeText(applicationContext, "공유할 파일이나 텍스트를 찾을 수 없습니다.", Toast.LENGTH_SHORT).show()
        }
    }

    @Suppress("DEPRECATION")
    private fun getUriExtraCompat(intent: Intent, key: String): Uri? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(key, Uri::class.java)
        } else {
            intent.getParcelableExtra(key)
        }
    }

    @Suppress("DEPRECATION")
    private fun getUriListExtraCompat(intent: Intent, key: String): ArrayList<Uri>? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableArrayListExtra(key, Uri::class.java)
        } else {
            intent.getParcelableArrayListExtra(key)
        }
    }
}
