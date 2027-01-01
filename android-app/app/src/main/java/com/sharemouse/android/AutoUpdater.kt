package com.sharemouse.android

import android.app.Activity
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.provider.Settings
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.core.content.FileProvider
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL

/**
 * Checks GitHub Releases (mihoon/sharemouse) for newer APK versions and installs them via FileProvider.
 */
object AutoUpdater {

    private const val REPO = "mihoon/sharemouse"
    private const val LATEST_RELEASE_URL = "https://api.github.com/repos/$REPO/releases/latest"

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    data class ReleaseInfo(
        val version: String,
        val tagName: String,
        val notes: String,
        val apkUrl: String,
        val htmlUrl: String
    )

    fun parseVersion(v: String): List<Int> {
        val cleaned = v.trim().removePrefix("v").removePrefix("V")
        val nums = Regex("\\d+").findAll(cleaned).mapNotNull { it.value.toIntOrNull() }.toList()
        return if (nums.isEmpty()) listOf(0) else nums
    }

    fun isNewerVersion(latest: String, current: String): Boolean {
        val a = parseVersion(latest)
        val b = parseVersion(current)
        val maxLen = maxOf(a.size, b.size)
        for (i in 0 until maxLen) {
            val av = a.getOrElse(i) { 0 }
            val bv = b.getOrElse(i) { 0 }
            if (av != bv) return av > bv
        }
        return false
    }

    fun checkForUpdate(activity: Activity, silentIfUpToDate: Boolean = true) {
        scope.launch {
            try {
                val release = fetchLatestRelease()
                withContext(Dispatchers.Main) {
                    if (activity.isFinishing || activity.isDestroyed) return@withContext
                    if (release == null) {
                        if (!silentIfUpToDate) {
                            Toast.makeText(
                                activity,
                                "현재 최신 버전입니다 (v${BuildConfig.VERSION_NAME})",
                                Toast.LENGTH_SHORT
                            ).show()
                        }
                        return@withContext
                    }
                    ShareMouseEventBus.log("[업데이트] 새 버전 발견: ${release.tagName} (현재 v${BuildConfig.VERSION_NAME})")
                    promptInstallUpdate(activity, release)
                }
            } catch (e: Exception) {
                if (!silentIfUpToDate) {
                    withContext(Dispatchers.Main) {
                        if (!activity.isFinishing && !activity.isDestroyed) {
                            Toast.makeText(
                                activity,
                                "업데이트 확인 실패: ${e.message}",
                                Toast.LENGTH_SHORT
                            ).show()
                        }
                    }
                }
            }
        }
    }

    private fun fetchLatestRelease(): ReleaseInfo? {
        val conn = (URL(LATEST_RELEASE_URL).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 10_000
            readTimeout = 10_000
            setRequestProperty("Accept", "application/vnd.github+json")
            setRequestProperty("User-Agent", "ShareMouse-Android/${BuildConfig.VERSION_NAME}")
        }
        try {
            if (conn.responseCode != HttpURLConnection.HTTP_OK) {
                throw IllegalStateException("HTTP ${conn.responseCode}")
            }
            val body = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            val json = JSONObject(body)
            val tagName = json.optString("tag_name", "").trim()
            if (tagName.isEmpty() || !isNewerVersion(tagName, BuildConfig.VERSION_NAME)) {
                return null
            }

            var apkUrl = ""
            val assets = json.optJSONArray("assets")
            if (assets != null) {
                for (i in 0 until assets.length()) {
                    val asset = assets.optJSONObject(i) ?: continue
                    val name = asset.optString("name", "")
                    val url = asset.optString("browser_download_url", "")
                    val lower = name.lowercase()
                    if (lower == "sharemouse.apk" || (apkUrl.isEmpty() && lower.endsWith(".apk"))) {
                        apkUrl = url
                    }
                }
            }

            return ReleaseInfo(
                version = tagName.removePrefix("v").removePrefix("V"),
                tagName = tagName,
                notes = json.optString("body", "").trim(),
                apkUrl = apkUrl,
                htmlUrl = json.optString("html_url", "https://github.com/$REPO/releases/latest")
            )
        } finally {
            conn.disconnect()
        }
    }

