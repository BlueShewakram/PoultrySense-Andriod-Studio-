package com.example.poultrysense.data

import com.example.poultrysense.data.models.ChickenSessionDetail
import com.example.poultrysense.data.models.CombinedBatchSummary
import com.example.poultrysense.data.models.DayBaseline
import com.example.poultrysense.data.models.MonitoringDayGroup
import com.example.poultrysense.data.models.ScanSession
import java.util.Locale
import kotlin.math.roundToInt

/**
 * Pure JVM aggregator that organizes ScanSession records into batches, calendar monitoring days
 * (Asia/Manila), individual sessions, daily totals, and cumulative health/anomaly summaries.
 */
object MonitoringAggregator {

    data class BatchGroupData(
        val batchId: String,
        val batchName: String,
        val barnName: String,
        val zoneName: String,
        val isCompleted: Boolean,
        val latestDayNumber: Int,
        val latestDateKey: String,
        val latestVerdict: String,
        val days: List<MonitoringDayGroup>,
        val combinedSummary: CombinedBatchSummary
    )

    fun groupSessionsIntoBatches(
        sessions: List<ScanSession>,
        nowMillis: Long = System.currentTimeMillis()
    ): List<BatchGroupData> {
        if (sessions.isEmpty()) return emptyList()

        return sessions.groupBy { it.effectiveBatchId }
            .map { (batchId, batchSessions) ->
                buildBatchGroup(batchId, batchSessions, nowMillis)
            }
            .sortedByDescending { batch ->
                batch.days.maxOfOrNull { day ->
                    day.sessions.maxOfOrNull { it.effectiveEndTimeMillis.coerceAtLeast(it.timestamp) } ?: 0L
                } ?: 0L
            }
    }

    fun buildBatchGroup(
        batchId: String,
        batchSessions: List<ScanSession>,
        nowMillis: Long = System.currentTimeMillis()
    ): BatchGroupData {
        val groupedByDate = batchSessions.groupBy { it.effectiveDateKey }

        val sortedDateEntries = groupedByDate.entries.sortedWith(
            compareBy<Map.Entry<String, List<ScanSession>>> { entry ->
                MonitoringCalendar.parseDateKey(entry.key)?.time ?: Long.MAX_VALUE
            }.thenBy { entry ->
                entry.value.minOfOrNull { it.dayNumber } ?: Int.MAX_VALUE
            }.thenBy { entry ->
                entry.value.minOfOrNull { it.effectiveStartTimeMillis.coerceAtLeast(it.timestamp) } ?: Long.MAX_VALUE
            }
        )

        val days = sortedDateEntries.mapIndexed { idx, (dateKey, rawDaySessions) ->
            val dayNum = idx + 1
            buildDayGroup(
                batchId = batchId,
                dayNumber = dayNum,
                dateKey = dateKey,
                rawSessions = rawDaySessions
            )
        }

        val latestDay = days.last()
        val latestSession = batchSessions.maxByOrNull {
            maxOf(it.effectiveEndTimeMillis, it.timestamp)
        } ?: latestDay.sessions.last()
        val isCompleted = batchSessions.any { it.isBatchCompleted }
        val combinedSummary = buildCombinedSummary(batchId, days, nowMillis)

        return BatchGroupData(
            batchId = batchId,
            batchName = latestSession.effectiveBatchName,
            barnName = latestSession.barnName.ifBlank { "Main Barn" },
            zoneName = latestSession.zoneName.ifBlank { "Zone 1" },
            isCompleted = isCompleted,
            latestDayNumber = latestDay.dayNumber,
            latestDateKey = latestDay.dateKey,
            latestVerdict = latestDay.dayVerdict,
            days = days,
            combinedSummary = combinedSummary
        )
    }

