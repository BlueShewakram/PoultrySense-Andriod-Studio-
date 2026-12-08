# Overlay Box Smoothing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make on-screen chicken boxes glide smoothly between server payloads using frame-rate-independent easing, bounded dead-reckoning from server velocity, snapping on true teleports, and no client-side extrapolation while coasting.

**Architecture:** Extract the smoothing math into a pure, Android-free `OverlaySmoothing` object that JVM unit tests can pin. `DetectionOverlayView` stores each track's server-reported velocity and coasting state and, on every display frame, dead-reckons the last server box by `velocity * age` (clamped), eases toward it with a `dt`-based exponential factor, snaps when the target jumps beyond `SNAP_DISTANCE_PX`, and adds no offset for coasting tracks (the server already extrapolates those).

**Tech Stack:** Kotlin, Android `View`/`Canvas`, JUnit 4 (already present). No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-04-tracking-id-stability-design.md`

> This plan implements **Part 2 (overlay smoothing)** only. Part 1 (server-side ID stability) is already implemented in `docs/superpowers/plans/2026-12-04-tracking-id-stability.md`.

## Global Constraints

- No new third-party dependencies. JUnit 4 is already a `testImplementation`.
- Do not change detection, behavior/health classification, Gemini, verdict, labels, colors, or history. This is display-only.
- Do not change the server. The overlay consumes the existing `/detections` fields `velocity` (`[vx, vy]` in source px/sec) and `coasting`.
- Keep the public API of `DetectionOverlayView` (`setDetections`, `clear`, `hasActiveTracks`) unchanged.
- Keep the existing constants: `MAX_EXTRAPOLATION_PX = 24f`, `MAX_EXTRAPOLATION_SEC = 0.08f`, `SMOOTH_TAU_SEC = 0.030f`, `SNAP_DISTANCE_PX = 120f`.
- Tests run on the JVM: `.\gradlew.bat :app:testDebugUnitTest`. No Robolectric or device is required for Task 1.
- Target case: fixed camera, 2–3 birds.

## Review Focus

1. A bird that stops abruptly — the stale velocity must not fling the box. The age and offset clamps bound the lead to 24 px / 80 ms. Tested by `extrapolationClampsAge`, `extrapolationClampsDistance`, and `zeroVelocityAddsNoOffset` in Task 1.
2. A reused display ID that teleports to a different bird — the box must snap instead of gliding across the frame. Tested by `snapTriggersBeyondThreshold` and `noSnapAtOrBelowThreshold` in Task 1.
3. A coasting box — the client must not double-extrapolate a box the server is already predicting. Tested by `coastingHoldsPosition` in Task 1.
4. A payload with null, empty, or short `velocity`, or a null `coasting` flag — parsing must default to zero/not-coasting and never crash. Tested by `velocityFromValidPair` and `velocityFromMissingValuesIsZero` in Task 1.
5. A slow display or a long gap between draws — the smoothing factor must stay bounded and never overshoot. Tested by `smoothingFactorMatchesExponentialFormula`, `factorStaysWithinUnitInterval`, and `zeroDeltaTimeDoesNotMove` in Task 1.

---

## File Structure

- Create `app/src/main/java/com/example/poultrysense/ui/monitor/OverlaySmoothing.kt` — pure smoothing and dead-reckoning math.
- Create `app/src/test/java/com/example/poultrysense/OverlaySmoothingTest.kt` — JVM unit tests for that math.
- Modify `app/src/main/java/com/example/poultrysense/ui/monitor/DetectionOverlayView.kt` — store velocity/coasting and use the helper in `onDraw`.

---

### Task 1: Pure smoothing and dead-reckoning math

**Files:**
- Create: `app/src/main/java/com/example/poultrysense/ui/monitor/OverlaySmoothing.kt`
- Test: `app/src/test/java/com/example/poultrysense/OverlaySmoothingTest.kt`

**Interfaces:**
- Produces: `OverlaySmoothing.Offset(dx: Float, dy: Float)` — a plain data class.
- Produces: `OverlaySmoothing.smoothingFactor(dtSec: Float, tauSec: Float): Float` — the exponential-easing factor in `[0, 1]`; returns `0` for `dtSec <= 0` and `1` for `tauSec <= 0`.
- Produces: `OverlaySmoothing.velocityFrom(velocity: List<Double>?): Offset` — parses the server pair; returns `(0, 0)` when null or shorter than two elements.
- Produces: `OverlaySmoothing.extrapolationOffset(velocityX: Float, velocityY: Float, ageSec: Float, maxOffsetPx: Float, maxAgeSec: Float, coasting: Boolean): Offset` — dead-reckoning displacement, clamped by age and magnitude; `(0, 0)` when `coasting`.
- Produces: `OverlaySmoothing.exceedsSnapDistance(currentCenterX: Float, currentCenterY: Float, targetCenterX: Float, targetCenterY: Float, snapDistancePx: Float): Boolean` — strict `>`.

- [ ] **Step 1: Write the failing tests**

`app/src/test/java/com/example/poultrysense/OverlaySmoothingTest.kt`:

```kotlin
package com.example.poultrysense

