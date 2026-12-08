package com.example.poultrysense

import android.util.Log
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import com.example.poultrysense.data.CheckupSessionManager
import com.example.poultrysense.data.FirebaseConfig
import com.example.poultrysense.data.UserPreferences
import com.example.poultrysense.data.models.ChickenSessionDetail
import com.example.poultrysense.data.models.DayBaseline
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * One-off seeding test: stores the completed still-image system scan the same
 * way MonitorFragment does when a farmer stops a monitoring session.
 *
 * Run manually with adb shell am instrument; not part of the normal test suite.
 */
@RunWith(AndroidJUnit4::class)
class HistorySeedTest {

    @Test
    fun seedCompletedScan() {
        val ctx = InstrumentationRegistry.getInstrumentation().targetContext

        val existing = CheckupSessionManager.getCompletedSessions(ctx)
            .firstOrNull { it.batchName == "Batch #14" }
        if (existing != null) {
            Log.i("HistorySeed", "already seeded: ${existing.id} ${existing.sessionNumber}")
            return
        }

        val details = listOf(
            ChickenSessionDetail(
                chickenId = 1,
                anomalyScore = 95,
                anomalyTier = "High Concern",
                behavior = "recumbent",
                geminiSummary = "The chicken displays severe prostration and collapse with its head " +
                    "extended flat onto the ground, ruffled feathers, and a darkened comb. Telemetry " +
                    "indicates heat stress (30.5\u00b0C) and near-zero optical motion (0.06 px/frame), " +
                    "pointing to acute heat stroke, severe exhaustion, or systemic illness.",
                geminiVerified = true
            ),
            ChickenSessionDetail(
                chickenId = 2,
                anomalyScore = 40,
                anomalyTier = "Monitor",
                behavior = "recumbent",
                geminiSummary = "The ambient temperature is 30.5\u00b0C, which exceeds the normal " +
                    "thermal comfort range and triggers heat stress conditions. While the chicken's " +
                    "plumage and comb appear healthy, the low motion and stationary resting behavior " +
                    "combined with elevated heat suggest mild environmental discomfort and heat stress.",
                geminiVerified = true
            )
        )

        val baseline = DayBaseline(
            walkPct = 0.0,
            peckPct = 0.0,
            restPct = 25.4,
            standPct = 12.1,
            recumbentPct = 62.5,
            avgMotion = 0.1,
            dominantBehavior = "recumbent",
            dayVerdict = "Critical Alert",
            verdictReason = "1 bird immobile / unable to walk \u2014 immediate check required",
            sampleCount = 355
        )

        val (batchId, batchName) = CheckupSessionManager.createNewBatch(ctx, "Batch #14")

        val session = CheckupSessionManager.recordCompletedSession(
            context = ctx,
            totalFlock = 2,
            healthyCount = 1,
            illCount = 1,
            barnName = "Rochhehe",
            zoneName = "Zone 1 (Main Pen)",
            chickenDetails = details,
            batchId = batchId,
            batchName = batchName,
            dayNumber = 1,
            durationHours = 1,
            durationSec = 156.3,
            dayVerdict = "Critical Alert",
            dayBaseline = baseline
        )

        Log.i("HistorySeed", "saved: id=${session.id} number=${session.sessionNumber} " +
            "verdict=${session.dayVerdict} birds=${session.totalFlock} batch=$batchId")

        val saved = CheckupSessionManager.getCompletedSessions(ctx).firstOrNull()
        assertNotNull(saved)
        assertEquals(session.id, saved!!.id)
        assertEquals("Batch #14", saved.batchName)
        assertEquals(2, saved.totalFlock)
        assertEquals(1, saved.illCount)

        // Let the fire-and-forget cloud write finish before the process exits.
        Thread.sleep(4000)
    }

    /**
     * Reads the seeded record back from the same cloud node the app restores
     * History from, proving the fire-and-forget write actually landed.
     */
    @Test
    fun verifyCloudRecord() {
        val ctx = InstrumentationRegistry.getInstrumentation().targetContext
        val uid = UserPreferences.getCachedUser(ctx)?.uid
        assertTrue("no cached signed-in uid", !uid.isNullOrBlank())

        val latch = CountDownLatch(1)
        var found = false
        var payload = ""
        var error: String? = null

        val ref = FirebaseConfig.database()
            .getReference("users").child(uid!!).child("scan_history").child("session-10")
        ref.get()
            .addOnSuccessListener { snapshot ->
                found = snapshot.exists()
                payload = snapshot.value?.toString() ?: ""
                latch.countDown()
            }
            .addOnFailureListener { exc ->
                error = exc.message
                latch.countDown()
            }

        assertTrue("cloud read timed out", latch.await(25, TimeUnit.SECONDS))
        Log.i("HistorySeed", "cloud session-10 exists=$found error=$error")
        Log.i("HistorySeed", "cloud session-10 payload=$payload")

        assertTrue("cloud session-10 missing: $error", found)
        assertTrue("cloud batchName wrong: $payload", payload.contains("Batch #14"))
        assertTrue("cloud totalFlock wrong: $payload", payload.contains("totalFlock=2"))
    }
}
