package com.example.poultrysense.data

import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import kotlin.math.roundToInt

/**
 * Pure JVM calendar and duration helpers pinned to the Asia/Manila (Philippine Standard Time)
 * timezone so monitoring days, midnight splits, and session timestamps remain consistent
 * regardless of the device's local timezone setting.
 */
object MonitoringCalendar {

    val MANILA_TZ: TimeZone = TimeZone.getTimeZone("Asia/Manila")

    data class DaySegment(
        val dateKey: String,
        val startMillis: Long,
        val endMillis: Long
    ) {
        val durationSec: Double
            get() = ((endMillis - startMillis).coerceAtLeast(0L)) / 1000.0
    }

    fun dateKeyFromMillis(epochMillis: Long): String {
        val fmt = SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
            timeZone = MANILA_TZ
        }
        return fmt.format(Date(epochMillis))
    }

    fun currentManilaDateKey(nowMillis: Long = System.currentTimeMillis()): String {
        return dateKeyFromMillis(nowMillis)
    }

    fun formatDisplayDate(dateKey: String, fallback: String = ""): String {
        val parsed = parseDateKey(dateKey) ?: return fallback.ifBlank { dateKey }
        val fmt = SimpleDateFormat("MMMM d, yyyy", Locale.ENGLISH).apply {
            timeZone = MANILA_TZ
        }
        return fmt.format(parsed)
    }

    fun formatShortDate(epochMillis: Long): String {
        val fmt = SimpleDateFormat("MMM d, yyyy", Locale.ENGLISH).apply {
            timeZone = MANILA_TZ
        }
        return fmt.format(Date(epochMillis))
    }

    fun formatTime(epochMillis: Long): String {
        if (epochMillis <= 0L) return ""
        val fmt = SimpleDateFormat("h:mm a", Locale.ENGLISH).apply {
            timeZone = MANILA_TZ
        }
        return fmt.format(Date(epochMillis))
    }

    fun formatDateTimeWithSeconds(epochMillis: Long): String {
        val fmt = SimpleDateFormat("MMM d, yyyy • h:mm:ss a", Locale.ENGLISH).apply {
            timeZone = MANILA_TZ
        }
        return fmt.format(Date(epochMillis))
    }

    fun parseLegacyDateToDateKey(dateText: String): String? {
        val trimmed = dateText.trim()
        if (trimmed.isEmpty()) return null
        if (Regex("""\d{4}-\d{2}-\d{2}""").matches(trimmed)) {
            return trimmed
        }
        val patterns = listOf("MMMM d, yyyy", "MMM d, yyyy", "MMM dd, yyyy", "yyyy/MM/dd")
        for (pattern in patterns) {
            try {
                val parser = SimpleDateFormat(pattern, Locale.ENGLISH).apply {
                    timeZone = MANILA_TZ
                    isLenient = false
                }
                val parsed = parser.parse(trimmed)
                if (parsed != null) {
                    return dateKeyFromMillis(parsed.time)
                }
            } catch (_: Exception) {
            }
        }
        return null
    }

    fun parseDateKey(dateKey: String): Date? {
        if (!Regex("""\d{4}-\d{2}-\d{2}""").matches(dateKey.trim())) return null
        return try {
            SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
                timeZone = MANILA_TZ
                isLenient = false
            }.parse(dateKey.trim())
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Splits a recording window [startMillis, endMillis] across Asia/Manila calendar midnight
     * boundaries so each calendar day receives only the duration actually recorded on that day.
     */
    fun splitIntervalAcrossManilaDays(startMillis: Long, endMillis: Long): List<DaySegment> {
        val safeStart = startMillis.coerceAtLeast(0L)
        val safeEnd = maxOf(safeStart, endMillis)
        if (safeStart == 0L) {
            val key = currentManilaDateKey(safeEnd)
            return listOf(DaySegment(key, safeEnd, safeEnd))
        }

        val segments = mutableListOf<DaySegment>()
        var cursor = safeStart
        while (true) {
            val key = dateKeyFromMillis(cursor)
            val nextMidnight = nextManilaMidnightMillis(cursor)
            if (safeEnd <= nextMidnight) {
                segments.add(DaySegment(key, cursor, safeEnd))
                break
            }
            segments.add(DaySegment(key, cursor, nextMidnight))
            cursor = nextMidnight
        }
        return segments
    }

    private fun nextManilaMidnightMillis(epochMillis: Long): Long {
        val cal = Calendar.getInstance(MANILA_TZ, Locale.US).apply {
            timeInMillis = epochMillis
            set(Calendar.HOUR_OF_DAY, 0)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
            add(Calendar.DAY_OF_MONTH, 1)
        }
        return cal.timeInMillis
    }

    /**
     * Human-readable duration in minutes/seconds, e.g.:
     * - 0s -> "0 seconds"
     * - 45s -> "45 seconds"
     * - 900s -> "15 minutes"
     * - 3900s -> "65 minutes" (or "1 hr 5 min" if >= 120m when compact=true)
     */
    fun formatDuration(durationSec: Double, includeHoursBreakdown: Boolean = false): String {
        val totalSec = durationSec.coerceAtLeast(0.0).roundToInt()
        if (totalSec < 60) {
            return if (totalSec == 1) "1 second" else "$totalSec seconds"
        }
        val totalMins = totalSec / 60
        if (!includeHoursBreakdown || totalMins < 120) {
            return if (totalMins == 1) "1 minute" else "$totalMins minutes"
        }
        val hours = totalMins / 60
        val remMins = totalMins % 60
        return if (remMins == 0) {
            if (hours == 1) "1 hour ($totalMins minutes)" else "$hours hours ($totalMins minutes)"
        } else {
            "${hours}h ${remMins}m ($totalMins minutes)"
        }
    }

    fun formatDurationCompact(durationSec: Double): String {
        val totalSec = durationSec.coerceAtLeast(0.0).roundToInt()
        if (totalSec < 60) return "${totalSec}s"
        val totalMins = totalSec / 60
        return if (totalMins < 120) {
            "$totalMins min"
        } else {
            val h = totalMins / 60
            val m = totalMins % 60
            if (m == 0) "${h}h" else "${h}h ${m}m"
        }
    }

    fun formatTargetDuration(targetMinutes: Int): String {
        val safeMins = targetMinutes.coerceAtLeast(1)
        return if (safeMins % 60 == 0) {
            val hrs = safeMins / 60
            if (hrs == 1) "1 hr ($safeMins min)" else "$hrs hrs ($safeMins min)"
        } else {
            "$safeMins min"
        }
    }
}
