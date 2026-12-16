package com.example.poultrysense

import com.example.poultrysense.data.MonitoringAggregator
import com.example.poultrysense.data.MonitoringCalendar
import com.example.poultrysense.data.models.ChickenSessionDetail
import com.example.poultrysense.data.models.DayBaseline
import com.example.poultrysense.data.models.ScanSession
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Test
import java.util.Calendar

class MonitoringCalendarAndAggregatorTest {

    private fun manilaMillis(year: Int, month: Int, day: Int, hour: Int, minute: Int): Long {
        return Calendar.getInstance(MonitoringCalendar.MANILA_TZ).apply {
            set(Calendar.YEAR, year)
            set(Calendar.MONTH, month - 1)
            set(Calendar.DAY_OF_MONTH, day)
            set(Calendar.HOUR_OF_DAY, hour)
            set(Calendar.MINUTE, minute)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
        }.timeInMillis
    }

    @Test
    fun sameManilaDay_multipleSessions_groupedUnderDay1AndExcludeGaps() {
        val s1Start = manilaMillis(2026, 12, 4, 1, 55)
        val s1End = manilaMillis(2026, 12, 4, 2, 10)
        val s2Start = manilaMillis(2026, 12, 4, 2, 30)
        val s2End = manilaMillis(2026, 12, 4, 3, 0)
        val s3Start = manilaMillis(2026, 12, 4, 4, 0)
        val s3End = manilaMillis(2026, 12, 4, 4, 20)

        val sessions = listOf(
            ScanSession(
                id = "session-3",
                batchId = "batch_6",
                batchName = "Batch #6",
                dayNumber = 1,
                dateKey = "2026-12-04",
                sessionIndexInDay = 3,
                startTimeMillis = s3Start,
                endTimeMillis = s3End,
                durationSec = 1200.0,
                targetDurationMinutes = 240,
                totalFlock = 6,
                healthyCount = 6
            ),
            ScanSession(
                id = "session-1",
                batchId = "batch_6",
                batchName = "Batch #6",
                dayNumber = 1,
                dateKey = "2026-12-04",
                sessionIndexInDay = 1,
                startTimeMillis = s1Start,
                endTimeMillis = s1End,
                durationSec = 900.0,
                targetDurationMinutes = 240,
                totalFlock = 6,
                healthyCount = 6
            ),
            ScanSession(
                id = "session-2",
                batchId = "batch_6",
                batchName = "Batch #6",
                dayNumber = 1,
                dateKey = "2026-12-04",
                sessionIndexInDay = 2,
                startTimeMillis = s2Start,
                endTimeMillis = s2End,
                durationSec = 1800.0,
                targetDurationMinutes = 240,
                totalFlock = 6,
                healthyCount = 6
            )
        )

        val batches = MonitoringAggregator.groupSessionsIntoBatches(sessions)
        assertEquals(1, batches.size)
        val batch = batches.first()
        assertEquals(1, batch.days.size)

        val day1 = batch.days.first()
        assertEquals(1, day1.dayNumber)
        assertEquals("2026-12-04", day1.dateKey)
        assertEquals("December 4, 2026", day1.displayDate)
        assertEquals(3, day1.sessions.size)
        assertEquals(1, day1.sessions[0].sessionIndexInDay)
        assertEquals(2, day1.sessions[1].sessionIndexInDay)
        assertEquals(3, day1.sessions[2].sessionIndexInDay)
        // 15 + 30 + 20 = 65 minutes (3900 seconds), excluding inactive periods
        assertEquals(3900.0, day1.totalRecordedSec, 0.01)
        assertEquals(240, day1.dailyTargetMinutes)

        // Continuing on the same Manila day stays Day 1 (Session 4); next day starts Day 2
        assertEquals(1, MonitoringAggregator.resolveDayNumberForDate(batch.days, "2026-12-04"))
        assertEquals(4, MonitoringAggregator.resolveNextSessionIndexForDate(batch.days, "2026-12-04"))
        assertEquals(2, MonitoringAggregator.resolveDayNumberForDate(batch.days, "2026-12-05"))
        assertEquals(1, MonitoringAggregator.resolveNextSessionIndexForDate(batch.days, "2026-12-05"))
    }