import com.example.poultrysense.ui.monitor.OverlaySmoothing
import kotlin.math.exp
import kotlin.math.hypot
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class OverlaySmoothingTest {

    @Test
    fun smoothingFactorMatchesExponentialFormula() {
        val tau = 0.030f
        val dt = 1f / 60f
        assertEquals(1f - exp(-dt / tau), OverlaySmoothing.smoothingFactor(dt, tau), 1e-6f)
    }

    @Test
    fun smoothingFactorIsFrameRateIndependent() {
        val tau = 0.030f
        val oneStep = OverlaySmoothing.smoothingFactor(1f / 60f, tau)
        val halfStep = OverlaySmoothing.smoothingFactor(1f / 120f, tau)
        val twoHalfSteps = 1f - (1f - halfStep) * (1f - halfStep)
        assertEquals(oneStep, twoHalfSteps, 1e-5f)
    }

    @Test
    fun zeroDeltaTimeDoesNotMove() {
        assertEquals(0f, OverlaySmoothing.smoothingFactor(0f, 0.030f), 0f)
    }

    @Test
    fun factorStaysWithinUnitInterval() {
        val factor = OverlaySmoothing.smoothingFactor(10f, 0.030f)
        assertTrue(factor in 0f..1f)
    }

    @Test
    fun nonPositiveTauSnaps() {
        assertEquals(1f, OverlaySmoothing.smoothingFactor(0.016f, 0f), 0f)
    }

    @Test
    fun velocityFromValidPair() {
        val v = OverlaySmoothing.velocityFrom(listOf(12.5, -3.0))
        assertEquals(12.5f, v.dx, 0f)
        assertEquals(-3.0f, v.dy, 0f)
    }

    @Test
    fun velocityFromMissingValuesIsZero() {
        assertEquals(OverlaySmoothing.Offset(0f, 0f), OverlaySmoothing.velocityFrom(null))
        assertEquals(OverlaySmoothing.Offset(0f, 0f), OverlaySmoothing.velocityFrom(emptyList()))
        assertEquals(OverlaySmoothing.Offset(0f, 0f), OverlaySmoothing.velocityFrom(listOf(9.0)))
    }

    @Test
    fun extrapolationUsesVelocityTimesAge() {
        val o = OverlaySmoothing.extrapolationOffset(100f, -50f, 0.02f, 24f, 0.08f, false)
        assertEquals(2f, o.dx, 1e-4f)
        assertEquals(-1f, o.dy, 1e-4f)
    }

    @Test
    fun extrapolationClampsAge() {
        val o = OverlaySmoothing.extrapolationOffset(100f, 0f, 1f, 1000f, 0.08f, false)
        assertEquals(8f, o.dx, 1e-4f)
        assertEquals(0f, o.dy, 1e-4f)
    }

    @Test
    fun extrapolationClampsDistance() {
        val o = OverlaySmoothing.extrapolationOffset(300f, 400f, 0.08f, 24f, 0.08f, false)
        assertEquals(24f, hypot(o.dx, o.dy), 1e-3f)
    }

    @Test
    fun zeroVelocityAddsNoOffset() {
        val o = OverlaySmoothing.extrapolationOffset(0f, 0f, 0.05f, 24f, 0.08f, false)
        assertEquals(0f, o.dx, 0f)
        assertEquals(0f, o.dy, 0f)
    }

    @Test
    fun coastingHoldsPosition() {
        val o = OverlaySmoothing.extrapolationOffset(100f, 50f, 0.05f, 24f, 0.08f, true)
        assertEquals(0f, o.dx, 0f)
        assertEquals(0f, o.dy, 0f)
    }

    @Test
    fun negativeAgeIsClampedToZero() {
        val o = OverlaySmoothing.extrapolationOffset(100f, 50f, -1f, 24f, 0.08f, false)
        assertEquals(0f, o.dx, 0f)
        assertEquals(0f, o.dy, 0f)
    }

    @Test
    fun snapTriggersBeyondThreshold() {
        assertTrue(OverlaySmoothing.exceedsSnapDistance(0f, 0f, 121f, 0f, 120f))
    }

    @Test
    fun noSnapAtOrBelowThreshold() {
        assertFalse(OverlaySmoothing.exceedsSnapDistance(0f, 0f, 120f, 0f, 120f))
        assertFalse(OverlaySmoothing.exceedsSnapDistance(0f, 0f, 30f, 40f, 120f))
    }
}
```

- [ ] **Step 2: Run the test to verify it fails**

Run:
```
.\gradlew.bat :app:testDebugUnitTest --tests "com.example.poultrysense.OverlaySmoothingTest"
```
Expected: compilation fails with unresolved references to `OverlaySmoothing`.

- [ ] **Step 3: Implement `OverlaySmoothing`**

`app/src/main/java/com/example/poultrysense/ui/monitor/OverlaySmoothing.kt`:

```kotlin
package com.example.poultrysense.ui.monitor

