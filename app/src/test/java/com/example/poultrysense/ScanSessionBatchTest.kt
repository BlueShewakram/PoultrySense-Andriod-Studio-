package com.example.poultrysense

import com.example.poultrysense.data.models.DayBaseline
import com.example.poultrysense.data.models.ScanSession
import org.junit.Assert.assertEquals
import org.junit.Test

class ScanSessionBatchTest {

    @Test
    fun legacySession_fallsBackToIdAndCountsForBatchAndVerdict() {
        val legacyHealthy = ScanSession(
            id = "session-1",
            sessionNumber = "Scan #1",
            barnName = "Main Barn",
            totalFlock = 5,
            healthyCount = 5,
            illCount = 0
        )
        assertEquals("session-1", legacyHealthy.effectiveBatchId)
        assertEquals("Scan #1", legacyHealthy.effectiveBatchName)
        assertEquals("Healthy", legacyHealthy.effectiveDayVerdict)

        val legacyFlagged = legacyHealthy.copy(id = "session-2", illCount = 1)
        assertEquals("Action Needed", legacyFlagged.effectiveDayVerdict)
    }

    @Test
    fun multiDayBatchSession_usesDayBaselineAndExplicitVerdict() {
        val baseline = DayBaseline(
            walkPct = 40.0,
            peckPct = 25.0,
            restPct = 20.0,
            standPct = 15.0,
            dayVerdict = "Healthy",
            sampleCount = 100
        )
        val day2 = ScanSession(
            id = "session-4",
            sessionNumber = "Test Flock Batch • Day 2",
            batchId = "batch_123",
            batchName = "Test Flock Batch",
            dayNumber = 2,
            durationHours = 5,
            dayVerdict = "Monitor Closely",
            dayBaseline = baseline
        )
        assertEquals("batch_123", day2.effectiveBatchId)
        assertEquals("Test Flock Batch", day2.effectiveBatchName)
        assertEquals("Monitor Closely", day2.effectiveDayVerdict)
        assertEquals(40.0, day2.dayBaseline?.walkPct ?: 0.0, 0.01)
    }
}