    @Test
    fun crossMidnightRecording_splitsAcrossManilaDays() {
        val start = manilaMillis(2026, 12, 4, 23, 40)
        val end = manilaMillis(2026, 12, 5, 0, 30)

        val segments = MonitoringCalendar.splitIntervalAcrossManilaDays(start, end)
        assertEquals(2, segments.size)

        assertEquals("2026-12-04", segments[0].dateKey)
        assertEquals(1200.0, segments[0].durationSec, 0.01) // 20 min

        assertEquals("2026-12-05", segments[1].dateKey)
        assertEquals(1800.0, segments[1].durationSec, 0.01) // 30 min
    }

    @Test
    fun legacyDuplicateDayOnSameDate_collapsesIntoSingleMonitoringDay() {
        val t1 = manilaMillis(2026, 12, 4, 9, 0)
        val t2 = manilaMillis(2026, 12, 4, 10, 0)
        val sessions = listOf(
            ScanSession(
                id = "session-1",
                batchId = "batch_legacy",
                batchName = "Batch #2",
                dayNumber = 1,
                date = "Dec 4, 2026",
                timestamp = t1,
                durationSec = 600.0
            ),
            ScanSession(
                id = "session-2",
                batchId = "batch_legacy",
                batchName = "Batch #2",
                dayNumber = 2,
                date = "Dec 4, 2026",
                timestamp = t2,
                durationSec = 900.0
            )
        )

        val batches = MonitoringAggregator.groupSessionsIntoBatches(sessions)
        assertEquals(1, batches.size)
        assertEquals(1, batches.first().days.size)
        val day1 = batches.first().days.first()
        assertEquals(1, day1.dayNumber)
        assertEquals(2, day1.sessions.size)
        assertEquals(1500.0, day1.totalRecordedSec, 0.01)
    }

    @Test
    fun combinedSummary_accumulatesResultsAcrossSessionsAndDays() {
        val d1s1 = ScanSession(
            id = "session-1",
            batchId = "batch_9",
            batchName = "Batch #9",
            dayNumber = 1,
            dateKey = "2026-12-04",
            startTimeMillis = manilaMillis(2026, 12, 4, 8, 0),
            endTimeMillis = manilaMillis(2026, 12, 4, 8, 15),
            durationSec = 900.0,
            totalFlock = 5,
            healthyCount = 5,
            illCount = 0,
            dayVerdict = "Healthy",
            dayBaseline = DayBaseline(walkPct = 40.0, peckPct = 20.0, restPct = 25.0, standPct = 15.0, sampleCount = 100),
            chickenDetails = listOf(ChickenSessionDetail(chickenId = 1, anomalyScore = 5, anomalyTier = "Normal"))
        )
        val d1s2 = ScanSession(
            id = "session-2",
            batchId = "batch_9",
            batchName = "Batch #9",
            dayNumber = 1,
            dateKey = "2026-12-04",
            startTimeMillis = manilaMillis(2026, 12, 4, 10, 0),
            endTimeMillis = manilaMillis(2026, 12, 4, 10, 30),
            durationSec = 1800.0,
            totalFlock = 5,
            healthyCount = 4,
            illCount = 1,
            dayVerdict = "Action Needed",
            dayBaseline = DayBaseline(walkPct = 30.0, peckPct = 20.0, restPct = 35.0, standPct = 15.0, sampleCount = 200),
            chickenDetails = listOf(
                ChickenSessionDetail(chickenId = 1, anomalyScore = 5, anomalyTier = "Normal"),
                ChickenSessionDetail(chickenId = 2, anomalyScore = 70, anomalyTier = "Suspicious", geminiSummary = "Lethargic")
            )
        )

        val day1Only = MonitoringAggregator.groupSessionsIntoBatches(listOf(d1s1, d1s2)).first()
        assertEquals("Combined Summary (Day 1)", day1Only.combinedSummary.title)
        assertEquals(1, day1Only.combinedSummary.flaggedBirdCount)
        assertEquals("Action Needed", day1Only.combinedSummary.overallVerdict)

        val d2s1 = d1s1.copy(
            id = "session-3",
            dayNumber = 2,
            dateKey = "2026-12-05",
            startTimeMillis = manilaMillis(2026, 12, 5, 9, 0),
            endTimeMillis = manilaMillis(2026, 12, 5, 9, 40),
            durationSec = 2400.0,
            dayVerdict = "Healthy",
            chickenDetails = listOf(ChickenSessionDetail(chickenId = 1, anomalyScore = 5, anomalyTier = "Normal"))
        )
        val d3s1 = d1s1.copy(
            id = "session-4",
            dayNumber = 3,
            dateKey = "2026-12-06",
            startTimeMillis = manilaMillis(2026, 12, 6, 9, 0),
            endTimeMillis = manilaMillis(2026, 12, 6, 9, 20),
            durationSec = 1200.0,
            dayVerdict = "Healthy",
            chickenDetails = listOf(ChickenSessionDetail(chickenId = 1, anomalyScore = 5, anomalyTier = "Normal"))
        )

        val twoDays = MonitoringAggregator.groupSessionsIntoBatches(listOf(d1s1, d1s2, d2s1)).first()
        assertEquals("Combined Summary (Days 1–2)", twoDays.combinedSummary.title)

        val threeDays = MonitoringAggregator.groupSessionsIntoBatches(listOf(d1s1, d1s2, d2s1, d3s1)).first()
        assertEquals("Combined Summary (Days 1–3)", threeDays.combinedSummary.title)
        assertEquals(3, threeDays.combinedSummary.dayCount)
        assertEquals(4, threeDays.combinedSummary.totalSessions)
        assertEquals(6300.0, threeDays.combinedSummary.totalRecordedSec, 0.01)
        assertEquals(1, threeDays.combinedSummary.flaggedBirdCount)
        assertNotNull(threeDays.combinedSummary.avgBaseline)
    }