    private fun buildDayGroup(
        batchId: String,
        dayNumber: Int,
        dateKey: String,
        rawSessions: List<ScanSession>
    ): MonitoringDayGroup {
        val sortedSessions = rawSessions.sortedWith(
            compareBy<ScanSession> { it.effectiveStartTimeMillis }
                .thenBy { it.effectiveEndTimeMillis }
                .thenBy { it.timestamp }
                .thenBy { sessionNumericId(it) }
        )

        val hasDistinctPositiveIndices = sortedSessions.all { it.sessionIndexInDay > 0 } &&
            sortedSessions.map { it.sessionIndexInDay }.distinct().size == sortedSessions.size

        val normalizedSessions = sortedSessions.mapIndexed { idx, s ->
            val effectiveIndex = if (hasDistinctPositiveIndices) s.sessionIndexInDay else (idx + 1)
            if (s.dayNumber == dayNumber && s.sessionIndexInDay == effectiveIndex && s.dateKey == dateKey) {
                s
            } else {
                s.copy(
                    dayNumber = dayNumber,
                    dateKey = dateKey,
                    sessionIndexInDay = effectiveIndex
                )
            }
        }

        val totalRecordedSec = normalizedSessions.sumOf { it.effectiveDurationSec }
        val dailyTargetMinutes = normalizedSessions.maxOfOrNull { it.effectiveTargetMinutes } ?: 240
        val aggregatedBaseline = aggregateBaselines(normalizedSessions)
        val uniqueDetails = mergeChickenDetails(normalizedSessions)

        val flaggedByDetails = uniqueDetails.count { isFlaggedDetail(it) }
        val maxSessionIll = normalizedSessions.maxOfOrNull { it.illCount } ?: 0
        val flaggedCount = if (uniqueDetails.isNotEmpty()) {
            maxOf(flaggedByDetails, maxSessionIll)
        } else {
            maxSessionIll
        }

        val totalFlockObserved = maxOf(
            normalizedSessions.maxOfOrNull { it.totalFlock } ?: 0,
            uniqueDetails.size,
            flaggedCount
        )
        val healthyCount = (totalFlockObserved - flaggedCount).coerceAtLeast(0)
        val healthIndex = if (totalFlockObserved > 0) {
            String.format(Locale.US, "%.1f%%", (healthyCount.toFloat() / totalFlockObserved.toFloat()) * 100f)
        } else {
            "--"
        }

        val verdictInfo = resolveDayVerdict(normalizedSessions, flaggedCount, totalFlockObserved, totalRecordedSec)

        val displayDate = MonitoringCalendar.formatDisplayDate(
            dateKey,
            fallback = normalizedSessions.firstOrNull()?.date.orEmpty()
        )

        return MonitoringDayGroup(
            batchId = batchId,
            dayNumber = dayNumber,
            dateKey = dateKey,
            displayDate = displayDate,
            sessions = normalizedSessions,
            totalRecordedSec = totalRecordedSec,
            dailyTargetMinutes = dailyTargetMinutes,
            aggregatedBaseline = aggregatedBaseline,
            totalFlockObserved = totalFlockObserved,
            healthyCount = healthyCount,
            flaggedCount = flaggedCount,
            healthIndex = healthIndex,
            dayVerdict = verdictInfo.first,
            verdictReason = verdictInfo.second,
            uniqueChickenDetails = uniqueDetails
        )
    }

    fun buildCombinedSummary(
        batchId: String,
        days: List<MonitoringDayGroup>,
        nowMillis: Long = System.currentTimeMillis()
    ): CombinedBatchSummary {
        if (days.isEmpty()) {
            return CombinedBatchSummary(batchId = batchId, updatedAtMillis = nowMillis)
        }

        val dayCount = days.size
        val firstDay = days.first().dayNumber
        val lastDay = days.last().dayNumber
        val rangeLabel = if (dayCount == 1) "Day $firstDay" else "Days $firstDay–$lastDay"
        val title = "Combined Summary ($rangeLabel)"

        val allSessions = days.flatMap { it.sessions }
        val totalSessions = allSessions.size
        val totalRecordedSec = days.sumOf { it.totalRecordedSec }
        val allDetails = mergeChickenDetails(allSessions)

        val flaggedByDetails = allDetails.count { isFlaggedDetail(it) }
        val maxDayFlagged = days.maxOfOrNull { it.flaggedCount } ?: 0
        val flaggedBirdCount = if (allDetails.isNotEmpty()) {
            maxOf(flaggedByDetails, maxDayFlagged)
        } else {
            maxDayFlagged
        }

        val totalFlockObserved = maxOf(
            days.maxOfOrNull { it.totalFlockObserved } ?: 0,
            allDetails.size,
            flaggedBirdCount
        )
        val healthyBirdCount = (totalFlockObserved - flaggedBirdCount).coerceAtLeast(0)

        val hasCritical = days.any { it.dayVerdict.contains("Critical", ignoreCase = true) }
        val hasAction = days.any { it.dayVerdict.contains("Action", ignoreCase = true) }
        val hasMonitor = days.any { it.dayVerdict.contains("Monitor", ignoreCase = true) }
        val overallVerdict = when {
            hasCritical -> "Critical Alert"
            hasAction || flaggedBirdCount > 0 -> "Action Needed"
            hasMonitor -> "Monitor Closely"
            totalFlockObserved > 0 || totalRecordedSec > 0.0 -> "Healthy"
            else -> "No Birds Detected"
        }

        val perDayTimeline = days.joinToString(" • ") { day ->
            val durStr = MonitoringCalendar.formatDurationCompact(day.totalRecordedSec)
            val sessLabel = if (day.sessions.size == 1) "1 session" else "${day.sessions.size} sessions"
            "Day ${day.dayNumber}: ${day.dayVerdict} ($sessLabel, $durStr)"
        }

        val avgBaseline = aggregateBaselines(allSessions, overrideVerdict = overallVerdict)

        val conclusionLine = when {
            hasCritical ->
                "Conclusion: Critical immobility or severe alert accumulated across $rangeLabel ($flaggedBirdCount flagged bird(s)) — inspect immediately."
            hasAction || flaggedBirdCount > 0 ->
                "Conclusion: Attention needed — $flaggedBirdCount flagged bird(s) or significant activity drop observed across $rangeLabel ($totalSessions session(s))."
            hasMonitor ->
                "Conclusion: Monitor closely — mild behavioral dip accumulated across $rangeLabel; continue daily scans."
            dayCount == 1 ->
                "Conclusion: Day $firstDay cumulative summary saved ($totalSessions session(s), ${MonitoringCalendar.formatDuration(totalRecordedSec)} recorded). Continue tomorrow for Day ${lastDay + 1}."
            else ->
                "Conclusion: Across $rangeLabel ($totalSessions sessions, ${MonitoringCalendar.formatDuration(totalRecordedSec)}), flock behavior remains healthy and consistent."
        }

        return CombinedBatchSummary(
            batchId = batchId,
            title = title,
            dayCount = dayCount,
            totalSessions = totalSessions,
            totalRecordedSec = totalRecordedSec,
            totalFlockObserved = totalFlockObserved,
            flaggedBirdCount = flaggedBirdCount,
            healthyBirdCount = healthyBirdCount,
            overallVerdict = overallVerdict,
            perDayTimeline = perDayTimeline,
            avgBaseline = avgBaseline,
            conclusionLine = conclusionLine,
            updatedAtMillis = nowMillis
        )
    }

