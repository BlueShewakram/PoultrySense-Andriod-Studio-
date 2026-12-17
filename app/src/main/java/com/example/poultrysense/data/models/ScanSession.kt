package com.example.poultrysense.data.models

import com.example.poultrysense.data.MonitoringCalendar
import com.google.gson.annotations.SerializedName

/**
 * Per-chicken detail recorded during a checkup session.
 */
data class ChickenSessionDetail(
    val chickenId: Int = 0,
    val anomalyScore: Int = 0,
    val anomalyTier: String? = "Normal",
    val behavior: String? = "stand",
    val geminiSummary: String? = "",
    val geminiVerified: Boolean = false,
    val identityId: String? = "",
    val assignedColorName: String? = "",
    val assignedColorHex: String? = "",
    val visualSummary: String? = "",
    val baselineStatus: String? = "",
    val eatingPct: Double = 0.0,
    val drinkingPct: Double = 0.0,
    val feedingDurationSec: Double = 0.0,
    val drinkingDurationSec: Double = 0.0,
    val feedingEvents: Int = 0,
    val drinkingEvents: Int = 0,
    // Per-chicken behavior baseline (from the AI server's rolling stats).
    val walkPct: Double = 0.0,
    val peckPct: Double = 0.0,
    val restPct: Double = 0.0,
    val standPct: Double = 0.0,
    val avgMotion: Double = 0.0
)

/**
 * Daily behavioral baseline summary computed from a monitoring session or aggregated across a day.
 */
data class DayBaseline(
    val walkPct: Double = 0.0,
    val peckPct: Double = 0.0,
    val restPct: Double = 0.0,
    val standPct: Double = 0.0,
    val recumbentPct: Double = 0.0,
    val avgMotion: Double = 0.0,
    val dominantBehavior: String = "stand",
    val dayVerdict: String = "Healthy",
    val verdictReason: String = "",
    val sampleCount: Int = 0,
    val eatingPct: Double = 0.0,
    val drinkingPct: Double = 0.0,
    val feedingDurationSec: Double = 0.0,
    val drinkingDurationSec: Double = 0.0,
    val feedingEvents: Int = 0,
    val drinkingEvents: Int = 0
)

/**
 * A completed AI checkup recording session with per-chicken breakdown, day baseline, and barn location.
 * Multiple sessions recorded on the same Asia/Manila calendar day belong to the same monitoring day.
 */