    @Test
    fun durationFormatting_handlesSecondsAndMinutesAccurately() {
        assertEquals("45 seconds", MonitoringCalendar.formatDuration(45.0))
        assertEquals("15 minutes", MonitoringCalendar.formatDuration(900.0))
        assertEquals("65 minutes", MonitoringCalendar.formatDuration(3900.0))
    }

    @Test
    fun aggregateBaselines_combinesFeedingAndDrinkingAcrossSessions() {
        val s1 = ScanSession(
            id = "s-1",
            batchId = "batch_feed",
            dayNumber = 1,
            dateKey = "2026-12-16",
            durationSec = 600.0,
            dayBaseline = DayBaseline(
                walkPct = 40.0,
                peckPct = 30.0,
                restPct = 20.0,
                standPct = 10.0,
                sampleCount = 100,
                eatingPct = 20.0,
                drinkingPct = 10.0,
                feedingDurationSec = 120.0,
                drinkingDurationSec = 60.0,
                feedingEvents = 2,
                drinkingEvents = 1
            )
        )
        val s2 = s1.copy(
            id = "s-2",
            dayBaseline = DayBaseline(
                walkPct = 30.0,
                peckPct = 30.0,
                restPct = 25.0,
                standPct = 15.0,
                sampleCount = 100,
                eatingPct = 10.0,
                drinkingPct = 20.0,
                feedingDurationSec = 60.0,
                drinkingDurationSec = 120.0,
                feedingEvents = 1,
                drinkingEvents = 3
            )
        )
        val combined = MonitoringAggregator.aggregateBaselines(listOf(s1, s2))
        assertNotNull(combined)
        assertEquals(15.0, combined!!.eatingPct, 0.01)
        assertEquals(15.0, combined.drinkingPct, 0.01)
        assertEquals(180.0, combined.feedingDurationSec, 0.01)
        assertEquals(180.0, combined.drinkingDurationSec, 0.01)
        assertEquals(3, combined.feedingEvents)
        assertEquals(4, combined.drinkingEvents)
    }
}
