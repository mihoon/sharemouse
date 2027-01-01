package com.sharemouse.android

import android.content.ClipData
import android.content.ClipDescription
import android.content.ClipboardManager
import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.util.Base64
import android.webkit.MimeTypeMap
import android.widget.Toast
import androidx.core.content.FileProvider
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Bidirectional clipboard sync manager for Android <-> PC (text, images, and files).
 */
object ClipboardSyncManager {

    private const val CHUNK_SIZE = 48 * 1024 // 48 KB raw -> ~64 KB base64 JSON line
    private const val MAX_AUTO_BINARY_BYTES = 50L * 1024L * 1024L // 50 MB
    private const val MAX_RETAINED_BATCHES = 15

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mainHandler = Handler(Looper.getMainLooper())

    @Volatile
    private var lastSentHash: String = ""

    @Volatile
    private var lastRemoteHash: String = ""

    @Volatile
    private var ignoreLocalUntilMs: Long = 0L

    private val sendingBinary = AtomicBoolean(false)

    private data class IncomingClipTransfer(
        val transferId: String,
        val batchId: String,
        val kind: String,
        val name: String,
        val mime: String,
        val clipHash: String,
        val index: Int,
        val total: Int,
        val file: File,
        val stream: FileOutputStream,
        var bytesWritten: Long = 0L
    )

    private data class IncomingClipBatch(
        val batchId: String,
        val kind: String,
        val total: Int,
        val clipHash: String,
        val completed: MutableMap<Int, Pair<File, String>> = mutableMapOf()
    )

    private val activeTransfers = ConcurrentHashMap<String, IncomingClipTransfer>()
    private val batches = ConcurrentHashMap<String, IncomingClipBatch>()

