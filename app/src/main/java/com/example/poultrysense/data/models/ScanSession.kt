package com.example.poultrysense.data.models

import com.google.gson.annotations.SerializedName
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Per-chicken detail recorded during a checkup session.
 */
data class ChickenSessionDetail(
    val chickenId: Int = 0,
    val anomalyScore: Int = 0,
    val anomalyTier: String? = "Normal",
    val behavior: String? = "stand",
    val geminiSummary: String? = ""
)

/**
 * Daily behavioral baseline summary computed from a 1–7 hour monitoring session.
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
    val sampleCount: Int = 0
)

/**
 * A completed AI checkup scan session with per-chicken breakdown, day baseline, and barn location.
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
    val isBatchCompleted: Boolean = false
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

    val barnDisplayName: String
        get() = listOfNotNull(barnName, zoneName)
            .filter { it.isNotBlank() }
            .joinToString(" • ")
            .ifEmpty { "Main Barn • Zone 1" }

    /** Full timestamp with seconds, falling back to the legacy date/time strings. */
    val loggedAt: String
        get() = if (timestamp > 0L) {
            SimpleDateFormat("MMM d, yyyy • hh:mm:ss a", Locale.getDefault()).format(Date(timestamp))
        } else {
            listOfNotNull(date, time).filter { it.isNotBlank() }.joinToString(" • ")
        }
}
