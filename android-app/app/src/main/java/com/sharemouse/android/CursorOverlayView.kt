package com.sharemouse.android

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.view.Choreographer
import android.view.View
import android.widget.FrameLayout
import kotlin.math.abs
import kotlin.math.exp

/**
 * Hardware-accelerated virtual mouse cursor overlay with VSync (Choreographer) smoothing.
 *
 * Smoothly interpolates display coordinates toward the latest target coordinates on every
 * display VSync so Wi-Fi Direct multi-channel concurrency bursts (e.g., while streaming
 * YouTube on the phone) appear fluid instead of jumping, while stopping the frame callback
 * completely when the cursor is stationary (0% idle CPU).
 */
class CursorOverlayView(context: Context) : FrameLayout(context) {

    private val sprite = CursorSpriteView(context)
    private val locationOnScreen = IntArray(2)

    private var targetX = 500f
    private var targetY = 900f
    private var displayX = 500f
    private var displayY = 900f
    private var isCursorVisible = false

    private var animating = false
    private var lastFrameNanos = 0L

    private val frameCallback = object : Choreographer.FrameCallback {
        override fun doFrame(frameTimeNanos: Long) {
            if (!isCursorVisible) {
                animating = false
                return
            }

            val dt = if (lastFrameNanos == 0L) {
                0.016f
            } else {
                ((frameTimeNanos - lastFrameNanos) / 1_000_000_000f).coerceIn(0.001f, 0.05f)
            }
            lastFrameNanos = frameTimeNanos

            val dx = targetX - displayX
            val dy = targetY - displayY
            if (abs(dx) < 0.5f && abs(dy) < 0.5f) {
                displayX = targetX
                displayY = targetY
                applyPosition()
                animating = false
                return
            }

            // Exponential smoothing: responsive (~18ms half-life) while eliminating Wi-Fi burst jumps
            val alpha = 1f - exp(-dt * 38f)
            displayX += dx * alpha
            displayY += dy * alpha
            applyPosition()
            Choreographer.getInstance().postFrameCallback(this)
        }
    }

    init {
        clipChildren = false
        clipToPadding = false
        sprite.visibility = View.GONE
        addView(sprite, LayoutParams(SPRITE_SIZE, SPRITE_SIZE))
    }

    override fun onLayout(changed: Boolean, left: Int, top: Int, right: Int, bottom: Int) {
        super.onLayout(changed, left, top, right, bottom)
        getLocationOnScreen(locationOnScreen)
        applyPosition()
    }

    override fun onDetachedFromWindow() {
        stopAnimation()
        super.onDetachedFromWindow()
    }

    fun updateCursor(x: Float, y: Float, visible: Boolean) {
        val wasVisible = isCursorVisible
        targetX = x
        targetY = y
        isCursorVisible = visible

        val targetVis = if (visible) View.VISIBLE else View.GONE
        if (sprite.visibility != targetVis) {
            if (visible) {
                getLocationOnScreen(locationOnScreen)
            }
            sprite.visibility = targetVis
        }

        if (!visible) {
            stopAnimation()
            return
        }

        if (!wasVisible) {
            // Snap immediately on first appearance
            displayX = x
            displayY = y
            applyPosition()
            return
        }

        if (!animating) {
            animating = true
            lastFrameNanos = 0L
            Choreographer.getInstance().postFrameCallback(frameCallback)
        }
    }

    private fun stopAnimation() {
        if (animating) {
            animating = false
            Choreographer.getInstance().removeFrameCallback(frameCallback)
        }
    }

    private fun applyPosition() {
        sprite.translationX = displayX - locationOnScreen[0] - TIP_OFFSET
        sprite.translationY = displayY - locationOnScreen[1] - TIP_OFFSET
    }

    private class CursorSpriteView(context: Context) : View(context) {
        private val fillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = Color.WHITE
            style = Paint.Style.FILL
        }

        private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = Color.parseColor("#0F172A")
            style = Paint.Style.STROKE
            strokeWidth = 4f
            strokeJoin = Paint.Join.ROUND
        }

        private val arrowPath = Path().apply {
            val ox = TIP_OFFSET
            val oy = TIP_OFFSET
            val s = 42f
            moveTo(ox, oy)
            lineTo(ox, oy + s)
            lineTo(ox + s * 0.28f, oy + s * 0.72f)
            lineTo(ox + s * 0.50f, oy + s * 1.12f)
            lineTo(ox + s * 0.64f, oy + s * 1.04f)
            lineTo(ox + s * 0.42f, oy + s * 0.65f)
            lineTo(ox + s * 0.75f, oy + s * 0.65f)
            close()
        }

        override fun onDraw(canvas: Canvas) {
            canvas.drawPath(arrowPath, fillPaint)
            canvas.drawPath(arrowPath, strokePaint)
        }
    }

    companion object {
        private const val TIP_OFFSET = 4f
        private const val SPRITE_SIZE = 64
    }
}
