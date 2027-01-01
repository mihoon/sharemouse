package com.sharemouse.android

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.res.Configuration
import android.graphics.Path
import android.graphics.PixelFormat
import android.graphics.Rect
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.util.DisplayMetrics
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.inputmethod.InputMethodManager
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import kotlin.math.hypot

/**
 * System-wide virtual mouse cursor & gesture/keyboard injector using AccessibilityService.
 */
class ShareMouseAccessibilityService : AccessibilityService() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val mainHandler = Handler(Looper.getMainLooper())

    private var windowManager: WindowManager? = null
    private var cursorView: CursorOverlayView? = null
    private var overlayParams: WindowManager.LayoutParams? = null
    private var pendingRestoreRunnable: Runnable? = null

    private var screenW = 1080f
    private var screenH = 2400f
    private var cursorX = 540f
    private var cursorY = 1200f
    private var controlActive = false
    private var pcEdge = "right" // Where phone sits relative to PC

    private var leftDown = false
    private var longPressTriggered = false
    private var downX = 0f
    private var downY = 0f
    private var downTime = 0L
    private var edgeReturnPush = 0

    private val longPressRunnable = Runnable {
        if (!controlActive || !leftDown || longPressTriggered) return@Runnable
        val dist = hypot((cursorX - downX).toDouble(), (cursorY - downY).toDouble())
        if (dist < 36.0) {
            longPressTriggered = true
            // Fire a real long-press gesture while the mouse button is still held down
            val duration = (android.view.ViewConfiguration.getLongPressTimeout().toLong() + 350L)
                .coerceIn(750L, 1100L)
            performTap(downX, downY, duration)
        }
    }

    private val fallbackHangul = KoreanHangulComposer()
    private var fallbackKoreanMode = true

    private var previousImeId: String? = null
    private var switchedToShareMouseIme = false

    // Zero-allocation fast-path for UDP mouse_move packets
    private val pendingFastDx = AtomicInteger(0)
    private val pendingFastDy = AtomicInteger(0)
    private val fastMoveScheduled = AtomicBoolean(false)
    private val fastMoveRunnable = Runnable {
        fastMoveScheduled.set(false)
        val dx = pendingFastDx.getAndSet(0)
        val dy = pendingFastDy.getAndSet(0)
        if (dx != 0 || dy != 0) {
            applyMouseDelta(dx.toFloat(), dy.toFloat())
        }
    }

    fun postFastMouseMove(dx: Int, dy: Int) {
        if (!controlActive) return
        pendingFastDx.addAndGet(dx)
        pendingFastDy.addAndGet(dy)
        if (fastMoveScheduled.compareAndSet(false, true)) {
            mainHandler.post(fastMoveRunnable)
        }
    }

    override fun onServiceConnected() {
        super.onServiceConnected()
        ShareMouseEventBus.activeAccessibilityService = this
        updateScreenMetrics()
        setupOverlay()

        scope.launch {
            ShareMouseEventBus.incomingMessages.collect { msg ->
                handleIncoming(msg)
            }
        }
        ShareMouseEventBus.log("[접근성] 마우스·키보드 제어 서비스 활성화됨")
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Not needed; we query rootInActiveWindow on demand
    }

    override fun onInterrupt() {}

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        updateScreenMetrics()
        cursorView?.updateCursor(cursorX, cursorY, controlActive)
    }

    override fun onDestroy() {
        restorePreviousIme()
        ShareMouseEventBus.activeAccessibilityService = null
        scope.cancel()
        removeOverlay()
        super.onDestroy()
    }

    private fun updateScreenMetrics() {
        val wm = windowManager ?: (getSystemService(Context.WINDOW_SERVICE) as WindowManager)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val bounds = wm.maximumWindowMetrics.bounds
            screenW = bounds.width().toFloat().coerceAtLeast(1f)
            screenH = bounds.height().toFloat().coerceAtLeast(1f)
        } else {
            val dm = DisplayMetrics()
            @Suppress("DEPRECATION")
            wm.defaultDisplay?.getRealMetrics(dm)
            if (dm.widthPixels > 0 && dm.heightPixels > 0) {
                screenW = dm.widthPixels.toFloat()
                screenH = dm.heightPixels.toFloat()
            } else {
                val fallback = resources.displayMetrics
                screenW = fallback.widthPixels.toFloat().coerceAtLeast(1f)
                screenH = fallback.heightPixels.toFloat().coerceAtLeast(1f)
            }
        }
        cursorX = cursorX.coerceIn(0f, screenW - 1f)
        cursorY = cursorY.coerceIn(0f, screenH - 1f)
    }

    private fun setupOverlay() {
        windowManager = getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val view = CursorOverlayView(this)
        val params = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS or
                WindowManager.LayoutParams.FLAG_HARDWARE_ACCELERATED,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.START
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
                fitInsetsTypes = 0
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
            }
        }
        try {
            windowManager?.addView(view, params)
            cursorView = view
            overlayParams = params
        } catch (e: Exception) {
            ShareMouseEventBus.log("[접근성] 커서 오버레이 생성 실패: ${e.message}")
        }
    }

    private fun removeOverlay() {
        cursorView?.let {
            try {
                windowManager?.removeView(it)
            } catch (_: Exception) {
            }
        }
        cursorView = null
        overlayParams = null
    }

    private fun handleIncoming(msg: JSONObject) {
        when (msg.optString("type")) {
            "mode" -> {
                updateScreenMetrics()
                fallbackHangul.reset()
                mainHandler.removeCallbacks(longPressRunnable)
                leftDown = false
                longPressTriggered = false
                controlActive = msg.optBoolean("active", false)
                pcEdge = msg.optString("edge", "right")
                edgeReturnPush = 0
                if (controlActive) {
                    // Place cursor near entry edge
                    cursorX = when (pcEdge) {
                        "right" -> 28f
                        "left" -> screenW - 28f
                        else -> screenW / 2f
                    }
                    cursorY = when (pcEdge) {
                        "bottom" -> 28f
                        "top" -> screenH - 28f
                        else -> screenH / 2f
                    }
                    wakeScreenIfNeeded()
                    switchToShareMouseIme()
                    if (cursorView == null) {
                        setupOverlay()
                    }
                    restoreOverlayAfterTap()
                } else {
                    ClipboardSyncManager.syncFromAndroid(ShareMouseEventBus.activeImeService ?: this, force = false)
                    restorePreviousIme()
                }
                cursorView?.updateCursor(cursorX, cursorY, controlActive)
            }

            "mouse_move" -> {
                if (!controlActive) return
                val dx = msg.optInt("dx", 0).toFloat()
                val dy = msg.optInt("dy", 0).toFloat()
                applyMouseDelta(dx, dy)
            }

            "mouse_btn" -> {
                if (!controlActive) return
                val button = msg.optString("button", "left")
                val action = msg.optString("action", "")
                when (button) {
                    "left" -> {
                        if (action == "down") {
                            fallbackHangul.reset()
                            mainHandler.removeCallbacks(longPressRunnable)
                            leftDown = true
                            longPressTriggered = false
                            downX = cursorX
                            downY = cursorY
                            downTime = System.currentTimeMillis()
                            mainHandler.postDelayed(longPressRunnable, 420L)
                        } else if (action == "up" && leftDown) {
                            mainHandler.removeCallbacks(longPressRunnable)
                            leftDown = false
                            if (longPressTriggered) {
                                // Long-press already fired while held; do not send a duplicate tap on release
                                longPressTriggered = false
                            } else {
                                val dist = hypot((cursorX - downX).toDouble(), (cursorY - downY).toDouble())
                                val elapsed = (System.currentTimeMillis() - downTime).coerceIn(50L, 1200L)
                                if (dist < 24.0) {
                                    performTap(downX, downY, 55L)
                                } else {
                                    performSwipe(downX, downY, cursorX, cursorY, elapsed.coerceIn(120L, 500L))
                                }
                            }
                        }
                    }

                    "right" -> {
                        if (action == "down") {
                            performGlobalAction(GLOBAL_ACTION_BACK)
                        }
                    }

                    "middle" -> {
                        if (action == "down") {
                            performGlobalAction(GLOBAL_ACTION_HOME)
                        }
                    }
                }
            }

            "mouse_wheel" -> {
                if (!controlActive) return
                val delta = msg.optInt("delta", 0)
                if (delta == 0) return
                val scrollPct = if (msg.has("scroll_pct")) {
                    msg.optDouble("scroll_pct", 12.0).toFloat()
                } else {
                    msg.optDouble("scale", 1.0).toFloat() * 12.0f
                }.coerceIn(2.0f, 60.0f)
                val notches = (kotlin.math.abs(delta) / 120f).coerceIn(0.35f, 3.0f)
                val swipeLen = (screenH * (scrollPct / 100f) * notches).coerceIn(36f, screenH * 0.70f)
                val margin = (swipeLen + 24f).coerceAtMost(screenH * 0.72f)
                val startY = if (delta > 0) {
                    cursorY.coerceAtMost(screenH - margin).coerceAtLeast(10f)
                } else {
                    cursorY.coerceAtLeast(margin).coerceAtMost(screenH - 10f)
                }
                val endY = if (delta > 0) {
                    (startY + swipeLen).coerceAtMost(screenH - 10f)
                } else {
                    (startY - swipeLen).coerceAtLeast(10f)
                }
                val moveMs = (95L + (swipeLen / screenH * 150f).toLong()).coerceIn(95L, 210L)
                performPreciseScroll(cursorX, startY, endY, moveMs)
            }

            "nav" -> {
                when (msg.optString("action")) {
                    "back" -> performGlobalAction(GLOBAL_ACTION_BACK)
                    "home" -> performGlobalAction(GLOBAL_ACTION_HOME)
                    "recents" -> performGlobalAction(GLOBAL_ACTION_RECENTS)
                    "notifications" -> performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS)
                }
            }

            "key" -> {
                if (msg.optString("action") != "down") return
                val vk = msg.optInt("code", 0)
                val text = msg.optString("text", "")
                val ctrl = msg.optBoolean("ctrl", false)
                val shift = msg.optBoolean("shift", false)
                val alt = msg.optBoolean("alt", false)

                // 1. Global Android navigation shortcuts (always work, even when typing)
                if (handleNavigationShortcut(vk, alt)) {
                    fallbackHangul.reset()
                    return
                }

                // 2. Prefer active ShareMouse IME if user selected it.
                // Never fall through to Accessibility fallback while IME is actively attached!
                val ime = ShareMouseEventBus.activeImeService
                if (ime != null && ime.isInputActive()) {
                    ime.handlePcKey(vk, text, ctrl, shift)
                    return
                }

                // 3. Fallback: Accessibility node text injection
                handleKeyFallback(vk, text, ctrl, shift)
            }
        }
    }

    private fun wakeScreenIfNeeded() {
        try {
            val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
            if (!pm.isInteractive) {
                @Suppress("DEPRECATION")
                val wl = pm.newWakeLock(
                    PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP,
                    "ShareMouse:ScreenWake"
                )
                wl.acquire(3000L)
                mainHandler.postDelayed({
                    try {
                        if (wl.isHeld) wl.release()
                    } catch (_: Exception) {
                    }
                }, 1500L)
                ShareMouseEventBus.log("[화면] 꺼진 스마트폰 화면 깨움")
            }
        } catch (e: Exception) {
            ShareMouseEventBus.log("[화면] 화면 깨우기 실패: ${e.message}")
        }
    }

    private fun getShareMouseImeId(): String? {
        val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager ?: return null
        return imm.inputMethodList.firstOrNull { it.packageName == packageName }?.id
    }

    private fun switchToShareMouseIme() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return
        val shareMouseId = getShareMouseImeId() ?: return
        try {
            val prefs = getSharedPreferences("sharemouse_ime", Context.MODE_PRIVATE)
            val currentIme = Settings.Secure.getString(
                contentResolver,
                Settings.Secure.DEFAULT_INPUT_METHOD
            )
            if (!currentIme.isNullOrBlank() && currentIme != shareMouseId) {
                previousImeId = currentIme
                prefs.edit().putString("previous_ime_id", currentIme).apply()
            } else if (previousImeId == null) {
                previousImeId = prefs.getString("previous_ime_id", null)
            }

            // On Android 13+, automatically enable ShareMouse PC Keyboard if not enabled yet
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                val imm = getSystemService(Context.INPUT_METHOD_SERVICE) as? InputMethodManager
                val alreadyEnabled = imm?.enabledInputMethodList?.any { it.id == shareMouseId } == true
                if (!alreadyEnabled) {
                    softKeyboardController.setInputMethodEnabled(shareMouseId, true)
                }
            }

            if (currentIme != shareMouseId) {
                val ok = softKeyboardController.switchToInputMethod(shareMouseId)
                if (ok) {
                    switchedToShareMouseIme = true
                    ShareMouseEventBus.log("[키보드] ShareMouse PC 키보드로 자동 전환됨")
                }
            } else {
                switchedToShareMouseIme = true
            }
        } catch (e: Exception) {
            ShareMouseEventBus.log("[키보드] 자동 전환 실패: ${e.message}")
        }
    }

    private fun restorePreviousIme() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return
        val shareMouseId = getShareMouseImeId()
        val prefs = getSharedPreferences("sharemouse_ime", Context.MODE_PRIVATE)
        val target = previousImeId ?: prefs.getString("previous_ime_id", null)
        if (!switchedToShareMouseIme && target.isNullOrBlank()) return

        if (!target.isNullOrBlank() && target != shareMouseId) {
            try {
                val ok = softKeyboardController.switchToInputMethod(target)
                if (ok) {
                    ShareMouseEventBus.log("[키보드] 원래 스마트폰 키보드로 복원됨")
                }
            } catch (e: Exception) {
                ShareMouseEventBus.log("[키보드] 원래 키보드 복원 실패: ${e.message}")
            }
        }
        switchedToShareMouseIme = false
    }

    private fun applyMouseDelta(dx: Float, dy: Float) {
        if (!controlActive) return
        val nextX = cursorX + dx
        val nextY = cursorY + dy

        // Detect crossing back toward PC edge
        if (!leftDown && shouldReturnToPc(nextX, nextY)) {
            edgeReturnPush++
            if (edgeReturnPush >= 3) {
                edgeReturnPush = 0
                controlActive = false
                pendingFastDx.set(0)
                pendingFastDy.set(0)
                cursorView?.updateCursor(cursorX, cursorY, false)
                ClipboardSyncManager.syncFromAndroid(ShareMouseEventBus.activeImeService ?: this, force = false)
                restorePreviousIme()
                val ratio = if (pcEdge == "left" || pcEdge == "right") {
                    (cursorY / screenH).coerceIn(0.05f, 0.95f)
                } else {
                    (cursorX / screenW).coerceIn(0.05f, 0.95f)
                }
                ShareMouseEventBus.sendToPc(
                    JSONObject().put("type", "edge_return").put("y_ratio", ratio.toDouble())
                )
                return
            }
        } else {
            edgeReturnPush = 0
        }

        cursorX = nextX.coerceIn(0f, screenW - 1f)
        cursorY = nextY.coerceIn(0f, screenH - 1f)
        cursorView?.updateCursor(cursorX, cursorY, true)
    }

    private fun shouldReturnToPc(nextX: Float, nextY: Float): Boolean {
        return when (pcEdge) {
            "right" -> nextX < 0f
            "left" -> nextX > screenW
            "bottom" -> nextY < 0f
            "top" -> nextY > screenH
            else -> false
        }
    }

    private fun hideOverlayForTap() {
        pendingRestoreRunnable?.let { mainHandler.removeCallbacks(it) }
        pendingRestoreRunnable = null
        val view = cursorView ?: return
        view.visibility = View.GONE
        val params = overlayParams ?: return
        if (params.width != 0 || params.height != 0 || params.alpha != 0f) {
            params.width = 0
            params.height = 0
            params.alpha = 0f
            try {
                windowManager?.updateViewLayout(view, params)
            } catch (_: Exception) {
            }
        }
    }

    private fun restoreOverlayAfterTap() {
        pendingRestoreRunnable?.let { mainHandler.removeCallbacks(it) }
        pendingRestoreRunnable = null
        val view = cursorView ?: return
        val params = overlayParams
        if (params != null &&
            (params.width != WindowManager.LayoutParams.MATCH_PARENT ||
                params.height != WindowManager.LayoutParams.MATCH_PARENT ||
                params.alpha != 1f)
        ) {
            params.width = WindowManager.LayoutParams.MATCH_PARENT
            params.height = WindowManager.LayoutParams.MATCH_PARENT
            params.alpha = 1f
            try {
                windowManager?.updateViewLayout(view, params)
            } catch (_: Exception) {
            }
        }
        view.visibility = View.VISIBLE
    }

    private fun isProtectedSystemUiPackage(pkg: String): Boolean {
        val lower = pkg.lowercase()
        return lower.contains("documentsui") ||
            lower.contains("packageinstaller") ||
            lower.contains("permissioncontroller") ||
            lower.contains("myfiles")
    }

    private fun findTopWindowAt(x: Int, y: Int): Pair<String, AccessibilityNodeInfo>? {
        val rect = Rect()
        val sortedWindows = try {
            windows.sortedByDescending { it.layer }
        } catch (_: Exception) {
            emptyList()
        }
        for (win in sortedWindows) {
            val root = win.root ?: continue
            val pkg = root.packageName?.toString().orEmpty()
            if (pkg == packageName) continue
            root.getBoundsInScreen(rect)
            if (rect.contains(x, y)) {
                return pkg to root
            }
        }
        val activeRoot = rootInActiveWindow ?: return null
        val pkg = activeRoot.packageName?.toString().orEmpty()
        return pkg to activeRoot
    }

    private fun findBestClickableNode(
        root: AccessibilityNodeInfo,
        x: Int,
        y: Int,
        wantLongClick: Boolean
    ): AccessibilityNodeInfo? {
        val rect = Rect()
        var bestNode: AccessibilityNodeInfo? = null
        var bestArea = Long.MAX_VALUE

        fun dfs(node: AccessibilityNodeInfo) {
            if (!node.isVisibleToUser) return
            node.getBoundsInScreen(rect)
            if (!rect.contains(x, y)) return

            val matches = if (wantLongClick) {
                node.isLongClickable || node.actionList.any { it.id == AccessibilityNodeInfo.ACTION_LONG_CLICK }
            } else {
                node.isClickable || node.actionList.any { it.id == AccessibilityNodeInfo.ACTION_CLICK }
            }
            if (matches && node.isEnabled) {
                val area = rect.width().toLong() * rect.height().toLong()
                if (area > 0L && area <= bestArea) {
                    bestArea = area
                    bestNode = node
                }
            }
            for (i in 0 until node.childCount) {
                val child = node.getChild(i) ?: continue
                dfs(child)
            }
        }

        dfs(root)
        return bestNode
    }

    /**
     * System file pickers (DocumentsUI), package installers, and permission dialogs
     * reject synthetic MotionEvents when any accessibility overlay exists. Invoking
     * AccessibilityNodeInfo.ACTION_CLICK directly calls View.performClick() and
     * bypasses SurfaceFlinger tapjacking filters completely.
     */
    private fun tryDirectNodeClick(x: Float, y: Float, isLongPress: Boolean): Boolean {
        val xi = x.toInt()
        val yi = y.toInt()
        val (pkg, root) = findTopWindowAt(xi, yi) ?: return false
        if (!isProtectedSystemUiPackage(pkg)) return false
        val target = findBestClickableNode(root, xi, yi, isLongPress) ?: return false
        val action = if (isLongPress) {
            AccessibilityNodeInfo.ACTION_LONG_CLICK
        } else {
            AccessibilityNodeInfo.ACTION_CLICK
        }
        return target.performAction(action)
    }

    private fun performTap(x: Float, y: Float, durationMs: Long) {
        val isLongPress = durationMs >= 400L
        if (tryDirectNodeClick(x, y, isLongPress)) {
            return
        }

        val view = cursorView
        val shouldTemporarilyHide = view != null && controlActive

        val scheduleRestore = {
            pendingRestoreRunnable?.let { mainHandler.removeCallbacks(it) }
            val r = Runnable { restoreOverlayAfterTap() }
            pendingRestoreRunnable = r
            mainHandler.postDelayed(r, 35L)
        }

        val doDispatch = {
            val path = Path().apply { moveTo(x, y) }
            val stroke = GestureDescription.StrokeDescription(path, 0, durationMs)
            val callback = object : GestureResultCallback() {
                override fun onCompleted(gestureDescription: GestureDescription?) {
                    scheduleRestore()
                }

                override fun onCancelled(gestureDescription: GestureDescription?) {
                    scheduleRestore()
                }
            }
            val started = dispatchGesture(
                GestureDescription.Builder().addStroke(stroke).build(),
                callback,
                mainHandler
            )
            if (!started) {
                restoreOverlayAfterTap()
            }
        }

        if (shouldTemporarilyHide) {
            // Collapse overlay window (0x0, alpha=0, GONE) and wait ~3 VSync frames so
            // SurfaceFlinger clears FLAG_WINDOW_IS_OBSCURED on Android system file pickers & dialogs.
            hideOverlayForTap()
            mainHandler.postDelayed({ doDispatch() }, 55L)
            // Safety fallback restore in case callback is delayed
            val fallback = Runnable { restoreOverlayAfterTap() }
            pendingRestoreRunnable = fallback
            mainHandler.postDelayed(fallback, durationMs + 280L)
        } else {
            doDispatch()
        }
    }

    private fun performSwipe(x1: Float, y1: Float, x2: Float, y2: Float, durationMs: Long) {
        val path = Path().apply {
            moveTo(x1, y1)
            lineTo(x2, y2)
        }
        val stroke = GestureDescription.StrokeDescription(path, 0, durationMs)
        dispatchGesture(GestureDescription.Builder().addStroke(stroke).build(), null, mainHandler)
    }

    /**
     * Scrolls smoothly without triggering Android OverScroller fling inertia by holding
     * the touch stationary at endY for 55ms before lifting (0 release velocity).
     */
    private fun performPreciseScroll(x: Float, startY: Float, endY: Float, moveMs: Long = 115L) {
        val movePath = Path().apply {
            moveTo(x, startY)
            lineTo(x, endY)
        }
        val moveStroke = GestureDescription.StrokeDescription(movePath, 0L, moveMs, true)
        val callback = object : GestureResultCallback() {
            override fun onCompleted(gestureDescription: GestureDescription?) {
                val holdPath = Path().apply { moveTo(x, endY) }
                val holdStroke = moveStroke.continueStroke(holdPath, 0L, 55L, false)
                dispatchGesture(
                    GestureDescription.Builder().addStroke(holdStroke).build(),
                    null,
                    mainHandler
                )
            }
        }
        dispatchGesture(
            GestureDescription.Builder().addStroke(moveStroke).build(),
            callback,
            mainHandler
        )
    }

    private fun handleNavigationShortcut(vk: Int, alt: Boolean): Boolean {
        // Back (뒤로가기): Esc, Alt+Left, Browser Back
        if (vk == 0x1B || (alt && vk == 0x25) || vk == 0xA6) {
            performGlobalAction(GLOBAL_ACTION_BACK)
            return true
        }
        // Home (홈): F1, Browser Home
        if (vk == 0x70 || vk == 0xAC) {
            performGlobalAction(GLOBAL_ACTION_HOME)
            return true
        }
        // Recents (최근 사용 앱): F2
        if (vk == 0x71) {
            performGlobalAction(GLOBAL_ACTION_RECENTS)
            return true
        }
        // Notifications (알림창 열기): F3
        if (vk == 0x72) {
            performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS)
            return true
        }
        return false
    }

    private fun findFocusedInputNode(): AccessibilityNodeInfo? {
        rootInActiveWindow?.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)?.let { return it }
        for (win in windows) {
            win.root?.findFocus(AccessibilityNodeInfo.FOCUS_INPUT)?.let { return it }
        }
        return null
    }

    private fun setNodeTextAndCursor(node: AccessibilityNodeInfo, newText: String, cursorPos: Int) {
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, newText)
        }
        node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
        val clamped = cursorPos.coerceIn(0, newText.length)
        val selArgs = Bundle().apply {
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, clamped)
            putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, clamped)
        }
        node.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selArgs)
    }

    private fun handleKeyFallback(vk: Int, text: String, ctrl: Boolean, shift: Boolean) {
        // Toggle Korean/English in fallback mode too
        if (vk == 0x15 || vk == 0xA5 || (shift && !ctrl && vk == 0x20)) {
            fallbackHangul.reset()
            fallbackKoreanMode = !fallbackKoreanMode
            ShareMouseEventBus.log("[키보드] 입력 언어 전환: ${if (fallbackKoreanMode) "한글" else "영문"}")
            return
        }

        val focused = findFocusedInputNode() ?: return

        if (ctrl && vk == 0x56) { // Ctrl+V
            fallbackHangul.reset()
            focused.performAction(AccessibilityNodeInfo.ACTION_PASTE)
            return
        }
        if (ctrl && vk == 0x43) { // Ctrl+C
            focused.performAction(AccessibilityNodeInfo.ACTION_COPY)
            ClipboardSyncManager.scheduleSyncFromAndroid(ShareMouseEventBus.activeImeService ?: this)
            return
        }
        if (ctrl && vk == 0x58) { // Ctrl+X
            fallbackHangul.reset()
            focused.performAction(AccessibilityNodeInfo.ACTION_CUT)
            ClipboardSyncManager.scheduleSyncFromAndroid(ShareMouseEventBus.activeImeService ?: this)
            return
        }

        // Ignore hint/placeholder text so we don't append typed text to the field's hint!
        val isHint = focused.isShowingHintText
        val current = if (isHint) "" else (focused.text?.toString() ?: "")
        val rawStart = focused.textSelectionStart
        val rawEnd = focused.textSelectionEnd
        val selStart = if (rawStart in 0..current.length) rawStart else current.length
        val selEnd = if (rawEnd in selStart..current.length) rawEnd else selStart

        when {
            vk == 0x08 -> { // Backspace
                if (fallbackHangul.hasComposing && selStart > 0 && selStart == selEnd) {
                    fallbackHangul.backspace()
                    val comp = fallbackHangul.currentComposing()
                    val before = current.substring(0, selStart - 1)
                    val after = current.substring(selEnd)
                    setNodeTextAndCursor(focused, before + comp + after, before.length + comp.length)
                    return
                }
                fallbackHangul.reset()
                if (selEnd > selStart) {
                    val next = current.substring(0, selStart) + current.substring(selEnd)
                    setNodeTextAndCursor(focused, next, selStart)
                } else if (selStart > 0) {
                    val next = current.substring(0, selStart - 1) + current.substring(selEnd)
                    setNodeTextAndCursor(focused, next, selStart - 1)
                }
            }

            vk == 0x0D -> { // Enter
                fallbackHangul.reset()
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    val ok = focused.performAction(
                        AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id
                    )
                    if (ok) return
                }
                val next = current.substring(0, selStart) + "\n" + current.substring(selEnd)
                setNodeTextAndCursor(focused, next, selStart + 1)
            }

            text.isNotEmpty() -> {
                if (fallbackKoreanMode && text.length == 1) {
                    val prevComposing = fallbackHangul.currentComposing()
                    val res = fallbackHangul.inputQwertyChar(text[0])
                    if (res != null) {
                        val canReplacePrev =
                            prevComposing.length == 1 &&
                                selStart > 0 &&
                                selStart == selEnd &&
                                current.getOrNull(selStart - 1) == prevComposing[0]
                        val replaceFrom = if (canReplacePrev) selStart - 1 else selStart
                        val inserted = res.committed + res.composing
                        val before = current.substring(0, replaceFrom)
                        val after = current.substring(selEnd)
                        setNodeTextAndCursor(focused, before + inserted + after, before.length + inserted.length)
                        return
                    }
                }
                fallbackHangul.reset()
                val next = current.substring(0, selStart) + text + current.substring(selEnd)
                setNodeTextAndCursor(focused, next, selStart + text.length)
            }
        }
    }
}
