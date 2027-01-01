package com.sharemouse.android

import android.content.ClipDescription
import android.content.ClipboardManager
import android.content.Context
import android.graphics.Color
import android.inputmethodservice.InputMethodService
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.inputmethod.EditorInfo
import android.widget.LinearLayout
import android.widget.TextView
import androidx.core.view.inputmethod.EditorInfoCompat
import androidx.core.view.inputmethod.InputConnectionCompat
import androidx.core.view.inputmethod.InputContentInfoCompat

/**
 * Lightweight virtual keyboard (IME) so PC keyboard input (Korean 2-set & English)
 * works seamlessly in every Android app (browsers, messengers, notes, terminals, etc.).
 */
class ShareMouseImeService : InputMethodService() {

    private val hangul = KoreanHangulComposer()
    private var koreanMode = true
    private var modeBadge: TextView? = null
    private var lastComposeEditTime = 0L
    private var clipboardListener: ClipboardManager.OnPrimaryClipChangedListener? = null

    fun isInputActive(): Boolean = currentInputConnection != null

    override fun onCreate() {
        super.onCreate()
        ShareMouseEventBus.activeImeService = this
        clipboardListener = ClipboardSyncManager.registerListener(this)
    }

    override fun onDestroy() {
        ClipboardSyncManager.unregisterListener(this, clipboardListener)
        clipboardListener = null
        if (ShareMouseEventBus.activeImeService === this) {
            ShareMouseEventBus.activeImeService = null
        }
        super.onDestroy()
    }

    override fun onStartInput(attribute: EditorInfo?, restarting: Boolean) {
        super.onStartInput(attribute, restarting)
        hangul.reset()
    }

    override fun onFinishInput() {
        super.onFinishInput()
        hangul.reset()
    }

    override fun onUpdateSelection(
        oldSelStart: Int,
        oldSelEnd: Int,
        newSelStart: Int,
        newSelEnd: Int,
        candidatesStart: Int,
        candidatesEnd: Int
    ) {
        super.onUpdateSelection(
            oldSelStart,
            oldSelEnd,
            newSelStart,
            newSelEnd,
            candidatesStart,
            candidatesEnd
        )
        // Only reset composer if the user/app moved the cursor outside our own recent compose edit
        val elapsed = System.currentTimeMillis() - lastComposeEditTime
        if (elapsed > 250L && candidatesStart == -1 && candidatesEnd == -1 && hangul.hasComposing) {
            hangul.reset()
        }
    }

    override fun onCreateInputView(): View {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setBackgroundColor(Color.parseColor("#0F172A"))
            setPadding(24, 16, 24, 16)
        }

        val badge = TextView(this).apply {
            textSize = 13f
            setPadding(22, 10, 22, 10)
            setTextColor(Color.WHITE)
            setOnClickListener { toggleLanguage() }
        }
        modeBadge = badge
        updateModeBadge()

        val hint = TextView(this).apply {
            text = "  PC 키보드 활성 중 (한/영 · Shift+Space 전환)"
            textSize = 12f
            setTextColor(Color.parseColor("#93C5FD"))
        }