import kotlin.math.exp
import kotlin.math.hypot

/**
 * Pure, Android-free overlay smoothing math so it can be unit tested on the JVM.
 * Units are source pixels and seconds throughout.
 */
object OverlaySmoothing {

    data class Offset(val dx: Float, val dy: Float)

    /** First-order exponential easing factor for one frame of [dtSec]. */
    fun smoothingFactor(dtSec: Float, tauSec: Float): Float {
        if (tauSec <= 0f) return 1f
        if (dtSec <= 0f) return 0f
        return 1f - exp(-dtSec / tauSec)
    }

    /** Parses the server's `[vx, vy]` pair; missing values mean "not moving". */
    fun velocityFrom(velocity: List<Double>?): Offset {
        if (velocity == null || velocity.size < 2) return Offset(0f, 0f)
        return Offset(velocity[0].toFloat(), velocity[1].toFloat())
    }

    /**
     * Displacement to add to the last server box after [ageSec] without a
     * refresh. The age is capped at [maxAgeSec] and the displacement at
     * [maxOffsetPx], so a stale velocity cannot fling the box. Coasting boxes
     * are already extrapolated by the server, so the client adds nothing.
     */
    fun extrapolationOffset(
        velocityX: Float,
        velocityY: Float,
        ageSec: Float,
        maxOffsetPx: Float,
        maxAgeSec: Float,
        coasting: Boolean,
    ): Offset {
        if (coasting) return Offset(0f, 0f)
        val clampedAge = ageSec.coerceAtLeast(0f).coerceAtMost(maxAgeSec.coerceAtLeast(0f))
        var dx = velocityX * clampedAge
        var dy = velocityY * clampedAge
        val distance = hypot(dx, dy)
        val limit = maxOffsetPx.coerceAtLeast(0f)
        if (distance > limit && distance > 0f) {
            val scale = limit / distance
            dx *= scale
            dy *= scale
        }
        return Offset(dx, dy)
    }