data class ScanSession(
    val id: String = "",
    val sessionNumber: String = "",
    val date: String = "",
    val time: String = "",
    val status: String = "",
    val totalFlock: Int = 0,
    val healthyCount: Int = 0,
    val illCount: Int = 0,
    val healthIndex: String = "--",
    val barnId: String = "",
    val barnName: String = "",
    val zoneName: String = "",
    val chickenDetails: List<ChickenSessionDetail>? = emptyList(),
    /** Epoch millis when the scan was saved. 0 for sessions recorded by older builds. */
    val timestamp: Long = 0L,
    /** True once the farmer has acknowledged/reviewed this scan (set on tap). */
    val reviewed: Boolean = false,
    // ─── Multi-Day Batch & Baseline Fields ───
    val batchId: String = "",
    val batchName: String = "",
    val dayNumber: Int = 1,
    val durationHours: Int = 4,
    val durationSec: Double = 0.0,
    val dayVerdict: String = "",
    val dayBaseline: DayBaseline? = null,
    val videoPath: String = "",
    val videoUrl: String = "",
    @SerializedName(value = "isBatchCompleted", alternate = ["batchCompleted"])
    val isBatchCompleted: Boolean = false,
    // ─── Daily Session Grouping & Timing Fields (Asia/Manila) ───
    val dateKey: String = "",
    val sessionIndexInDay: Int = 0,
    val startTimeMillis: Long = 0L,
    val endTimeMillis: Long = 0L,
    val startTimeText: String = "",
    val endTimeText: String = "",
    val targetDurationMinutes: Int = 0
) {
    val safeChickenDetails: List<ChickenSessionDetail>
        get() = chickenDetails ?: emptyList()

    val effectiveBatchId: String
        get() = batchId.ifBlank { id }

    val effectiveBatchName: String
        get() = batchName.ifBlank {
            if (dayNumber > 1) "Batch ($barnName)" else sessionNumber.ifBlank { "Batch" }
        }

    val effectiveDayVerdict: String
        get() = dayVerdict.ifBlank {
            dayBaseline?.dayVerdict?.takeIf { it.isNotBlank() }
                ?: if (illCount > 0) "Action Needed" else "Healthy"
        }

    val effectiveDateKey: String
        get() {
            if (dateKey.isNotBlank()) return dateKey
            if (startTimeMillis > 0L) return MonitoringCalendar.dateKeyFromMillis(startTimeMillis)
            if (timestamp > 0L) return MonitoringCalendar.dateKeyFromMillis(timestamp)
            return MonitoringCalendar.parseLegacyDateToDateKey(date)
                ?: "day-${dayNumber.coerceAtLeast(1)}"
        }

    val effectiveDisplayDate: String
        get() = MonitoringCalendar.formatDisplayDate(effectiveDateKey, fallback = date)

    val effectiveStartTimeMillis: Long
        get() = when {
            startTimeMillis > 0L -> startTimeMillis
            timestamp > 0L && durationSec > 0.0 -> (timestamp - (durationSec * 1000.0).toLong()).coerceAtLeast(0L)
            else -> timestamp
        }

    val effectiveEndTimeMillis: Long
        get() = when {
            endTimeMillis > 0L -> endTimeMillis
            else -> timestamp
        }

    val effectiveDurationSec: Double
        get() = when {
            durationSec > 0.0 -> durationSec
            startTimeMillis > 0L && endTimeMillis > startTimeMillis -> (endTimeMillis - startTimeMillis) / 1000.0
            else -> 0.0
        }

    val effectiveTargetMinutes: Int
        get() = when {
            targetDurationMinutes > 0 -> targetDurationMinutes
            else -> durationHours.coerceIn(1, 7) * 60
        }

    val effectiveStartTimeText: String
        get() = startTimeText.ifBlank {
            val ms = effectiveStartTimeMillis
            if (ms > 0L) MonitoringCalendar.formatTime(ms) else time
        }

    val effectiveEndTimeText: String
        get() = endTimeText.ifBlank {
            val ms = effectiveEndTimeMillis
            if (ms > 0L) MonitoringCalendar.formatTime(ms) else time
        }

    val barnDisplayName: String
        get() = listOfNotNull(barnName, zoneName)
            .filter { it.isNotBlank() }
            .joinToString(" • ")
            .ifEmpty { "Main Barn • Zone 1" }

    /** Full timestamp with seconds in Asia/Manila, falling back to legacy date/time strings. */
    val loggedAt: String
        get() = if (timestamp > 0L) {
            MonitoringCalendar.formatDateTimeWithSeconds(timestamp)
        } else {
            listOfNotNull(date, time).filter { it.isNotBlank() }.joinToString(" • ")
        }
}

/**
 * One calendar monitoring day (Asia/Manila) inside a batch, containing 1 or more recording sessions.
 */
data class MonitoringDayGroup(
    val batchId: String,
    val dayNumber: Int,
    val dateKey: String,
    val displayDate: String,
    val sessions: List<ScanSession>,
    val totalRecordedSec: Double,
    val dailyTargetMinutes: Int,
    val aggregatedBaseline: DayBaseline?,
    val totalFlockObserved: Int,
    val healthyCount: Int,
    val flaggedCount: Int,
    val healthIndex: String,
    val dayVerdict: String,
    val verdictReason: String,
    val uniqueChickenDetails: List<ChickenSessionDetail>
)

/**
 * Cumulative anomaly and health summary across all sessions and days of a batch.
 */
data class CombinedBatchSummary(
    val batchId: String = "",
    val title: String = "Combined Summary (Day 1)",
    val dayCount: Int = 0,
    val totalSessions: Int = 0,
    val totalRecordedSec: Double = 0.0,
    val totalFlockObserved: Int = 0,
    val flaggedBirdCount: Int = 0,
    val healthyBirdCount: Int = 0,
    val overallVerdict: String = "Healthy",
    val perDayTimeline: String = "",
    val avgBaseline: DayBaseline? = null,
    val conclusionLine: String = "",
    val updatedAtMillis: Long = 0L
)