    fun resolveDayNumberForDate(days: List<MonitoringDayGroup>, targetDateKey: String): Int {
        val existing = days.firstOrNull { it.dateKey == targetDateKey }
        if (existing != null) return existing.dayNumber
        return (days.maxOfOrNull { it.dayNumber } ?: 0) + 1
    }

    fun resolveNextSessionIndexForDate(days: List<MonitoringDayGroup>, targetDateKey: String): Int {
        val existing = days.firstOrNull { it.dateKey == targetDateKey } ?: return 1
        val maxStored = existing.sessions.maxOfOrNull { it.sessionIndexInDay } ?: 0
        return maxOf(existing.sessions.size, maxStored) + 1
    }

    fun hasDayForDate(days: List<MonitoringDayGroup>, targetDateKey: String): Boolean {
        return days.any { it.dateKey == targetDateKey }
    }

    fun aggregateBaselines(
        sessions: List<ScanSession>,
        overrideVerdict: String? = null
    ): DayBaseline? {
        val withSamples = sessions.mapNotNull { s ->
            s.dayBaseline?.takeIf { it.sampleCount > 0 }?.let { it to s }
        }
        if (withSamples.isEmpty()) {
            return sessions.lastOrNull()?.dayBaseline
        }

        val totalSamples = withSamples.sumOf { it.first.sampleCount }
        if (totalSamples <= 0) return withSamples.last().first

        fun weightedAvg(selector: (DayBaseline) -> Double): Double {
            val sum = withSamples.sumOf { (b, _) -> selector(b) * b.sampleCount }
            return ((sum / totalSamples) * 10.0).roundToInt() / 10.0
        }

        val walkPct = weightedAvg { it.walkPct }
        val peckPct = weightedAvg { it.peckPct }
        val restPct = weightedAvg { it.restPct }
        val standPct = weightedAvg { it.standPct }
        val recumbentPct = weightedAvg { it.recumbentPct }
        val eatingPct = weightedAvg { it.eatingPct }
        val drinkingPct = weightedAvg { it.drinkingPct }
        val feedingDurationSec = ((withSamples.sumOf { (b, _) -> b.feedingDurationSec }) * 10.0).roundToInt() / 10.0
        val drinkingDurationSec = ((withSamples.sumOf { (b, _) -> b.drinkingDurationSec }) * 10.0).roundToInt() / 10.0
        val feedingEvents = withSamples.sumOf { (b, _) -> b.feedingEvents }
        val drinkingEvents = withSamples.sumOf { (b, _) -> b.drinkingEvents }
        val avgMotion = ((withSamples.sumOf { (b, _) -> b.avgMotion * b.sampleCount } / totalSamples) * 100.0).roundToInt() / 100.0

        val dominant = listOf(
            "walk" to walkPct,
            "peck" to peckPct,
            "rest" to restPct,
            "stand" to standPct,
            "recumbent" to recumbentPct
        ).maxByOrNull { it.second }?.first ?: "stand"

        val latestReason = withSamples.last().first.verdictReason
        val verdict = overrideVerdict ?: withSamples.last().first.dayVerdict

        return DayBaseline(
            walkPct = walkPct,
            peckPct = peckPct,
            restPct = restPct,
            standPct = standPct,
            recumbentPct = recumbentPct,
            avgMotion = avgMotion,
            dominantBehavior = dominant,
            dayVerdict = verdict,
            verdictReason = latestReason,
            sampleCount = totalSamples,
            eatingPct = eatingPct,
            drinkingPct = drinkingPct,
            feedingDurationSec = feedingDurationSec,
            drinkingDurationSec = drinkingDurationSec,
            feedingEvents = feedingEvents,
            drinkingEvents = drinkingEvents
        )
    }