    private fun promptInstallUpdate(activity: Activity, release: ReleaseInfo) {
        val summary = buildString {
            append("새 버전 ${release.tagName}이(가) 출시되었습니다.\n")
            append("현재 버전: v${BuildConfig.VERSION_NAME}\n")
            if (release.notes.isNotBlank()) {
                append("\n")
                append(release.notes.take(400))
            }
        }

        AlertDialog.Builder(activity)
            .setTitle("ShareMouse 업데이트 가능")
            .setMessage(summary)
            .setPositiveButton("지금 업데이트") { _, _ ->
                if (release.apkUrl.isNotBlank()) {
                    downloadAndInstallApk(activity, release)
                } else {
                    activity.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(release.htmlUrl)))
                }
            }
            .setNegativeButton("나중에", null)
            .show()
    }

    private fun downloadAndInstallApk(activity: Activity, release: ReleaseInfo) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O &&
            !activity.packageManager.canRequestPackageInstalls()
        ) {
            Toast.makeText(
                activity,
                "업데이트 설치를 위해 '이 출처 허용' 권한을 켜주세요.",
                Toast.LENGTH_LONG
            ).show()
            val intent = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:${activity.packageName}")
            )
            activity.startActivity(intent)
            return
        }

        Toast.makeText(activity, "📥 ${release.tagName} APK 다운로드 중...", Toast.LENGTH_SHORT).show()
        ShareMouseEventBus.log("[업데이트] APK 다운로드 시작: ${release.tagName}")

        scope.launch {
            try {
                val updatesDir = File(activity.cacheDir, "updates").apply { mkdirs() }
                updatesDir.listFiles()?.forEach { it.delete() }
                val apkFile = File(updatesDir, "ShareMouse-${release.version}.apk")

                val conn = (URL(release.apkUrl).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = true
                    connectTimeout = 15_000
                    readTimeout = 60_000
                    setRequestProperty("User-Agent", "ShareMouse-Android/${BuildConfig.VERSION_NAME}")
                }
                try {
                    if (conn.responseCode != HttpURLConnection.HTTP_OK) {
                        throw IllegalStateException("다운로드 HTTP ${conn.responseCode}")
                    }
                    conn.inputStream.use { input ->
                        FileOutputStream(apkFile).use { output ->
                            input.copyTo(output, bufferSize = 32 * 1024)
                        }
                    }
                } finally {
                    conn.disconnect()
                }

                saveCopyToDownloads(activity.applicationContext, apkFile, "ShareMouse-${release.version}.apk")

                withContext(Dispatchers.Main) {
                    if (activity.isFinishing || activity.isDestroyed) return@withContext
                    ShareMouseEventBus.log(
                        "[업데이트] 다운로드 완료 (Download/ShareMouse/ShareMouse-${release.version}.apk) — 설치 화면 실행"
                    )
                    val uri = FileProvider.getUriForFile(
                        activity,
                        "${activity.packageName}.fileprovider",
                        apkFile
                    )
                    val installIntent = Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(uri, "application/vnd.android.package-archive")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                        addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    }
                    activity.startActivity(installIntent)
                }
            } catch (e: Exception) {
                ShareMouseEventBus.log("[업데이트] APK 다운로드 실패: ${e.message}")
                withContext(Dispatchers.Main) {
                    if (!activity.isFinishing && !activity.isDestroyed) {
                        Toast.makeText(activity, "업데이트 다운로드 실패: ${e.message}", Toast.LENGTH_LONG).show()
                    }
                }
            }
        }
    }

    private fun saveCopyToDownloads(context: Context, srcFile: File, fileName: String) {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, fileName)
                    put(MediaStore.MediaColumns.MIME_TYPE, "application/vnd.android.package-archive")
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
                srcFile.copyTo(File(dir, fileName), overwrite = true)
            }
        } catch (_: Exception) {
        }
    }
}
