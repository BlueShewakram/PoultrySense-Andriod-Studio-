package com.example.poultrysense.ui.monitor

import kotlin.math.hypot
import kotlin.math.max

/**
 * Pure geometry for [ZoneOverlayView].
 *
 * The video preview uses [android.widget.ImageView.ScaleType.CENTER_CROP], so a
 * normalized frame coordinate is not simply `viewSize * fraction`: the frame is
 * scaled by the larger ratio and centered, and the excess is cropped. This
 * mirrors the mapping in [DetectionOverlayView] so feeder/waterer zones land on
 * exactly the same pixels as the AI boxes.
 */
object ZoneGeometry {

    /** Server-side limits from pipeline/zones.py set_zone(). */
    const val MIN_RADIUS = 0.03f
    const val MAX_RADIUS = 0.35f

    data class FrameTransform(
        val scale: Float,
        val offsetX: Float,
        val offsetY: Float,
        val srcWidth: Int,
        val srcHeight: Int
    )

    enum class Hit { NONE, MOVE, RESIZE }

    fun centerCropTransform(viewW: Int, viewH: Int, srcW: Int, srcH: Int): FrameTransform {
        val w = viewW.coerceAtLeast(1)
        val h = viewH.coerceAtLeast(1)
        val sw = srcW.coerceAtLeast(1)
        val sh = srcH.coerceAtLeast(1)
        val scale = max(w.toFloat() / sw, h.toFloat() / sh)
        return FrameTransform(
            scale = scale,
            offsetX = (w - sw * scale) / 2f,
            offsetY = (h - sh * scale) / 2f,
            srcWidth = sw,
            srcHeight = sh
        )
    }

    /** Normalized frame position -> view pixels. */
    fun toView(nx: Float, ny: Float, t: FrameTransform): Pair<Float, Float> =
        Pair(
            nx * t.srcWidth * t.scale + t.offsetX,
            ny * t.srcHeight * t.scale + t.offsetY
        )

    /** View pixels -> normalized frame position. */
    fun toNormalized(vx: Float, vy: Float, t: FrameTransform): Pair<Float, Float> {
        val sx = t.srcWidth * t.scale
        val sy = t.srcHeight * t.scale
        return Pair(
            if (sx <= 0f) 0f else (vx - t.offsetX) / sx,
            if (sy <= 0f) 0f else (vy - t.offsetY) / sy
        )
    }

    fun clampRadius(r: Float): Float = r.coerceIn(MIN_RADIUS, MAX_RADIUS)

    fun clampCenter(x: Float, y: Float, radius: Float = 0f): Pair<Float, Float> {
        // With a radius, keep the WHOLE zone inside the frame so it is never
        // clipped by the video card (the server compares normalized x and y,
        // so the zone extends `radius` in both axes).
        val r = radius.coerceIn(0f, 0.49f)
        return Pair(x.coerceIn(r, 1f - r), y.coerceIn(r, 1f - r))
    }

    /**
     * Classify a touch at (dx, dy) relative to the zone center.
     * The zone is an ellipse in view space (the server compares normalized
     * x and y independently), so the hit test normalizes by (rx, ry) too.
     */
    fun hitTest(dx: Float, dy: Float, rx: Float, ry: Float, handlePx: Float): Hit {
        if (rx <= 0f || ry <= 0f) return Hit.NONE
        val d = hypot(dx / rx, dy / ry)
        if (d <= 1f) return Hit.MOVE
        val band = 1f + handlePx / minOf(rx, ry)
        return if (d <= band) Hit.RESIZE else Hit.NONE
    }
}