    fun mergeChickenDetails(sessions: List<ScanSession>): List<ChickenSessionDetail> {
        val merged = linkedMapOf<Int, ChickenSessionDetail>()
        for (session in sessions) {
            for (detail in session.safeChickenDetails) {
                if (detail.chickenId <= 0) continue
                val prev = merged[detail.chickenId]
                if (prev == null) {
                    merged[detail.chickenId] = detail
                } else {
                    val prevWeight = tierSeverityWeight(prev.anomalyTier)
                    val newWeight = tierSeverityWeight(detail.anomalyTier)
                    val keepNew = newWeight > prevWeight ||
                        (newWeight == prevWeight && detail.anomalyScore >= prev.anomalyScore)
                    val bestSummary = detail.geminiSummary?.takeIf { it.isNotBlank() }
                        ?: prev.geminiSummary.orEmpty()
                    merged[detail.chickenId] = if (keepNew) {
                        detail.copy(geminiSummary = bestSummary)
                    } else {
                        prev.copy(geminiSummary = bestSummary)
                    }
                }
            }
        }
        return merged.values.sortedBy { it.chickenId }
    }

    fun isFlaggedDetail(detail: ChickenSessionDetail): Boolean {
        val bStatus = detail.baselineStatus.orEmpty()
        if (bStatus.equals("collecting", ignoreCase = true) || bStatus.equals("establishing", ignoreCase = true)) {
            return false
        }
        val tier = detail.anomalyTier.orEmpty()
        return tier.equals("High Concern", ignoreCase = true) ||
            tier.equals("Suspicious", ignoreCase = true) ||
            detail.anomalyScore >= 40
    }

    private fun tierSeverityWeight(tier: String?): Int {
        return when {
            tier.equals("High Concern", ignoreCase = true) -> 3
            tier.equals("Suspicious", ignoreCase = true) -> 2
            tier.equals("Monitor", ignoreCase = true) -> 1
            else -> 0
        }
    }

    private fun resolveDayVerdict(
        sessions: List<ScanSession>,
        flaggedCount: Int,
        totalFlock: Int,
        totalRecordedSec: Double
    ): Pair<String, String> {
        val criticalSession = sessions.firstOrNull {
            it.effectiveDayVerdict.contains("Critical", ignoreCase = true)
        }
        if (criticalSession != null) {
            val reason = criticalSession.dayBaseline?.verdictReason?.takeIf { it.isNotBlank() }
                ?: "$flaggedCount bird(s) flagged with critical immobility or severe alert"
            return "Critical Alert" to reason
        }

        val actionSession = sessions.firstOrNull {
            it.effectiveDayVerdict.contains("Action", ignoreCase = true)
        }
        if (actionSession != null || flaggedCount > 0) {
            val reason = actionSession?.dayBaseline?.verdictReason?.takeIf { it.isNotBlank() }
                ?: "$flaggedCount bird(s) flagged across ${sessions.size} session(s)"
            return "Action Needed" to reason
        }

        val monitorSession = sessions.firstOrNull {
            it.effectiveDayVerdict.contains("Monitor", ignoreCase = true)
        }
        if (monitorSession != null) {
            val reason = monitorSession.dayBaseline?.verdictReason?.takeIf { it.isNotBlank() }
                ?: "Mild behavioral dip observed; continue monitoring"
            return "Monitor Closely" to reason
        }

        if (totalFlock > 0 || totalRecordedSec > 0.0 || sessions.any { it.effectiveDayVerdict.equals("Healthy", ignoreCase = true) }) {
            val healthyReason = sessions.lastOrNull {
                !it.dayBaseline?.verdictReason.isNullOrBlank()
            }?.dayBaseline?.verdictReason.orEmpty()
            return "Healthy" to healthyReason
        }

        return "No Birds Detected" to "No chickens were detected in camera view"
    }

    private fun sessionNumericId(session: ScanSession): Long {
        return session.id.removePrefix("session-").toLongOrNull()
            ?: session.id.filter { it.isDigit() }.toLongOrNull()
            ?: 0L
    }
}