    /** True when the target jumped far enough to be a new position, not motion. */
    fun exceedsSnapDistance(
        currentCenterX: Float,
        currentCenterY: Float,
        targetCenterX: Float,
        targetCenterY: Float,
        snapDistancePx: Float,
    ): Boolean = hypot(targetCenterX - currentCenterX, targetCenterY - currentCenterY) > snapDistancePx
}
```

- [ ] **Step 4: Run the test to verify it passes**

Run:
```
.\gradlew.bat :app:testDebugUnitTest --tests "com.example.poultrysense.OverlaySmoothingTest"
```
Expected: `BUILD SUCCESSFUL`; all `OverlaySmoothingTest` tests pass.

- [ ] **Step 5: Commit**

```bash
git add app/src/main/java/com/example/poultrysense/ui/monitor/OverlaySmoothing.kt app/src/test/java/com/example/poultrysense/OverlaySmoothingTest.kt
git commit -m "feat(overlay): add pure box smoothing math"
```

---

### Task 2: Use server velocity and coasting in DetectionOverlayView

**Files:**
- Modify: `app/src/main/java/com/example/poultrysense/ui/monitor/DetectionOverlayView.kt`

**Interfaces:**
- Consumes: `OverlaySmoothing.Offset`, `velocityFrom`, `smoothingFactor`, `extrapolationOffset`, and `exceedsSnapDistance` from Task 1. `OverlaySmoothing` is in the same package, so no import is needed.

- [ ] **Step 1: Store velocity and coasting on each track**

In `TrackedBox`, add two properties (keep every existing property and default):

```kotlin
var velocity: OverlaySmoothing.Offset = OverlaySmoothing.Offset(0f, 0f),
var coasting: Boolean = false,
```

- [ ] **Step 2: Parse the payload in `setDetections`**

Inside `incoming.forEach { pending -> ... }`, after `val trackId = item.trackId ?: 0`, add:

```kotlin
val velocity = OverlaySmoothing.velocityFrom(item.velocity)
val coasting = item.coasting == true
```

In the `if (existing != null)` branch, add:

```kotlin
existing.velocity = velocity
existing.coasting = coasting
```

In the `TrackedBox(...)` constructor call for a new track, add:

```kotlin
velocity = velocity,
coasting = coasting,
```

- [ ] **Step 3: Rename the draw clock**

Rename `lastFrameTimeMs` to `lastDrawTimeMs` in its declaration and in `onDraw`. Delete the `lastFrameTimeMs = now` assignment from `setDetections`; only `onDraw` advances this clock, so `dtSec` measures display frames rather than payload arrivals.

- [ ] **Step 4: Replace the fixed lerp with dead-reckoning and dt smoothing**

At the top of `onDraw`, replace the unused `val smooth = 1f - exp(...)` line with:

```kotlin
val smooth = OverlaySmoothing.smoothingFactor(dtSec, SMOOTH_TAU_SEC)
```

Replace the `if (track.isAlive) { ... }` branch with:

```kotlin
if (track.isAlive) {
    val ageSec = ((now - track.lastSeenMs) / 1000f).coerceAtLeast(0f)
    val offset = OverlaySmoothing.extrapolationOffset(
        velocityX = track.velocity.dx,
        velocityY = track.velocity.dy,
        ageSec = ageSec,
        maxOffsetPx = MAX_EXTRAPOLATION_PX,
        maxAgeSec = MAX_EXTRAPOLATION_SEC,
        coasting = track.coasting,
    )
    val predictedLeft = track.targetRect.left + offset.dx
    val predictedTop = track.targetRect.top + offset.dy
    val predictedRight = track.targetRect.right + offset.dx
    val predictedBottom = track.targetRect.bottom + offset.dy

    val jumped = OverlaySmoothing.exceedsSnapDistance(
        track.currentRect.centerX(),
        track.currentRect.centerY(),
        (predictedLeft + predictedRight) * 0.5f,
        (predictedTop + predictedBottom) * 0.5f,
        SNAP_DISTANCE_PX,
    )
    if (jumped) {
        track.currentRect.set(predictedLeft, predictedTop, predictedRight, predictedBottom)
    } else {
        track.currentRect.left = lerp(track.currentRect.left, predictedLeft, smooth)
        track.currentRect.top = lerp(track.currentRect.top, predictedTop, smooth)
        track.currentRect.right = lerp(track.currentRect.right, predictedRight, smooth)
        track.currentRect.bottom = lerp(track.currentRect.bottom, predictedBottom, smooth)
    }
    track.currentAlpha = 1f

    val diff = Math.abs(track.currentRect.left - predictedLeft) +
               Math.abs(track.currentRect.top - predictedTop) +
               Math.abs(track.currentRect.right - predictedRight) +
               Math.abs(track.currentRect.bottom - predictedBottom)
    if (diff > 0.15f) {
        needsAnotherFrame = true
    }
}
```

Remove the now-unused `kotlin.math.abs`, `kotlin.math.exp`, and `kotlin.math.hypot` imports. The file already uses `Math.abs`/`Math.hypot`, so those imports were unused or become unused.

- [ ] **Step 5: Build and run all unit tests**

Run:
```
.\gradlew.bat :app:compileDebugKotlin
.\gradlew.bat :app:testDebugUnitTest
```
Expected: both `BUILD SUCCESSFUL`; `OverlaySmoothingTest` and the existing JVM tests pass.

- [ ] **Step 6: Manual on-device check (when a device is available)**

Install the debug APK, open the Monitor screen, and watch a bird walk. Expected: the box glides between detections without trailing a full step; a bird that stops settles within ~80 ms / 24 px; a reused ID snaps instead of gliding across the frame; labels, colors, and behavior text are unchanged. Record the result; if ADB is unavailable, note the check as pending rather than claiming it passed.

- [ ] **Step 7: Commit**

```bash
git add app/src/main/java/com/example/poultrysense/ui/monitor/DetectionOverlayView.kt
git commit -m "feat(overlay): smooth boxes with dt easing and server velocity"
```
