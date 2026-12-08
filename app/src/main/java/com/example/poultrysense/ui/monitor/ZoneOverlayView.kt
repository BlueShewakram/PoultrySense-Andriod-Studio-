package com.example.poultrysense.ui.monitor

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Typeface
import android.util.AttributeSet
import android.util.TypedValue
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.view.View

/**
 * Draws and edits the feeder/waterer ROI zones on top of the camera preview.
 *
 * Zones are stored as normalized frame coordinates (same units the AI server
 * uses in pipeline/zones.py). While a zone is being edited it can be dragged to
 * move and pulled from its edge to resize; every gesture is clamped to the
 * server's accepted ranges. The view only consumes touches in edit mode so the
 * live preview keeps its normal behavior otherwise.
 */
class ZoneOverlayView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null,
    defStyleAttr: Int = 0
) : View(context, attrs, defStyleAttr) {

    data class Zone(var name: String, var x: Float, var y: Float, var radius: Float)

    private val zones = linkedMapOf<String, Zone>()
    private var sourceWidth = 640
    private var sourceHeight = 480
    private var dragMode = ZoneGeometry.Hit.NONE
    private var lastTouchX = 0f
    private var lastTouchY = 0f

    /** Zone currently being edited, or null when the overlay is passive. */
    var editingZone: String? = null
        private set

    /** Called on finger-up with the final position/size of the edited zone. */
    var onZoneCommitted: ((Zone) -> Unit)? = null

    private val density = resources.displayMetrics.density
    private val handlePx = 34f * density

    private val fillPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val strokePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.STROKE
        strokeWidth = 2.5f * density
    }
    private val handlePaint = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.FILL }
    private val textPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.WHITE
        textSize = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, 11f, resources.displayMetrics)
        typeface = Typeface.create(Typeface.SANS_SERIF, Typeface.BOLD)
    }
    private val textBgPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        style = Paint.Style.FILL
        color = Color.argb(170, 15, 23, 42)
    }

    fun setSourceSize(width: Int, height: Int) {
        if (width == sourceWidth && height == sourceHeight) return
        sourceWidth = width.coerceAtLeast(1)
        sourceHeight = height.coerceAtLeast(1)
        invalidate()
    }

    /** Replace the known zones. Passing null for a name removes it. */
    fun setZones(feeder: Zone?, waterer: Zone?) {
        zones.clear()
        feeder?.let { zones["feeder"] = it }
        waterer?.let { zones["waterer"] = it }
        invalidate()
    }

    fun clearZones() {
        zones.clear()
        editingZone = null
        invalidate()
    }

    /** Enter edit mode for [name]; creates the zone at the frame center if absent. */
    fun beginEdit(name: String) {
        editingZone = name
        if (name !in zones) zones[name] = Zone(name, 0.5f, 0.5f, 0.10f)
        invalidate()
    }

    fun cancelEdit() {
        editingZone = null
        dragMode = ZoneGeometry.Hit.NONE
        invalidate()
    }

    private fun transform() =
        ZoneGeometry.centerCropTransform(width, height, sourceWidth, sourceHeight)

    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        if (width == 0 || height == 0) return
        val t = transform()
        for (zone in zones.values) {
            val color = if (zone.name == "feeder") FEEDER_COLOR else WATERER_COLOR
            val (vx, vy) = ZoneGeometry.toView(zone.x, zone.y, t)
            val rx = zone.radius * sourceWidth * t.scale
            val ry = zone.radius * sourceHeight * t.scale
            val isEditing = zone.name == editingZone

            fillPaint.color = Color.argb(if (isEditing) 70 else 40, Color.red(color), Color.green(color), Color.blue(color))
            strokePaint.color = color
            canvas.drawOval(vx - rx, vy - ry, vx + rx, vy + ry, fillPaint)
            canvas.drawOval(vx - rx, vy - ry, vx + rx, vy + ry, strokePaint)

            val label = "${zone.name.replaceFirstChar { it.uppercase() }} ${(zone.radius * 100).toInt()}%"
            val tw = textPaint.measureText(label)
            val pad = 5f * density
            val lx = (vx - tw / 2f).coerceIn(0f, (width - tw - pad * 2).coerceAtLeast(0f))
            val ly = (vy - ry - 8f * density).coerceIn(textPaint.textSize + pad, height.toFloat())
            canvas.drawRoundRect(lx - pad, ly - textPaint.textSize - pad / 2, lx + tw + pad, ly + pad, 4f * density, 4f * density, textBgPaint)
            canvas.drawText(label, lx, ly, textPaint)

            if (isEditing) {
                // Right-edge resize handle (large enough to grab easily).
                handlePaint.color = Color.argb(90, Color.red(color), Color.green(color), Color.blue(color))
                canvas.drawCircle(vx + rx, vy, 22f * density, handlePaint)
                handlePaint.color = color
                canvas.drawCircle(vx + rx, vy, 12f * density, handlePaint)
                handlePaint.color = Color.WHITE
                canvas.drawCircle(vx + rx, vy, 5f * density, handlePaint)
            }
        }
    }

    // Pinch-to-resize: the most natural gesture for changing the zone size.
    private val scaleDetector = ScaleGestureDetector(
        context,
        object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
            override fun onScale(detector: ScaleGestureDetector): Boolean {
                val editing = editingZone ?: return false
                val zone = zones[editing] ?: return false
                zone.radius = ZoneGeometry.clampRadius(zone.radius * detector.scaleFactor)
                invalidate()
                return true
            }
        }
    )

    override fun onTouchEvent(event: MotionEvent): Boolean {
        val editing = editingZone ?: return false
        val zone = zones[editing] ?: return false
        if (width == 0 || height == 0) return false

        scaleDetector.onTouchEvent(event)
        if (scaleDetector.isInProgress) {
            if (event.actionMasked == MotionEvent.ACTION_UP ||
                event.actionMasked == MotionEvent.ACTION_CANCEL
            ) {
                commit(zone)
            }
            return true
        }

        val t = transform()
        val (vx, vy) = ZoneGeometry.toView(zone.x, zone.y, t)
        val rx = zone.radius * sourceWidth * t.scale
        val ry = zone.radius * sourceHeight * t.scale

        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                // Keep the parent ScrollView from stealing the drag mid-gesture.
                parent?.requestDisallowInterceptTouchEvent(true)
                // Grabbing the handle resizes; touching anywhere else moves.
                val handleDist = kotlin.math.hypot(event.x - (vx + rx), event.y - vy)
                dragMode = if (handleDist <= handlePx) ZoneGeometry.Hit.RESIZE else ZoneGeometry.Hit.MOVE
                lastTouchX = event.x
                lastTouchY = event.y
                return true
            }
            MotionEvent.ACTION_MOVE -> {
                when (dragMode) {
                    ZoneGeometry.Hit.MOVE -> {
                        // Relative drag: the zone follows the finger without jumping.
                        val scaleX = sourceWidth * t.scale
                        val scaleY = sourceHeight * t.scale
                        if (scaleX > 0f && scaleY > 0f) {
                            val c = ZoneGeometry.clampCenter(
                                zone.x + (event.x - lastTouchX) / scaleX,
                                zone.y + (event.y - lastTouchY) / scaleY,
                                radius = zone.radius
                            )
                            zone.x = c.first
                            zone.y = c.second
                        }
                    }
                    ZoneGeometry.Hit.RESIZE -> {
                        val nx = (event.x - vx) / (sourceWidth * t.scale)
                        val ny = (event.y - vy) / (sourceHeight * t.scale)
                        val r = kotlin.math.hypot(nx.toDouble(), ny.toDouble()).toFloat()
                        zone.radius = ZoneGeometry.clampRadius(r)
                    }
                    ZoneGeometry.Hit.NONE -> {}
                }
                lastTouchX = event.x
                lastTouchY = event.y
                invalidate()
                return true
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                parent?.requestDisallowInterceptTouchEvent(false)
                if (event.actionMasked == MotionEvent.ACTION_UP && dragMode != ZoneGeometry.Hit.NONE) {
                    commit(zone)
                }
                dragMode = ZoneGeometry.Hit.NONE
                return true
            }
        }
        return true
    }

    private fun commit(zone: Zone) {
        onZoneCommitted?.invoke(Zone(zone.name, zone.x, zone.y, zone.radius))
    }

    private companion object {
        val FEEDER_COLOR = Color.parseColor("#F59E0B")
        val WATERER_COLOR = Color.parseColor("#3B82F6")
    }
}
