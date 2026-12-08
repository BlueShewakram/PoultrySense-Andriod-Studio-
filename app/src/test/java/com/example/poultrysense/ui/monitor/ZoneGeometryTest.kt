package com.example.poultrysense.ui.monitor

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * Pure geometry used by [ZoneOverlayView]: a centerCrop frame transform that
 * matches DetectionOverlayView, plus clamping and hit-testing for drag/resize.
 */
class ZoneGeometryTest {

    @Test
    fun centerCropTransform_mapsFrameIntoView() {
        // 576x1024 video inside a 1080x800 view: scale = max(1080/576, 800/1024) = 1.875
        val t = ZoneGeometry.centerCropTransform(1080, 800, 576, 1024)
        assertEquals(1.875f, t.scale, 1e-4f)
        // Video height at that scale is 1920 > 800, so it is cropped vertically.
        assertEquals(0f, t.offsetX, 1e-3f)
        assertEquals((800f - 1024f * 1.875f) / 2f, t.offsetY, 1e-3f)
    }

    @Test
    fun toView_centerMapsToViewCenter() {
        // A zone at the middle of the frame must land in the middle of the view,
        // for ANY source aspect (this is what centerCrop guarantees).
        val t = ZoneGeometry.centerCropTransform(970, 665, 576, 1024)
        val p = ZoneGeometry.toView(0.5f, 0.5f, t)
        assertEquals(485f, p.first, 1f)
        assertEquals(332.5f, p.second, 1f)
    }

    @Test
    fun viewToNormalized_roundTrips() {
        val t = ZoneGeometry.centerCropTransform(1080, 800, 576, 1024)
        val p = ZoneGeometry.toView(0.25f, 0.5f, t)
        val n = ZoneGeometry.toNormalized(p.first, p.second, t)
        assertEquals(0.25f, n.first, 1e-4f)
        assertEquals(0.5f, n.second, 1e-4f)
    }

    @Test
    fun radius_isClampedToServerLimits() {
        assertEquals(ZoneGeometry.MIN_RADIUS, ZoneGeometry.clampRadius(0.001f), 1e-6f)
        assertEquals(ZoneGeometry.MAX_RADIUS, ZoneGeometry.clampRadius(9f), 1e-6f)
        assertEquals(0.1f, ZoneGeometry.clampRadius(0.1f), 1e-6f)
    }

    @Test
    fun center_isClampedToFrame() {
        val c = ZoneGeometry.clampCenter(-0.4f, 1.7f)
        assertEquals(0f, c.first, 1e-6f)
        assertEquals(1f, c.second, 1e-6f)
    }

    @Test
    fun center_isClampedSoTheWholeZoneStaysInside() {
        // radius 0.1 -> the center may only move within [0.1, 0.9]
        val c = ZoneGeometry.clampCenter(-0.4f, 1.7f, radius = 0.1f)
        assertEquals(0.1f, c.first, 1e-6f)
        assertEquals(0.9f, c.second, 1e-6f)
    }

    @Test
    fun hitTest_moveResizeOrNone() {
        // Ellipse of rx=100, ry=50 with a 24px resize band.
        assertEquals(ZoneGeometry.Hit.MOVE, ZoneGeometry.hitTest(10f, 5f, 100f, 50f, handlePx = 24f))
        assertEquals(ZoneGeometry.Hit.RESIZE, ZoneGeometry.hitTest(112f, 0f, 100f, 50f, handlePx = 24f))
        assertEquals(ZoneGeometry.Hit.NONE, ZoneGeometry.hitTest(400f, 0f, 100f, 50f, handlePx = 24f))
    }
}