    private fun sha256Prefix(bytes: ByteArray): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
        return digest.take(12).joinToString("") { "%02x".format(it) }
    }

    private fun hashText(text: String): String =
        "text:${sha256Prefix(text.toByteArray(Charsets.UTF_8))}"

    private fun sanitizeFileName(raw: String, fallback: String = "clipboard_file"): String {
        val base = raw.substringAfterLast('/').substringAfterLast('\\').trim()
        val cleaned = base.filter { it !in "<>:\"|?*\u0000" }
        return if (cleaned.isBlank() || cleaned == "." || cleaned == "..") fallback else cleaned
    }

    fun registerListener(context: Context): ClipboardManager.OnPrimaryClipChangedListener? {
        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return null
        val debounced = Runnable { syncFromAndroid(context, force = false) }
        val listener = ClipboardManager.OnPrimaryClipChangedListener {
            if (!ShareMouseEventBus.connectionState.value.connected) return@OnPrimaryClipChangedListener
            if (SystemClock.elapsedRealtime() < ignoreLocalUntilMs) return@OnPrimaryClipChangedListener
            mainHandler.removeCallbacks(debounced)
            mainHandler.postDelayed(debounced, 160L)
        }
        try {
            cm.addPrimaryClipChangedListener(listener)
        } catch (_: Exception) {
            return null
        }
        return listener
    }

    fun unregisterListener(context: Context, listener: ClipboardManager.OnPrimaryClipChangedListener?) {
        if (listener == null) return
        try {
            val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return
            cm.removePrimaryClipChangedListener(listener)
        } catch (_: Exception) {
        }
    }

    /**
     * Triggered after Ctrl+C / Ctrl+X so the target app has a moment to populate the clipboard.
     */
    fun scheduleSyncFromAndroid(context: Context) {
        mainHandler.postDelayed({ syncFromAndroid(context, force = false) }, 180L)
        mainHandler.postDelayed({ syncFromAndroid(context, force = false) }, 480L)
    }

    /**
     * Reads current Android clipboard (URIs for images/files, or plain text) and sends it to PC.
     * Note: On Android 10+, calling this from ShareMouseImeService (when active IME) or
     * MainActivity (when focused) is permitted by the OS.
     */
    fun syncFromAndroid(context: Context, force: Boolean = false) {
        if (!ShareMouseEventBus.connectionState.value.connected) {
            if (force) {
                ShareMouseEventBus.log("[클립보드] PC에 연결되어 있지 않아 전송할 수 없습니다.")
            }
            return
        }
        if (!force && SystemClock.elapsedRealtime() < ignoreLocalUntilMs) {
            return
        }

        val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return
        val clip = try {
            cm.primaryClip
        } catch (_: Exception) {
            null
        }
        if (clip == null || clip.itemCount == 0) {
            if (force) {
                ShareMouseEventBus.log("[클립보드] 스마트폰 클립보드가 비어 있거나 접근할 수 없습니다.")
            }
            return
        }

        // 1. Check for URI items (images or files)
        val uriItems = mutableListOf<Pair<Uri, String>>()
        for (i in 0 until clip.itemCount) {
            val uri = clip.getItemAt(i).uri ?: continue
            // Skip our own FileProvider URIs on automatic sync to prevent echo loops
            if (!force && uri.authority == "${context.packageName}.fileprovider") {
                return
            }
            val mime = resolveMimeType(context, clip.description, uri)
            uriItems.add(uri to mime)
        }

        if (uriItems.isNotEmpty()) {
            sendUriItemsToPc(context.applicationContext, uriItems, force)
            return
        }

        // 2. Fallback to plain text
        val text = clip.getItemAt(0).coerceToText(context)?.toString().orEmpty()
        if (text.isEmpty()) {
            if (force) {
                ShareMouseEventBus.log("[클립보드] 전송할 텍스트/이미지/파일이 없습니다.")
            }
            return
        }

        val digest = hashText(text)
        if (!force && (digest == lastSentHash || digest == lastRemoteHash)) {
            return
        }

        sendTextToPc(context.applicationContext, text, force)
    }

    fun sendTextToPc(appContext: Context, text: String, force: Boolean = true) {
        if (!ShareMouseEventBus.connectionState.value.connected) {
            if (force) ShareMouseEventBus.log("[클립보드] PC에 연결되어 있지 않습니다.")
            return
        }
        val digest = hashText(text)
        val payload = JSONObject()
            .put("type", "clipboard")
            .put("kind", "text")
            .put("text", text)
            .put("hash", digest)

        val conn = ShareMouseEventBus.activeConnectionService
        if (conn != null) {
            scope.launch {
                if (conn.sendJsonBlocking(payload)) {
                    lastSentHash = digest
                    ShareMouseEventBus.log("[클립보드] 스마트폰 → PC 텍스트 전송 (${text.length}자)")
                    if (force) {
                        mainHandler.post {
                            Toast.makeText(appContext, "📋 PC 클립보드에 텍스트 복사됨", Toast.LENGTH_SHORT).show()
                        }
                    }
                }
            }
        } else {
            lastSentHash = digest
            ShareMouseEventBus.sendToPc(payload)
            ShareMouseEventBus.log("[클립보드] 스마트폰 → PC 텍스트 전송 (${text.length}자)")
        }
    }

    fun sendSharedUrisToPc(appContext: Context, uris: List<Uri>, explicitMime: String? = null) {
        if (uris.isEmpty()) return
        if (!ShareMouseEventBus.connectionState.value.connected) {
            mainHandler.post {
                Toast.makeText(appContext, "⚠️ PC에 연결되어 있지 않습니다.", Toast.LENGTH_SHORT).show()
            }
            return
        }
        val uriItems = uris.map { uri ->
            val mime = resolveMimeType(appContext, null, uri).let { resolved ->
                if (resolved == "application/octet-stream" && !explicitMime.isNullOrBlank() && explicitMime != "*/*") {
                    explicitMime
                } else {
                    resolved
                }
            }
            uri to mime
        }
        mainHandler.post {
            Toast.makeText(appContext, "📤 PC 클립보드로 복사 중 (${uris.size}개)...", Toast.LENGTH_SHORT).show()
        }
        sendUriItemsToPc(appContext, uriItems, force = true)
    }

    private fun resolveMimeType(context: Context, desc: ClipDescription?, uri: Uri): String {
        val fromResolver = try {
            context.contentResolver.getType(uri)
        } catch (_: Exception) {
            null
        }
        if (!fromResolver.isNullOrBlank() && fromResolver != "*/*") {
            return fromResolver
        }
        if (desc != null) {
            for (i in 0 until desc.mimeTypeCount) {
                val m = desc.getMimeType(i)
                if (!m.isNullOrBlank() && m != "*/*" && !m.startsWith("text/uri-list")) {
                    return m
                }
            }
        }
        return "application/octet-stream"
    }

    private fun queryDisplayNameAndSize(context: Context, uri: Uri, mime: String, index: Int): Pair<String, Long> {
        var name: String? = null
        var size = -1L
        try {
            context.contentResolver.query(
                uri,
                arrayOf(OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE),
                null,
                null,
                null
            )?.use { cursor ->
                if (cursor.moveToFirst()) {
                    val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    if (nameIdx >= 0) name = cursor.getString(nameIdx)
                    val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
                    if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) size = cursor.getLong(sizeIdx)
                }
            }
        } catch (_: Exception) {
        }
        val ext = MimeTypeMap.getSingleton().getExtensionFromMimeType(mime)
        val fallback = if (mime.startsWith("image/")) {
            "clipboard_image_${System.currentTimeMillis()}.${ext ?: "png"}"
        } else {
            "clipboard_file_$index${if (ext != null) ".$ext" else ""}"
        }
        val safeName = sanitizeFileName(name ?: "", fallback)
        return safeName to size
    }

    private fun sendUriItemsToPc(
        appContext: Context,
        uriItems: List<Pair<Uri, String>>,
        force: Boolean
    ) {
        if (!sendingBinary.compareAndSet(false, true)) {
            if (force) ShareMouseEventBus.log("[클립보드] 이미 파일/이미지 전송이 진행 중입니다.")
            return
        }

        scope.launch {
            try {
                val conn = ShareMouseEventBus.activeConnectionService ?: return@launch
                val metas = uriItems.mapIndexed { idx, (uri, mime) ->
                    val (name, size) = queryDisplayNameAndSize(appContext, uri, mime, idx)
                    Triple(uri, mime, name to size)
                }

                val sigInput = metas.joinToString("\n") { (uri, mime, ns) ->
                    "$uri|$mime|${ns.first}|${ns.second}"
                }
                val digest = "uri:${sha256Prefix(sigInput.toByteArray(Charsets.UTF_8))}"
                if (!force && (digest == lastSentHash || digest == lastRemoteHash)) {
                    return@launch
                }

                val knownTotal = metas.sumOf { (_, _, ns) -> ns.second.coerceAtLeast(0L) }
                if (!force && knownTotal > MAX_AUTO_BINARY_BYTES) {
                    ShareMouseEventBus.log("[클립보드] 복사된 파일이 자동 동기화 한도(50 MB)를 초과합니다.")
                    lastSentHash = digest
                    return@launch
                }

                val batchId = UUID.randomUUID().toString().replace("-", "").take(10)
                val total = metas.size
                val isSingleImage = total == 1 && metas[0].second.startsWith("image/")
                val kind = if (isSingleImage) "image" else "file"

                lastSentHash = digest
                for ((idx, entry) in metas.withIndex()) {
                    val (uri, mime, ns) = entry
                    val (name, size) = ns
                    val transferId = UUID.randomUUID().toString().replace("-", "").take(10)

                    val inputStream = try {
                        appContext.contentResolver.openInputStream(uri)
                    } catch (e: Exception) {
                        ShareMouseEventBus.log("[클립보드] 파일 열기 실패($name): ${e.message}")
                        null
                    } ?: continue

                    inputStream.use { stream ->
                        val startObj = JSONObject()
                            .put("type", "clip_bin_start")
                            .put("id", transferId)
                            .put("batch_id", batchId)
                            .put("kind", kind)
                            .put("name", name)
                            .put("mime", mime)
                            .put("size", size.coerceAtLeast(0L))
                            .put("hash", digest)
                            .put("index", idx)
                            .put("total", total)

                        if (!conn.sendJsonBlocking(startObj)) return@launch

                        val buf = ByteArray(CHUNK_SIZE)
                        var sent = 0L
                        while (true) {
                            val read = stream.read(buf)
                            if (read <= 0) break
                            val b64 = Base64.encodeToString(buf, 0, read, Base64.NO_WRAP)
                            val chunkObj = JSONObject()
                                .put("type", "clip_bin_chunk")
                                .put("id", transferId)
                                .put("data", b64)
                            if (!conn.sendJsonBlocking(chunkObj)) return@launch
                            sent += read
                            delay(1)
                        }

                        val endObj = JSONObject()
                            .put("type", "clip_bin_end")
                            .put("id", transferId)
                            .put("batch_id", batchId)
                            .put("name", name)
                            .put("size", sent)
                            .put("hash", digest)
                        conn.sendJsonBlocking(endObj)
                        val label = if (kind == "image") "이미지" else "파일"
                        ShareMouseEventBus.log("[클립보드] 스마트폰 → PC $label 전송 완료: $name (${sent / 1024} KB)")
                    }
                }
                if (force) {
                    val label = if (kind == "image") "이미지" else "파일 ${total}개"
                    mainHandler.post {
                        Toast.makeText(
                            appContext,
                            "✅ PC 클립보드에 복사됨 ($label) — PC에서 Ctrl+V로 붙여넣기",
                            Toast.LENGTH_SHORT
                        ).show()
                    }
                }
            } catch (e: Exception) {
                ShareMouseEventBus.log("[클립보드] 스마트폰 → PC 전송 오류: ${e.message}")
            } finally {
                sendingBinary.set(false)
            }
        }
    }

    // ------------------------------------------------------------------
    // Incoming clipboard messages (PC -> Android)
    // ------------------------------------------------------------------

    fun handleIncomingText(context: Context, obj: JSONObject) {
        val text = obj.optString("text", "")
        if (text.isEmpty()) return
        val digest = obj.optString("hash", "").ifBlank { hashText(text) }
        if (digest == lastRemoteHash) return

        lastRemoteHash = digest
        lastSentHash = digest
        ignoreLocalUntilMs = SystemClock.elapsedRealtime() + 1500L

        mainHandler.post {
            try {
                val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText("ShareMouse", text))
                ShareMouseEventBus.log("[클립보드] PC → 스마트폰 텍스트 복사됨 (${text.length}자)")
            } catch (e: Exception) {
                ShareMouseEventBus.log("[클립보드] 텍스트 설정 실패: ${e.message}")
            }
        }
    }

    fun handleBinStart(context: Context, obj: JSONObject) {
        val transferId = obj.optString("id", "").ifBlank { UUID.randomUUID().toString().take(10) }
        val batchId = obj.optString("batch_id", "").ifBlank { transferId }
        val kind = obj.optString("kind", "file")
        val rawName = obj.optString("name", "clipboard_file")
        val fallback = if (kind == "image") "clipboard_image.png" else "clipboard_file"
        val safeName = sanitizeFileName(rawName, fallback)
        val mime = obj.optString("mime", "application/octet-stream").ifBlank { "application/octet-stream" }
        val clipHash = obj.optString("hash", "")
        val index = obj.optInt("index", 0)
        val total = obj.optInt("total", 1).coerceAtLeast(1)

        try {
            val batchDir = File(File(context.cacheDir, "clipboard"), sanitizeFileName(batchId, "batch"))
            batchDir.mkdirs()
            var outFile = File(batchDir, safeName)
            if (outFile.exists()) {
                val dot = safeName.lastIndexOf('.')
                val altName = if (dot > 0) {
                    "${safeName.substring(0, dot)}_$index${safeName.substring(dot)}"
                } else {
                    "${safeName}_$index"
                }
                outFile = File(batchDir, altName)
            }
            val fos = FileOutputStream(outFile)
            activeTransfers[transferId] = IncomingClipTransfer(
                transferId = transferId,
                batchId = batchId,
                kind = kind,
                name = safeName,
                mime = mime,
                clipHash = clipHash,
                index = index,
                total = total,
                file = outFile,
                stream = fos
            )
            batches.putIfAbsent(batchId, IncomingClipBatch(batchId, kind, total, clipHash))
        } catch (e: Exception) {
            ShareMouseEventBus.log("[클립보드] 수신 시작 실패($safeName): ${e.message}")
            sendClipAck(kind, safeName, ok = false, error = e.message ?: "open failed")
        }
    }

    fun handleBinChunk(obj: JSONObject) {
        val transferId = obj.optString("id", "")
        val tr = activeTransfers[transferId] ?: return
        val data = obj.optString("data", "")
        if (data.isEmpty()) return
        try {
            val bytes = Base64.decode(data, Base64.DEFAULT)
            tr.stream.write(bytes)
            tr.bytesWritten += bytes.size
        } catch (e: Exception) {
            ShareMouseEventBus.log("[클립보드] 수신 쓰기 오류(${tr.name}): ${e.message}")
            abortTransfer(transferId)
        }
    }

    fun handleBinEnd(context: Context, obj: JSONObject) {
        val transferId = obj.optString("id", "")
        val tr = activeTransfers.remove(transferId) ?: return
        try {
            tr.stream.flush()
            tr.stream.close()
        } catch (e: Exception) {
            ShareMouseEventBus.log("[클립보드] 파일 닫기 실패(${tr.name}): ${e.message}")
            sendClipAck(tr.kind, tr.name, ok = false, error = e.message ?: "close failed")
            return
        }

        // For copied files, also save a copy to Download/ShareMouse so it is always accessible in My Files
        if (tr.kind == "file") {
            copyToDownloadsShareMouse(context, tr.file, tr.name, tr.mime)
        }

        val batch = batches[tr.batchId] ?: return
        synchronized(batch) {
            batch.completed[tr.index] = tr.file to tr.mime
            if (batch.completed.size < batch.total) {
                return
            }
        }
        batches.remove(tr.batchId)

        val ordered = batch.completed.entries.sortedBy { it.key }.map { it.value }
        applyReceivedBatchToClipboard(context, batch.kind, ordered, batch.clipHash)
        cleanupOldCacheBatches(context)
    }

    private fun applyReceivedBatchToClipboard(
        context: Context,
        kind: String,
        filesWithMime: List<Pair<File, String>>,
        clipHash: String
    ) {
        if (filesWithMime.isEmpty()) return
        val authority = "${context.packageName}.fileprovider"
        val urisAndMime = filesWithMime.mapNotNull { (file, mime) ->
            try {
                FileProvider.getUriForFile(context, authority, file) to mime
            } catch (e: Exception) {
                ShareMouseEventBus.log("[클립보드] FileProvider URI 생성 실패(${file.name}): ${e.message}")
                null
            }
        }
        if (urisAndMime.isEmpty()) return

        val digest = clipHash.ifBlank { "bin:${System.currentTimeMillis()}" }
        lastRemoteHash = digest
        lastSentHash = digest
        ignoreLocalUntilMs = SystemClock.elapsedRealtime() + 2000L

        val mimeTypes = urisAndMime.map { it.second }.distinct().toTypedArray()
        val clipData = ClipData(
            ClipDescription("ShareMouse", mimeTypes),
            ClipData.Item(urisAndMime[0].first)
        )
        for (i in 1 until urisAndMime.size) {
            clipData.addItem(ClipData.Item(urisAndMime[i].first))
        }

        val displayName = filesWithMime[0].first.name +
            if (filesWithMime.size > 1) " 외 ${filesWithMime.size - 1}개" else ""

        mainHandler.post {
            try {
                val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(clipData)
                val label = if (kind == "image") "이미지" else "파일"
                ShareMouseEventBus.log("[클립보드] PC → 스마트폰 $label 복사됨: $displayName")
                val toastMsg = if (kind == "file") {
                    "📋 클립보드 복사됨: $displayName (Download/ShareMouse 저장됨)"
                } else {
                    "📋 이미지 클립보드 복사됨 — Ctrl+V / 붙여넣기 가능"
                }
                Toast.makeText(context.applicationContext, toastMsg, Toast.LENGTH_SHORT).show()
                sendClipAck(kind, displayName, ok = true)
            } catch (e: Exception) {
                ShareMouseEventBus.log("[클립보드] URI 클립보드 설정 실패: ${e.message}")
                sendClipAck(kind, displayName, ok = false, error = e.message ?: "setPrimaryClip failed")
            }
        }
    }

    private fun copyToDownloadsShareMouse(context: Context, srcFile: File, safeName: String, mime: String) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, safeName)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, "${Environment.DIRECTORY_DOWNLOADS}/ShareMouse")
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
                val uri = context.contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    ?: return
                context.contentResolver.openOutputStream(uri)?.use { os ->
                    FileInputStream(srcFile).use { it.copyTo(os) }
                }
                val done = ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }
                context.contentResolver.update(uri, done, null, null)
            } else {
                @Suppress("DEPRECATION")
                val dir = File(
                    Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
                    "ShareMouse"
                )
                dir.mkdirs()
                srcFile.copyTo(File(dir, safeName), overwrite = true)
            }
        } catch (_: Exception) {
        }
    }

    private fun sendClipAck(kind: String, name: String, ok: Boolean, error: String = "") {
        val obj = JSONObject()
            .put("type", "clip_ack")
            .put("kind", kind)
            .put("name", name)
            .put("ok", ok)
        if (error.isNotEmpty()) {
            obj.put("error", error)
        }
        ShareMouseEventBus.sendToPc(obj)
    }

    private fun abortTransfer(transferId: String) {
        val tr = activeTransfers.remove(transferId) ?: return
        try {
            tr.stream.close()
        } catch (_: Exception) {
        }
        try {
            tr.file.delete()
        } catch (_: Exception) {
        }
    }

    fun abortAllIncoming() {
        for (id in activeTransfers.keys.toList()) {
            abortTransfer(id)
        }
        batches.clear()
    }

    private fun cleanupOldCacheBatches(context: Context) {
        try {
            val root = File(context.cacheDir, "clipboard")
            val dirs = root.listFiles()?.filter { it.isDirectory }
                ?.sortedByDescending { it.lastModified() }
                ?: return
            for (old in dirs.drop(MAX_RETAINED_BATCHES)) {
                old.deleteRecursively()
            }
        } catch (_: Exception) {
        }
    }
}