        row.addView(badge)
        row.addView(hint)
        return row
    }

    private fun updateModeBadge() {
        modeBadge?.post {
            modeBadge?.text = if (koreanMode) "한글" else "영문"
            modeBadge?.setBackgroundColor(
                Color.parseColor(if (koreanMode) "#2563EB" else "#334155")
            )
        }
    }

    fun toggleLanguage() {
        flushComposing()
        koreanMode = !koreanMode
        updateModeBadge()
        ShareMouseEventBus.log("[키보드] 입력 언어 전환: ${if (koreanMode) "한글 (2벌식)" else "영문"}")
    }

    private fun flushComposing() {
        val ic = currentInputConnection ?: run {
            hangul.reset()
            return
        }
        if (hangul.hasComposing) {
            val committed = hangul.flush()
            if (committed.isNotEmpty()) {
                ic.commitText(committed, 1)
            } else {
                ic.finishComposingText()
            }
        }
    }

    fun handlePcKey(vk: Int, text: String, ctrl: Boolean, shift: Boolean): Boolean {
        val ic = currentInputConnection ?: return false

        // Toggle Korean / English via Hangul key (0x15), Right Alt (0xA5), or Shift+Space
        if (vk == 0x15 || vk == 0xA5 || (shift && !ctrl && vk == 0x20)) {
            toggleLanguage()
            return true
        }

        if (ctrl) {
            flushComposing()
            return when (vk) {
                0x41 -> ic.performContextMenuAction(android.R.id.selectAll)
                0x43 -> {
                    val ok = ic.performContextMenuAction(android.R.id.copy)
                    ClipboardSyncManager.scheduleSyncFromAndroid(this)
                    ok
                }
                0x56 -> {
                    if (commitClipboardMediaIfSupported(ic)) {
                        true
                    } else {
                        ic.performContextMenuAction(android.R.id.paste)
                    }
                }
                0x58 -> {
                    val ok = ic.performContextMenuAction(android.R.id.cut)
                    ClipboardSyncManager.scheduleSyncFromAndroid(this)
                    ok
                }
                else -> false
            }
        }

        when (vk) {
            0x08 -> { // Backspace
                if (hangul.hasComposing && hangul.backspace()) {
                    val comp = hangul.currentComposing()
                    if (comp.isNotEmpty()) {
                        ic.setComposingText(comp, 1)
                    } else {
                        ic.commitText("", 1)
                    }
                    return true
                }
                val selected = ic.getSelectedText(0)
                if (!selected.isNullOrEmpty()) {
                    ic.commitText("", 1)
                } else {
                    sendAndroidKey(KeyEvent.KEYCODE_DEL)
                }
                return true
            }

            0x2E -> { // Forward Delete
                flushComposing()
                sendAndroidKey(KeyEvent.KEYCODE_FORWARD_DEL)
                return true
            }

            0x0D -> { // Enter
                flushComposing()
                val imeOpts = currentInputEditorInfo?.imeOptions ?: 0
                val action = imeOpts and EditorInfo.IME_MASK_ACTION
                val noEnterAction = (imeOpts and EditorInfo.IME_FLAG_NO_ENTER_ACTION) != 0
                if (!noEnterAction && action in intArrayOf(
                        EditorInfo.IME_ACTION_GO,
                        EditorInfo.IME_ACTION_SEARCH,
                        EditorInfo.IME_ACTION_SEND,
                        EditorInfo.IME_ACTION_NEXT,
                        EditorInfo.IME_ACTION_DONE
                    )
                ) {
                    ic.performEditorAction(action)
                } else {
                    sendAndroidKey(KeyEvent.KEYCODE_ENTER)
                }
                return true
            }

            0x25 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_DPAD_LEFT)
            }
            0x26 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_DPAD_UP)
            }
            0x27 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_DPAD_RIGHT)
            }
            0x28 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_DPAD_DOWN)
            }
            0x24 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_MOVE_HOME)
            }
            0x23 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_MOVE_END)
            }
            0x21 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_PAGE_UP)
            }
            0x22 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_PAGE_DOWN)
            }
            0x09 -> {
                flushComposing()
                return sendAndroidKey(KeyEvent.KEYCODE_TAB)
            }
        }

        if (text.isNotEmpty()) {
            if (koreanMode && text.length == 1) {
                val res = hangul.inputQwertyChar(text[0])
                if (res != null) {
                    lastComposeEditTime = System.currentTimeMillis()
                    ic.beginBatchEdit()
                    try {
                        if (res.committed.isNotEmpty()) {
                            ic.commitText(res.committed, 1)
                        }
                        if (res.composing.isNotEmpty()) {
                            ic.setComposingText(res.composing, 1)
                        } else {
                            ic.finishComposingText()
                        }
                    } finally {
                        ic.endBatchEdit()
                    }
                    return true
                }
            }
            flushComposing()
            ic.commitText(text, 1)
            return true
        }

        return false
    }

    private fun commitClipboardMediaIfSupported(ic: android.view.inputmethod.InputConnection): Boolean {
        val editorInfo = currentInputEditorInfo ?: return false
        val supportedMimes = EditorInfoCompat.getContentMimeTypes(editorInfo)
        if (supportedMimes.isEmpty()) return false

        val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager ?: return false
        val clip = try {
            cm.primaryClip
        } catch (_: Exception) {
            null
        } ?: return false
        if (clip.itemCount == 0) return false
        val uri = clip.getItemAt(0).uri ?: return false
        val mime = contentResolver.getType(uri)
            ?: (if (clip.description.mimeTypeCount > 0) clip.description.getMimeType(0) else null)
            ?: return false

        val accepted = supportedMimes.any { pattern ->
            ClipDescription.compareMimeTypes(mime, pattern)
        }
        if (!accepted) return false

        return try {
            val contentInfo = InputContentInfoCompat(
                uri,
                ClipDescription("ShareMouse", arrayOf(mime)),
                null
            )
            InputConnectionCompat.commitContent(
                ic,
                editorInfo,
                contentInfo,
                InputConnectionCompat.INPUT_CONTENT_GRANT_READ_URI_PERMISSION,
                null
            )
        } catch (_: Exception) {
            false
        }
    }

    private fun sendAndroidKey(keyCode: Int): Boolean {
        val ic = currentInputConnection ?: return false
        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, keyCode))
        ic.sendKeyEvent(KeyEvent(KeyEvent.ACTION_UP, keyCode))
        return true
    }
}
