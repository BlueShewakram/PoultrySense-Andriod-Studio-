package com.example.poultrysense.data

import android.content.Context
import android.content.SharedPreferences
import com.example.poultrysense.data.models.BarnZone
import com.example.poultrysense.data.models.ChickenSessionDetail
import com.example.poultrysense.data.models.CombinedBatchSummary
import com.example.poultrysense.data.models.DayBaseline
import com.example.poultrysense.data.models.MonitoringDayGroup
import com.example.poultrysense.data.models.ScanSession
import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.database.DataSnapshot
import com.google.firebase.database.DatabaseError
import com.google.firebase.database.ValueEventListener
import com.google.gson.Gson
import com.google.gson.reflect.TypeToken
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException
import java.util.Calendar
import java.util.Locale
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

object CheckupSessionManager {

    private const val PREFS_NAME = "poultrysense_checkup_prefs"
    private const val KEY_IS_ACTIVE = "key_is_active"
    private const val KEY_START_TIME = "key_start_time"
    private const val KEY_DURATION_MINS = "key_duration_mins"
    private const val KEY_ACTIVE_BARN_ID = "key_active_barn_id"
    private const val KEY_ACTIVE_BARN_NAME = "key_active_barn_name"
    private const val KEY_ACTIVE_ZONE_NAME = "key_active_zone_name"
    private const val KEY_SCHEDULE_ENABLED = "key_schedule_enabled"
    private const val KEY_SCHEDULE_HOUR = "key_schedule_hour"
    private const val KEY_SCHEDULE_MINUTE = "key_schedule_minute"
    private const val KEY_SCHEDULE_DURATION = "key_schedule_duration"
    private const val KEY_SCHEDULE_REPEAT = "key_schedule_repeat"
    private const val KEY_SCHEDULE_DATE_MILLIS = "key_schedule_date_millis"
    private const val KEY_SESSION_HISTORY = "key_session_history"
    private const val KEY_SESSION_COUNTER = "key_session_counter"
    private const val KEY_LAST_UID = "key_last_session_uid"
    private const val KEY_ACTIVE_BATCH_ID = "key_active_batch_id"
    private const val KEY_ACTIVE_BATCH_NAME = "key_active_batch_name"
    private const val KEY_ACTIVE_DAY_NUMBER = "key_active_day_number"
    private const val KEY_BATCH_COUNTER = "key_batch_counter"
    private const val KEY_PENDING_CONTINUE_BATCH_ID = "key_pending_continue_batch_id"
    private const val KEY_PENDING_DELETED_IDS = "key_pending_deleted_ids"
    private const val MAX_STORED_SESSIONS = 250

    data class BatchGroup(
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

    private fun getPrefs(context: Context): SharedPreferences {
        return context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    }

    /**
     * Account that owns local history and cloud history writes. Only the live
     * Firebase session counts: a cached profile is display data and must never
     * decide whose history is shown or written.
     */
    private fun activeUid(): String? {
        return try {
            FirebaseAuth.getInstance().currentUser?.uid?.takeIf { it.isNotBlank() }
        } catch (_: Exception) {
            null
        }
    }

    private val scanHttpClient = AiServerClient.sharedClient

    private fun dispatchFirebaseScanCommand(
        action: String,
        barnName: String = "",
        batchId: String = "",
        dayNumber: Int = 1,
        durationHours: Int = 4
    ) {
        try {
            val data = mutableMapOf<String, Any>(
                "action" to action,
                "timestamp" to System.currentTimeMillis()
            )
            if (barnName.isNotBlank()) {
                data["barn_name"] = barnName
            }
            if (action == "scan_start" && batchId.isNotBlank()) {
                data["batch_id"] = batchId
                data["day_number"] = dayNumber
                data["duration_hours"] = durationHours
            }
            FirebaseConfig.database()
                .getReference("system_control")
                .child("commands")
                .child(action)
                .setValue(data)
        } catch (_: Exception) {}
    }

    /**
     * Fire-and-forget scan lifecycle ping. The server tallies flagged birds while
     * the scan runs and sends one summary SMS when it receives /scan/stop.
     * Falls back to Firebase command queue if direct HTTP fails while remote.
     */
    private fun notifyScanEvent(
        context: Context,
        path: String,
        payload: String?,
        batchId: String = "",
        dayNumber: Int = 1,
        durationHours: Int = 4
    ) {
        val action = if (path.contains("start")) "scan_start" else "scan_stop"
        try {
            val baseUrl = ServerPreferences.getBaseUrl(context)
            if (baseUrl.isBlank()) {
                dispatchFirebaseScanCommand(
                    action = action,
                    batchId = batchId,
                    dayNumber = dayNumber,
                    durationHours = durationHours
                )
                return
            }
            val body = (payload ?: "{}")
                .toRequestBody("application/json; charset=utf-8".toMediaType())
            val request = AiServerClient.newRequest(context, path) { post(body) }
            scanHttpClient.newCall(request).enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) {
                    dispatchFirebaseScanCommand(
                        action = action,
                        batchId = batchId,
                        dayNumber = dayNumber,
                        durationHours = durationHours
                    )
                }

                override fun onResponse(call: Call, response: Response) {
                    val ok = response.isSuccessful
                    response.close()
                    if (!ok) {
                        dispatchFirebaseScanCommand(
                            action = action,
                            batchId = batchId,
                            dayNumber = dayNumber,
                            durationHours = durationHours
                        )
                    }
                }
            })
        } catch (_: Exception) {
            dispatchFirebaseScanCommand(
                action = action,
                batchId = batchId,
                dayNumber = dayNumber,
                durationHours = durationHours
            )
        }
    }

    // ─── Live Session State ───

    fun isSessionExpired(context: Context): Boolean {
        val prefs = getPrefs(context)
        if (!prefs.getBoolean(KEY_IS_ACTIVE, false)) return false
        val duration = prefs.getInt(KEY_DURATION_MINS, 240)
        if (duration <= 0) return false
        val startTime = prefs.getLong(KEY_START_TIME, 0L)
        val elapsed = (System.currentTimeMillis() - startTime) / 1000L
        return elapsed >= duration * 60L
    }

    fun isSessionActive(context: Context): Boolean {
        val prefs = getPrefs(context)
        return prefs.getBoolean(KEY_IS_ACTIVE, false)
    }

    fun getActiveBatchId(context: Context): String =
        getPrefs(context).getString(KEY_ACTIVE_BATCH_ID, "") ?: ""

    fun getActiveBatchName(context: Context): String =
        getPrefs(context).getString(KEY_ACTIVE_BATCH_NAME, "") ?: ""

    fun getActiveDayNumber(context: Context): Int =
        getPrefs(context).getInt(KEY_ACTIVE_DAY_NUMBER, 1)

    fun getDurationMinutes(context: Context): Int =
        getPrefs(context).getInt(KEY_DURATION_MINS, 240)

    fun setPendingContinueBatchId(context: Context, batchId: String?) {
        getPrefs(context).edit().putString(KEY_PENDING_CONTINUE_BATCH_ID, batchId ?: "").apply()
    }

    fun consumePendingContinueBatchId(context: Context): String? {
        val prefs = getPrefs(context)
        val id = prefs.getString(KEY_PENDING_CONTINUE_BATCH_ID, null)?.takeIf { it.isNotBlank() }
        if (id != null) {
            prefs.edit().remove(KEY_PENDING_CONTINUE_BATCH_ID).apply()
        }
        return id
    }

    fun peekDefaultBatchName(context: Context): String {
        val nextNum = getPrefs(context).getInt(KEY_BATCH_COUNTER, 0) + 1
        return "Batch #$nextNum"
    }

    fun createNewBatch(context: Context, customName: String? = null): Pair<String, String> {
        val prefs = getPrefs(context)
        val nextNum = prefs.getInt(KEY_BATCH_COUNTER, 0) + 1
        prefs.edit().putInt(KEY_BATCH_COUNTER, nextNum).apply()
        val batchId = "batch_${System.currentTimeMillis()}_$nextNum"
        val batchName = customName?.takeIf { it.isNotBlank() } ?: "Batch #$nextNum"
        return batchId to batchName
    }

    fun startSession(
        context: Context,
        durationMinutes: Int = 240,
        barnZone: BarnZone? = null,
        batchId: String = "",
        batchName: String = "",
        dayNumber: Int = 1
    ) {
        val targetZone = barnZone ?: FarmZoneManager.getActiveZone(context)
        val (effBatchId, effBatchName) = if (batchId.isNotBlank()) {
            batchId to batchName.ifBlank { "Batch" }
        } else {
            createNewBatch(context)
        }

        // Resolve the actual Asia/Manila monitoring day for this batch so continuing on the
        // same calendar day always stays within the active day instead of creating Day N+1.
        val todayDateKey = MonitoringCalendar.currentManilaDateKey()
        val existingBatch = getAllBatches(context).firstOrNull { it.batchId == effBatchId }
        val effDay = if (existingBatch != null) {
            MonitoringAggregator.resolveDayNumberForDate(existingBatch.days, todayDateKey)
        } else {
            dayNumber.coerceAtLeast(1)
        }
        val durationHours = if (durationMinutes > 0) (durationMinutes / 60).coerceIn(1, 7) else 4

        getPrefs(context).edit()
            .putBoolean(KEY_IS_ACTIVE, true)
            .putLong(KEY_START_TIME, System.currentTimeMillis())
            .putInt(KEY_DURATION_MINS, durationMinutes)
            .putString(KEY_ACTIVE_BARN_ID, targetZone.id)
            .putString(KEY_ACTIVE_BARN_NAME, targetZone.barnName)
            .putString(KEY_ACTIVE_ZONE_NAME, targetZone.zoneName)
            .putString(KEY_ACTIVE_BATCH_ID, effBatchId)
            .putString(KEY_ACTIVE_BATCH_NAME, effBatchName)
            .putInt(KEY_ACTIVE_DAY_NUMBER, effDay)
            .apply()

        val startPayloadObj = JSONObject()
            .put("batch_id", effBatchId)
            .put("day_number", effDay)
            .put("duration_hours", durationHours)

        // Prefer prior calendar-day baselines; if none exist yet, fall back to any completed
        // prior session in this batch so the server always receives a learned reference.
        val prevDayBaselines = existingBatch
            ?.days
            ?.filter { it.dateKey != todayDateKey }
            ?.mapNotNull { it.aggregatedBaseline?.takeIf { b -> b.sampleCount > 0 } }
            .orEmpty()
        val prevBaselines = if (prevDayBaselines.isNotEmpty()) {
            prevDayBaselines
        } else {
            existingBatch
                ?.days
                ?.flatMap { it.sessions }
                ?.mapNotNull { it.dayBaseline?.takeIf { b -> b.sampleCount > 0 } }
                .orEmpty()
        }
        if (prevBaselines.isNotEmpty()) {
            val count = prevBaselines.size.toDouble()
            val avgWalk = prevBaselines.sumOf { it.walkPct } / count
            val avgPeck = prevBaselines.sumOf { it.peckPct } / count
            val avgRest = prevBaselines.sumOf { it.restPct } / count
            val avgStand = prevBaselines.sumOf { it.standPct } / count
            val avgRecumbent = prevBaselines.sumOf { it.recumbentPct } / count
            val avgMotion = prevBaselines.sumOf { it.avgMotion } / count
            val lastDay = prevBaselines.last()
            startPayloadObj.put(
                "prev_baseline",
                JSONObject()
                    .put("walk_pct", avgWalk)
                    .put("peck_pct", avgPeck)
                    .put("rest_pct", avgRest)
                    .put("stand_pct", avgStand)
                    .put("recumbent_pct", avgRecumbent)
                    .put("avg_motion", avgMotion)
                    .put("days_count", prevBaselines.size)
                    .put("last_day_active_pct", lastDay.walkPct + lastDay.peckPct)
            )
        }
        notifyScanEvent(
            context = context,
            path = "/scan/start",
            payload = startPayloadObj.toString(),
            batchId = effBatchId,
            dayNumber = effDay,
            durationHours = durationHours
        )
    }

    fun stopSession(
        context: Context,
        totalFlock: Int = 0,
        healthyCount: Int = 0,
        illCount: Int = 0,
        barnZone: BarnZone? = null,
        chickenDetails: List<ChickenSessionDetail> = emptyList(),
        onComplete: ((ScanSession) -> Unit)? = null
    ) {
        val appCtx = context.applicationContext
        val prefs = getPrefs(appCtx)
        val wasActive = prefs.getBoolean(KEY_IS_ACTIVE, false)
        if (!wasActive) return

        val savedStartTimeMillis = prefs.getLong(KEY_START_TIME, 0L)
        val endTimeMillis = System.currentTimeMillis()
        val fallbackActive = FarmZoneManager.getActiveZone(appCtx)
        val barnId = barnZone?.id ?: prefs.getString(KEY_ACTIVE_BARN_ID, fallbackActive.id) ?: fallbackActive.id
        val barnName = barnZone?.barnName ?: prefs.getString(KEY_ACTIVE_BARN_NAME, fallbackActive.barnName) ?: fallbackActive.barnName
        val zoneName = barnZone?.zoneName ?: prefs.getString(KEY_ACTIVE_ZONE_NAME, fallbackActive.zoneName) ?: fallbackActive.zoneName
        val batchId = prefs.getString(KEY_ACTIVE_BATCH_ID, "") ?: ""
        val batchName = prefs.getString(KEY_ACTIVE_BATCH_NAME, "") ?: ""
        val dayNumber = prefs.getInt(KEY_ACTIVE_DAY_NUMBER, 1)
        val durationMins = prefs.getInt(KEY_DURATION_MINS, 240)
        val durationHours = if (durationMins > 0) (durationMins / 60).coerceIn(1, 7) else 4

        // Immediately clear active flag synchronously so duplicate stop triggers cannot record twice.
        prefs.edit()
            .putBoolean(KEY_IS_ACTIVE, false)
            .putLong(KEY_START_TIME, 0L)
            .apply()

        val payload = JSONObject().put("barn_name", barnName).toString()
        val baseUrl = ServerPreferences.getBaseUrl(appCtx)

        if (baseUrl.isNotBlank()) {
            val body = payload.toRequestBody("application/json; charset=utf-8".toMediaType())
            val request = AiServerClient.newRequest(appCtx, "/scan/stop") { post(body) }
            scanHttpClient.newCall(request).enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) {
                    dispatchFirebaseScanCommand("scan_stop", barnName)
                    val session = recordCompletedSession(
                        context = appCtx,
                        totalFlock = totalFlock,
                        healthyCount = healthyCount,
                        illCount = illCount,
                        barnId = barnId,
                        barnName = barnName,
                        zoneName = zoneName,
                        chickenDetails = chickenDetails,
                        batchId = batchId,
                        batchName = batchName,
                        dayNumber = dayNumber,
                        durationHours = durationHours,
                        startTimeMillis = savedStartTimeMillis,
                        endTimeMillis = endTimeMillis,
                        targetDurationMinutes = durationMins
                    )
                    onComplete?.invoke(session)
                }

                override fun onResponse(call: Call, response: Response) {
                    var effTotal = totalFlock
                    var effHealthy = healthyCount
                    var effIll = illCount
                    var effDetails = chickenDetails
                    var effDurationSec = 0.0
                    var effDayVerdict = ""
                    var effBaseline: DayBaseline? = null
                    var effVideoPath = ""
                    var effVideoUrl = ""

                    try {
                        if (response.isSuccessful) {
                            val respBody = response.body?.string().orEmpty()
                            if (respBody.isNotBlank()) {
                                val json = JSONObject(respBody)
                                val srvTotal = json.optInt("total", -1)
                                val srvIll = json.optInt("illCount", -1)
                                val srvWarnings = json.optInt("warnings", 0)
                                val srvAlerts = json.optInt("alerts", 0)
                                val srvHealthy = json.optInt("healthy", -1)
                                val effectiveIll = if (srvIll >= 0) srvIll else (srvWarnings + srvAlerts)

                                effDurationSec = json.optDouble("duration_sec", 0.0)
                                effDayVerdict = json.optString("day_verdict", "")
                                effVideoPath = json.optString("video_path", "")
                                effVideoUrl = json.optString("video_url", "")

                                val baseObj = json.optJSONObject("day_baseline")
                                if (baseObj != null) {
                                    effBaseline = DayBaseline(
                                        walkPct = baseObj.optDouble("walk_pct", 0.0),
                                        peckPct = baseObj.optDouble("peck_pct", 0.0),
                                        restPct = baseObj.optDouble("rest_pct", 0.0),
                                        standPct = baseObj.optDouble("stand_pct", 0.0),
                                        recumbentPct = baseObj.optDouble("recumbent_pct", 0.0),
                                        avgMotion = baseObj.optDouble("avg_motion", 0.0),
                                        dominantBehavior = baseObj.optString("dominant_behavior", "stand"),
                                        dayVerdict = baseObj.optString("day_verdict", effDayVerdict.ifBlank { "Healthy" }),
                                        verdictReason = baseObj.optString("verdict_reason", ""),
                                        sampleCount = baseObj.optInt("sample_count", 0),
                                        eatingPct = baseObj.optDouble("eating_pct", 0.0),
                                        drinkingPct = baseObj.optDouble("drinking_pct", 0.0),
                                        feedingDurationSec = baseObj.optDouble("feeding_duration_sec", 0.0),
                                        drinkingDurationSec = baseObj.optDouble("drinking_duration_sec", 0.0),
                                        feedingEvents = baseObj.optInt("feeding_events", 0),
                                        drinkingEvents = baseObj.optInt("drinking_events", 0)
                                    )
                                }

                                val srvArray = json.optJSONArray("chicken_details")
                                val srvDetails = mutableListOf<ChickenSessionDetail>()
                                if (srvArray != null) {
                                    for (i in 0 until srvArray.length()) {
                                        val item = srvArray.getJSONObject(i)
                                        val cid = item.optInt("chicken_id", 0)
                                        if (cid > 0) {
                                            srvDetails.add(
                                                ChickenSessionDetail(
                                                    chickenId = cid,
                                                    anomalyScore = item.optInt("anomaly_score", 0),
                                                    anomalyTier = item.optString("anomaly_tier", "Normal"),
                                                    behavior = item.optString("behavior", ""),
                                                    geminiSummary = item.optString("gemini_summary", ""),
                                                    geminiVerified = item.optBoolean("gemini_verified", false),
                                                    identityId = item.optString("identity_id", ""),
                                                    assignedColorName = item.optString("assigned_color_name", ""),
                                                    assignedColorHex = item.optString("assigned_color_hex", ""),
                                                    visualSummary = item.optString("visual_summary", ""),
                                                    baselineStatus = item.optString("baseline_status", ""),
                                                    eatingPct = item.optDouble("eating_pct", 0.0),
                                                    drinkingPct = item.optDouble("drinking_pct", 0.0),
                                                    feedingDurationSec = item.optDouble("feeding_duration_sec", 0.0),
                                                    drinkingDurationSec = item.optDouble("drinking_duration_sec", 0.0),
                                                    feedingEvents = item.optInt("feeding_events", 0),
                                                    drinkingEvents = item.optInt("drinking_events", 0),
                                                    walkPct = item.optDouble("walk_pct", 0.0),
                                                    peckPct = item.optDouble("peck_pct", 0.0),
                                                    restPct = item.optDouble("rest_pct", 0.0),
                                                    standPct = item.optDouble("stand_pct", 0.0),
                                                    avgMotion = item.optDouble("avg_motion", 0.0)
                                                )
                                            )
                                        }
                                    }
                                }

                                if (srvTotal >= 0) {
                                    effTotal = srvTotal
                                    effIll = effectiveIll
                                    effHealthy = if (srvHealthy >= 0) srvHealthy else (effTotal - effIll).coerceAtLeast(0)
                                }
                                if (srvDetails.isNotEmpty()) {
                                    effDetails = srvDetails
                                }
                            }
                        }
                    } catch (_: Exception) {} finally {
                        response.close()
                    }

                    val session = recordCompletedSession(
                        context = appCtx,
                        totalFlock = effTotal,
                        healthyCount = effHealthy,
                        illCount = effIll,
                        barnId = barnId,
                        barnName = barnName,
                        zoneName = zoneName,
                        chickenDetails = effDetails,
                        batchId = batchId,
                        batchName = batchName,
                        dayNumber = dayNumber,
                        durationHours = durationHours,
                        durationSec = effDurationSec,
                        dayVerdict = effDayVerdict,
                        dayBaseline = effBaseline,
                        videoPath = effVideoPath,
                        videoUrl = effVideoUrl,
                        startTimeMillis = savedStartTimeMillis,
                        endTimeMillis = endTimeMillis,
                        targetDurationMinutes = durationMins
                    )
                    onComplete?.invoke(session)
                }
            })
        } else {
            val session = recordCompletedSession(
                context = appCtx,
                totalFlock = totalFlock,
                healthyCount = healthyCount,
                illCount = illCount,
                barnId = barnId,
                barnName = barnName,
                zoneName = zoneName,
                chickenDetails = chickenDetails,
                batchId = batchId,
                batchName = batchName,
                dayNumber = dayNumber,
                durationHours = durationHours,
                startTimeMillis = savedStartTimeMillis,
                endTimeMillis = endTimeMillis,
                targetDurationMinutes = durationMins
            )
            onComplete?.invoke(session)
        }
    }

    fun recordCompletedSession(
        context: Context,
        totalFlock: Int = 0,
        healthyCount: Int = 0,
        illCount: Int = 0,
        barnId: String = "",
        barnName: String = "",
        zoneName: String = "",
        chickenDetails: List<ChickenSessionDetail> = emptyList(),
        batchId: String = "",
        batchName: String = "",
        dayNumber: Int = 1,
        durationHours: Int = 4,
        durationSec: Double = 0.0,
        dayVerdict: String = "",
        dayBaseline: DayBaseline? = null,
        videoPath: String = "",
        videoUrl: String = "",
        startTimeMillis: Long = 0L,
        endTimeMillis: Long = System.currentTimeMillis(),
        targetDurationMinutes: Int = 0
    ): ScanSession {
        val activeZone = FarmZoneManager.getActiveZone(context)
        val effectiveBarnId = barnId.ifBlank { activeZone.id }
        val effectiveBarnName = barnName.ifBlank { activeZone.barnName }
        val effectiveZoneName = zoneName.ifBlank { activeZone.zoneName }

        val prefs = getPrefs(context)
        val currentUid = activeUid().orEmpty()
        var counter = prefs.getInt(KEY_SESSION_COUNTER, 0)

        val safeEndMs = endTimeMillis.takeIf { it > 0L } ?: System.currentTimeMillis()
        val safeStartMs = when {
            startTimeMillis > 0L -> minOf(startTimeMillis, safeEndMs)
            durationSec > 0.0 -> (safeEndMs - (durationSec * 1000.0).toLong()).coerceAtLeast(0L)
            else -> safeEndMs
        }

        val effTargetMins = if (targetDurationMinutes > 0) targetDurationMinutes else durationHours.coerceIn(1, 7) * 60
        val effDurationHours = if (effTargetMins > 0) (effTargetMins / 60).coerceIn(1, 7) else durationHours.coerceIn(1, 7)

        val flock = if (totalFlock > 0) totalFlock else 0
        val healthy = if (healthyCount > 0) healthyCount else (flock - illCount).coerceAtLeast(0)
        val ill = if (illCount >= 0) illCount else (flock - healthy).coerceAtLeast(0)

        val healthIndex = if (flock > 0) {
            String.format(Locale.US, "%.1f%%", (healthy.toFloat() / flock.toFloat()) * 100f)
        } else {
            "--"
        }

        val effBatchId = batchId.ifBlank { "batch_${safeEndMs}_${counter + 1}" }
        val effBatchName = batchName.ifBlank { "Batch #${counter + 1}" }
        val effVerdict = dayVerdict.ifBlank {
            dayBaseline?.dayVerdict?.takeIf { it.isNotBlank() }
                ?: when {
                    ill > 0 -> "Action Needed"
                    flock > 0 -> "Healthy"
                    else -> "No Birds Detected"
                }
        }
        val effBaseline = dayBaseline ?: DayBaseline(dayVerdict = effVerdict)

        val currentList = getCompletedSessions(context).toMutableList()
        val existingBatchDays = MonitoringAggregator
            .groupSessionsIntoBatches(currentList.filter { it.effectiveBatchId == effBatchId })
            .firstOrNull()
            ?.days
            ?.toMutableList()
            ?: mutableListOf()

        // Split across Asia/Manila midnight boundaries if the recording crossed 00:00 PHT.
        val segments = MonitoringCalendar.splitIntervalAcrossManilaDays(safeStartMs, safeEndMs)
        val createdSessions = mutableListOf<ScanSession>()

        for ((segIdx, segment) in segments.withIndex()) {
            counter += 1
            val segDateKey = segment.dateKey
            val segDayNumber = if (existingBatchDays.isNotEmpty() || segIdx > 0) {
                MonitoringAggregator.resolveDayNumberForDate(existingBatchDays, segDateKey)
            } else {
                dayNumber.coerceAtLeast(1)
            }
            val segSessionIndex = MonitoringAggregator.resolveNextSessionIndexForDate(existingBatchDays, segDateKey)

            val segDurationSec = if (segments.size == 1) {
                val measured = segment.durationSec
                when {
                    startTimeMillis > 0L && measured > 0.0 -> measured
                    durationSec > 0.0 -> durationSec
                    else -> measured
                }
            } else {
                segment.durationSec
            }

            val startStr = MonitoringCalendar.formatTime(segment.startMillis)
            val endStr = MonitoringCalendar.formatTime(segment.endMillis)
            val dateStr = MonitoringCalendar.formatShortDate(segment.startMillis)

            val newSession = ScanSession(
                id = "session-$counter",
                sessionNumber = "$effBatchName • Day $segDayNumber • Session $segSessionIndex",
                date = dateStr,
                time = endStr,
                status = effVerdict,
                totalFlock = flock,
                healthyCount = healthy,
                illCount = ill,
                healthIndex = healthIndex,
                barnId = effectiveBarnId,
                barnName = effectiveBarnName,
                zoneName = effectiveZoneName,
                chickenDetails = chickenDetails,
                timestamp = segment.endMillis,
                batchId = effBatchId,
                batchName = effBatchName,
                dayNumber = segDayNumber,
                durationHours = effDurationHours,
                durationSec = segDurationSec,
                dayVerdict = effVerdict,
                dayBaseline = effBaseline,
                videoPath = videoPath,
                videoUrl = videoUrl,
                isBatchCompleted = false,
                dateKey = segDateKey,
                sessionIndexInDay = segSessionIndex,
                startTimeMillis = segment.startMillis,
                endTimeMillis = segment.endMillis,
                startTimeText = startStr,
                endTimeText = endStr,
                targetDurationMinutes = effTargetMins
            )

            createdSessions.add(newSession)
            currentList.add(0, newSession)

            // Update our in-loop batch day snapshot so subsequent midnight segments get sequential Day/Session numbers.
            val updatedBatchGroup = MonitoringAggregator
                .groupSessionsIntoBatches(currentList.filter { it.effectiveBatchId == effBatchId })
                .firstOrNull()
            if (updatedBatchGroup != null) {
                existingBatchDays.clear()
                existingBatchDays.addAll(updatedBatchGroup.days)
            }
        }

        val trimmed = if (currentList.size > MAX_STORED_SESSIONS) {
            currentList.subList(0, MAX_STORED_SESSIONS)
        } else {
            currentList
        }

        val editor = prefs.edit()
            .putInt(KEY_SESSION_COUNTER, counter)
            .putString(KEY_SESSION_HISTORY, Gson().toJson(trimmed))
        if (currentUid.isNotEmpty()) {
            editor.putString(KEY_LAST_UID, currentUid)
        }
        editor.apply()

        // Sync every created session and the consolidated day/batch summary to Firebase RTDB.
        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                val historyRef = FirebaseConfig.database()
                    .getReference("users")
                    .child(uid)
                    .child("scan_history")
                for (session in createdSessions) {
                    historyRef.child(session.id).setValue(session)
                }
                syncBatchStructureToCloud(context, effBatchId)
            }
        } catch (_: Exception) {}

        return createdSessions.last()
    }

    fun getCompletedSessions(context: Context): List<ScanSession> {
        val currentUid = activeUid().orEmpty()
        val prefs = getPrefs(context)
        val savedUid = prefs.getString(KEY_LAST_UID, null)

        // Fail closed: history is only ever shown for the account that wrote it.
        if (currentUid.isEmpty() || savedUid != currentUid) {
            prefs.edit()
                .remove(KEY_SESSION_HISTORY)
                .remove(KEY_SESSION_COUNTER)
                .remove(KEY_PENDING_DELETED_IDS)
                .putString(KEY_LAST_UID, currentUid)
                .apply()
            return emptyList()
        }

        val json = prefs.getString(KEY_SESSION_HISTORY, null)
        if (!json.isNullOrEmpty()) {
            try {
                val type = object : TypeToken<List<ScanSession>>() {}.type
                val list: List<ScanSession>? = Gson().fromJson(json, type)
                if (!list.isNullOrEmpty()) {
                    val deletedIds = getPendingDeletedIds(prefs)
                    val cleaned = list
                        .filterNot { isLegacyDemoSession(it) || it.id in deletedIds }
                        .map { normalizeLegacySession(context, it) }
                    if (cleaned != list) {
                        prefs.edit()
                            .putString(KEY_SESSION_HISTORY, Gson().toJson(cleaned))
                            .apply()
                    }
                    return cleaned
                }
            } catch (_: Exception) {}
        }

        return emptyList()
    }

    // ─── Single-Item, Day, Batch, and Full Deletion ───

    fun deleteSession(context: Context, sessionId: String) {
        if (sessionId.isBlank()) return
        val prefs = getPrefs(context)
        val current = getCompletedSessions(context)
        val target = current.firstOrNull { it.id == sessionId }
        val updated = current.filterNot { it.id == sessionId }

        val pendingDeleted = getPendingDeletedIds(prefs).toMutableSet().apply { add(sessionId) }
        prefs.edit()
            .putString(KEY_SESSION_HISTORY, Gson().toJson(updated))
            .putStringSet(KEY_PENDING_DELETED_IDS, pendingDeleted)
            .apply()

        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                FirebaseConfig.database()
                    .getReference("users")
                    .child(uid)
                    .child("scan_history")
                    .child(sessionId)
                    .removeValue()
                    .addOnSuccessListener { clearPendingDeletedIds(context, setOf(sessionId)) }
                if (target != null) {
                    syncBatchStructureToCloud(context, target.effectiveBatchId)
                }
            }
        } catch (_: Exception) {}
    }

    fun deleteDay(context: Context, batchId: String, dateKey: String) {
        if (batchId.isBlank() || dateKey.isBlank()) return
        val prefs = getPrefs(context)
        val current = getCompletedSessions(context)
        val removedIds = current
            .filter { it.effectiveBatchId == batchId && it.effectiveDateKey == dateKey }
            .map { it.id }
            .toSet()
        val updated = current.filterNot { it.effectiveBatchId == batchId && it.effectiveDateKey == dateKey }

        val pendingDeleted = getPendingDeletedIds(prefs).toMutableSet().apply { addAll(removedIds) }
        prefs.edit()
            .putString(KEY_SESSION_HISTORY, Gson().toJson(updated))
            .putStringSet(KEY_PENDING_DELETED_IDS, pendingDeleted)
            .apply()

        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                val userRef = FirebaseConfig.database().getReference("users").child(uid)
                val historyRef = userRef.child("scan_history")
                for (id in removedIds) {
                    historyRef.child(id).removeValue()
                        .addOnSuccessListener { clearPendingDeletedIds(context, setOf(id)) }
                }
                userRef.child("monitoring_batches").child(batchId).child("days").child(dateKey).removeValue()
                syncBatchStructureToCloud(context, batchId)
            }
        } catch (_: Exception) {}
    }

    fun deleteBatch(context: Context, batchId: String) {
        if (batchId.isBlank()) return
        val prefs = getPrefs(context)
        val current = getCompletedSessions(context)
        val removedIds = current
            .filter { it.effectiveBatchId == batchId }
            .map { it.id }
            .toSet()
        val updated = current.filterNot { it.effectiveBatchId == batchId }

        val pendingDeleted = getPendingDeletedIds(prefs).toMutableSet().apply { addAll(removedIds) }
        val editor = prefs.edit()
            .putString(KEY_SESSION_HISTORY, Gson().toJson(updated))
            .putStringSet(KEY_PENDING_DELETED_IDS, pendingDeleted)
        if (!isSessionActive(context) && getActiveBatchId(context) == batchId) {
            editor.remove(KEY_ACTIVE_BATCH_ID)
                .remove(KEY_ACTIVE_BATCH_NAME)
                .remove(KEY_ACTIVE_DAY_NUMBER)
        }
        editor.apply()

        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                val userRef = FirebaseConfig.database().getReference("users").child(uid)
                val historyRef = userRef.child("scan_history")
                for (id in removedIds) {
                    historyRef.child(id).removeValue()
                        .addOnSuccessListener { clearPendingDeletedIds(context, setOf(id)) }
                }
                userRef.child("monitoring_batches").child(batchId).removeValue()
            }
        } catch (_: Exception) {}
    }

    /** Clears all local and cloud scan session records. */
    fun clearAllSessions(context: Context) {
        val prefs = getPrefs(context)
        prefs.edit()
            .remove(KEY_SESSION_HISTORY)
            .remove(KEY_PENDING_DELETED_IDS)
            .putInt(KEY_SESSION_COUNTER, 0)
            .apply()

        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                val userRef = FirebaseConfig.database().getReference("users").child(uid)
                userRef.child("scan_history").removeValue()
                userRef.child("monitoring_batches").removeValue()
            }
        } catch (_: Exception) {}
    }

    /**
     * Clears local session history, counters, active scan timers, and schedule preferences.
     * Invoked when signing out, signing up, or switching accounts.
     */
    fun clearSessionData(context: Context) {
        if (isSessionActive(context)) {
            try {
                val barnName = getPrefs(context).getString(KEY_ACTIVE_BARN_NAME, "").orEmpty()
                val payload = JSONObject().put("barn_name", barnName).toString()
                notifyScanEvent(context, "/scan/stop", payload)
            } catch (_: Exception) {}
        }
        val prefs = getPrefs(context)
        prefs.edit()
            .remove(KEY_SESSION_HISTORY)
            .remove(KEY_SESSION_COUNTER)
            .remove(KEY_LAST_UID)
            .remove(KEY_IS_ACTIVE)
            .remove(KEY_START_TIME)
            .remove(KEY_DURATION_MINS)
            .remove(KEY_ACTIVE_BARN_ID)
            .remove(KEY_ACTIVE_BARN_NAME)
            .remove(KEY_ACTIVE_ZONE_NAME)
            .remove(KEY_ACTIVE_BATCH_ID)
            .remove(KEY_ACTIVE_BATCH_NAME)
            .remove(KEY_ACTIVE_DAY_NUMBER)
            .remove(KEY_BATCH_COUNTER)
            .remove(KEY_PENDING_CONTINUE_BATCH_ID)
            .remove(KEY_PENDING_DELETED_IDS)
            .remove(KEY_SCHEDULE_ENABLED)
            .remove(KEY_SCHEDULE_HOUR)
            .remove(KEY_SCHEDULE_MINUTE)
            .remove(KEY_SCHEDULE_DURATION)
            .remove(KEY_SCHEDULE_REPEAT)
            .remove(KEY_SCHEDULE_DATE_MILLIS)
            .apply()
    }

    private fun getPendingDeletedIds(prefs: SharedPreferences): Set<String> {
        return prefs.getStringSet(KEY_PENDING_DELETED_IDS, emptySet())?.toSet() ?: emptySet()
    }

    private fun clearPendingDeletedIds(context: Context, idsToClear: Set<String>) {
        if (idsToClear.isEmpty()) return
        val prefs = getPrefs(context)
        val remaining = getPendingDeletedIds(prefs) - idsToClear
        prefs.edit().putStringSet(KEY_PENDING_DELETED_IDS, remaining).apply()
    }

    /**
     * Writes the organized per-batch -> per-day -> per-session structure and cumulative
     * summary to `users/{uid}/monitoring_batches/{batchId}` so Firebase stays consistent
     * with zero duplicate day entries.
     */
    private fun syncBatchStructureToCloud(context: Context, batchId: String) {
        if (batchId.isBlank()) return
        val uid = activeUid() ?: return
        val batchRef = FirebaseConfig.database()
            .getReference("users")
            .child(uid)
            .child("monitoring_batches")
            .child(batchId)

        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId }
        if (batch == null || batch.days.isEmpty()) {
            batchRef.removeValue()
            return
        }

        val daysMap = mutableMapOf<String, Any>()
        for (day in batch.days) {
            val sessionsMap = mutableMapOf<String, Any>()
            for (session in day.sessions) {
                sessionsMap[session.id] = session
            }
            val dayPayload = mutableMapOf<String, Any>(
                "dayNumber" to day.dayNumber,
                "dateKey" to day.dateKey,
                "displayDate" to day.displayDate,
                "totalRecordedSec" to day.totalRecordedSec,
                "dailyTargetMinutes" to day.dailyTargetMinutes,
                "sessionCount" to day.sessions.size,
                "totalFlockObserved" to day.totalFlockObserved,
                "healthyCount" to day.healthyCount,
                "flaggedCount" to day.flaggedCount,
                "healthIndex" to day.healthIndex,
                "dayVerdict" to day.dayVerdict,
                "verdictReason" to day.verdictReason,
                "sessions" to sessionsMap
            )
            day.aggregatedBaseline?.let { dayPayload["aggregatedBaseline"] = it }
            daysMap[day.dateKey] = dayPayload
        }

        val batchPayload = mapOf(
            "batchId" to batch.batchId,
            "batchName" to batch.batchName,
            "barnName" to batch.barnName,
            "zoneName" to batch.zoneName,
            "isCompleted" to batch.isCompleted,
            "latestDayNumber" to batch.latestDayNumber,
            "latestDateKey" to batch.latestDateKey,
            "latestVerdict" to batch.latestVerdict,
            "combined_summary" to batch.combinedSummary,
            "days" to daysMap
        )
        batchRef.setValue(batchPayload)
    }

    private fun isLegacyDemoSession(session: ScanSession): Boolean {
        if (session.id !in setOf("session-106", "session-107", "session-108")) return false
        return session.date == "Sep 13, 2026" || session.date == "Sep 12, 2026"
    }

    /** Old builds shipped demo barn names; map those records onto the real farm zone. */
    private fun normalizeLegacySession(context: Context, session: ScanSession): ScanSession {
        val legacyIds = setOf("barn_alpha_zone_1", "barn_alpha_zone_2", "barn_beta_zone_1")
        val legacyNames = setOf("Barn Alpha", "Barn Beta")
        if (session.barnId !in legacyIds && session.barnName !in legacyNames) return session

        val zone = FarmZoneManager.getAllZones(context).firstOrNull() ?: return session
        return session.copy(
            barnId = zone.id,
            barnName = zone.barnName,
            zoneName = zone.zoneName
        )
    }

    /**
     * Merges the farmer's cloud scan history into the local cache so Alerts and
     * History show the same completed scans after a reinstall or on another device.
     */
    suspend fun refreshFromCloud(context: Context): List<ScanSession> {
        val uid = activeUid()
        if (uid.isNullOrBlank()) return getCompletedSessions(context)

        val prefs = getPrefs(context)
        val savedUid = prefs.getString(KEY_LAST_UID, null)
        if (savedUid != uid) {
            prefs.edit()
                .remove(KEY_SESSION_HISTORY)
                .remove(KEY_SESSION_COUNTER)
                .remove(KEY_PENDING_DELETED_IDS)
                .putString(KEY_LAST_UID, uid)
                .apply()
        }

        val pendingDeleted = getPendingDeletedIds(prefs)
        val snapshot = try {
            withTimeoutOrNull(8_000L) {
                suspendCancellableCoroutine<DataSnapshot> { cont ->
                    val ref = FirebaseConfig.database()
                        .getReference("users").child(uid).child("scan_history")
                    val listener = object : ValueEventListener {
                        override fun onDataChange(snapshot: DataSnapshot) {
                            if (cont.isActive) cont.resume(snapshot)
                        }

                        override fun onCancelled(error: DatabaseError) {
                            if (cont.isActive) cont.resumeWithException(error.toException())
                        }
                    }
                    ref.addListenerForSingleValueEvent(listener)
                    cont.invokeOnCancellation {
                        ref.removeEventListener(listener)
                    }
                }
            }
        } catch (_: Exception) {
            null
        }

        if (snapshot == null) {
            return getCompletedSessions(context)
        }

        if (!snapshot.exists()) {
            clearPendingDeletedIds(context, pendingDeleted)
            return getCompletedSessions(context)
        }

        // Retry deleting any sessions that were queued for deletion offline.
        val cloudKeys = snapshot.children.mapNotNull { it.key }.toSet()
        val stillInCloudToDelete = pendingDeleted.intersect(cloudKeys)
        if (stillInCloudToDelete.isNotEmpty()) {
            try {
                val historyRef = FirebaseConfig.database().getReference("users").child(uid).child("scan_history")
                for (delId in stillInCloudToDelete) {
                    historyRef.child(delId).removeValue()
                }
            } catch (_: Exception) {}
        }
        val alreadyGone = pendingDeleted - cloudKeys
        if (alreadyGone.isNotEmpty()) {
            clearPendingDeletedIds(context, alreadyGone)
        }

        val cloud = snapshot.children.mapNotNull { child ->
            try {
                Gson().fromJson(Gson().toJson(child.value), ScanSession::class.java)
            } catch (_: Exception) {
                null
            }
        }
            .filterNot { isLegacyDemoSession(it) || it.id in pendingDeleted }
            .map { normalizeLegacySession(context, it) }

        val local = getCompletedSessions(context)

        val merged = (cloud + local)
            .filterNot { isLegacyDemoSession(it) || it.id in pendingDeleted }
            .associateBy { it.id }
            .values
            .sortedByDescending { maxOf(it.effectiveEndTimeMillis, it.timestamp, sessionCounter(it)) }
            .take(MAX_STORED_SESSIONS)

        val highestCounter = merged.maxOfOrNull { sessionCounter(it) }?.toInt() ?: 0
        prefs.edit()
            .putString(KEY_SESSION_HISTORY, Gson().toJson(merged))
            .putInt(KEY_SESSION_COUNTER, maxOf(prefs.getInt(KEY_SESSION_COUNTER, 0), highestCounter))
            .putString(KEY_LAST_UID, uid)
            .apply()
        return merged
    }

    private fun sessionCounter(session: ScanSession): Long {
        return session.id.removePrefix("session-").toLongOrNull()
            ?: session.id.filter { it.isDigit() }.toLongOrNull()
            ?: session.sessionNumber.filter { it.isDigit() }.toLongOrNull()
            ?: 0L
    }

    fun getSessionDurationMinutes(context: Context): Int {
        return getPrefs(context).getInt(KEY_DURATION_MINS, 30)
    }

    fun getRemainingSeconds(context: Context): Long {
        val prefs = getPrefs(context)
        if (!prefs.getBoolean(KEY_IS_ACTIVE, false)) return 0L
        val duration = prefs.getInt(KEY_DURATION_MINS, 30)
        if (duration == 0) return -1L
        val startTime = prefs.getLong(KEY_START_TIME, 0L)
        val elapsedSec = (System.currentTimeMillis() - startTime) / 1000L
        val totalSec = duration * 60L
        val remaining = totalSec - elapsedSec
        return if (remaining > 0) remaining else 0L
    }

    fun getElapsedSeconds(context: Context): Long {
        val prefs = getPrefs(context)
        if (!prefs.getBoolean(KEY_IS_ACTIVE, false)) return 0L
        val startTime = prefs.getLong(KEY_START_TIME, 0L)
        return (System.currentTimeMillis() - startTime) / 1000L
    }

    fun getSessionStartTime(context: Context): Long {
        val prefs = getPrefs(context)
        if (!prefs.getBoolean(KEY_IS_ACTIVE, false)) return 0L
        return prefs.getLong(KEY_START_TIME, 0L)
    }

    // ─── Scheduling Preferences ───

    fun isScheduleEnabled(context: Context): Boolean {
        return getPrefs(context).getBoolean(KEY_SCHEDULE_ENABLED, false)
    }

    fun setScheduleEnabled(context: Context, enabled: Boolean) {
        getPrefs(context).edit().putBoolean(KEY_SCHEDULE_ENABLED, enabled).apply()
    }

    fun saveSchedule(
        context: Context,
        hour: Int,
        minute: Int,
        durationMinutes: Int,
        repeatMode: String,
        enabled: Boolean = true,
        dateMillis: Long = System.currentTimeMillis()
    ) {
        getPrefs(context).edit()
            .putBoolean(KEY_SCHEDULE_ENABLED, enabled)
            .putInt(KEY_SCHEDULE_HOUR, hour)
            .putInt(KEY_SCHEDULE_MINUTE, minute)
            .putInt(KEY_SCHEDULE_DURATION, durationMinutes)
            .putString(KEY_SCHEDULE_REPEAT, repeatMode)
            .putLong(KEY_SCHEDULE_DATE_MILLIS, dateMillis)
            .apply()
    }

    fun getScheduledHour(context: Context): Int = getPrefs(context).getInt(KEY_SCHEDULE_HOUR, 8)
    fun getScheduledMinute(context: Context): Int = getPrefs(context).getInt(KEY_SCHEDULE_MINUTE, 0)
    fun getScheduledDuration(context: Context): Int = getPrefs(context).getInt(KEY_SCHEDULE_DURATION, 30)
    fun getScheduledRepeat(context: Context): String = getPrefs(context).getString(KEY_SCHEDULE_REPEAT, "Daily") ?: "Daily"
    fun getScheduledDateMillis(context: Context): Long = getPrefs(context).getLong(KEY_SCHEDULE_DATE_MILLIS, System.currentTimeMillis())

    fun getScheduleDescription(context: Context): String {
        val prefs = getPrefs(context)
        if (!prefs.getBoolean(KEY_SCHEDULE_ENABLED, false)) {
            return "No automated checkup scheduled"
        }
        val hour = prefs.getInt(KEY_SCHEDULE_HOUR, 8)
        val minute = prefs.getInt(KEY_SCHEDULE_MINUTE, 0)
        val duration = prefs.getInt(KEY_SCHEDULE_DURATION, 30)
        val repeat = prefs.getString(KEY_SCHEDULE_REPEAT, "Daily") ?: "Daily"

        val amPm = if (hour >= 12) "PM" else "AM"
        val displayHour = if (hour % 12 == 0) 12 else hour % 12
        val timeStr = String.format(Locale.getDefault(), "%d:%02d %s", displayHour, minute, amPm)
        val durStr = if (duration == 0) "Continuous" else "$duration mins"

        return "$repeat at $timeStr ($durStr)"
    }

    // ─── Multi-Day Batch Grouping & Completion ───

    fun getAllBatches(context: Context): List<BatchGroup> {
        val sessions = getCompletedSessions(context)
        if (sessions.isEmpty()) return emptyList()
        return MonitoringAggregator.groupSessionsIntoBatches(sessions).map { data ->
            BatchGroup(
                batchId = data.batchId,
                batchName = data.batchName,
                barnName = data.barnName,
                zoneName = data.zoneName,
                isCompleted = data.isCompleted,
                latestDayNumber = data.latestDayNumber,
                latestDateKey = data.latestDateKey,
                latestVerdict = data.latestVerdict,
                days = data.days,
                combinedSummary = data.combinedSummary
            )
        }
    }

    fun getActiveBatches(context: Context): List<BatchGroup> {
        return getAllBatches(context).filter { !it.isCompleted }
    }

    fun isBatchActiveToday(context: Context, batchId: String): Boolean {
        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId } ?: return false
        val todayKey = MonitoringCalendar.currentManilaDateKey()
        return MonitoringAggregator.hasDayForDate(batch.days, todayKey)
    }

    fun wasLastDayScannedToday(context: Context, batchId: String): Boolean {
        return isBatchActiveToday(context, batchId)
    }

    fun getTodayDayGroup(context: Context, batchId: String): MonitoringDayGroup? {
        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId } ?: return null
        val todayKey = MonitoringCalendar.currentManilaDateKey()
        return batch.days.firstOrNull { it.dateKey == todayKey }
    }

    /**
     * Returns the monitoring day number for the current Asia/Manila calendar date:
     * - If today already has sessions under this batch, returns that same dayNumber (e.g. Day 1).
     * - Only advances to Day N+1 once a new Asia/Manila calendar day has begun.
     */
    fun getNextDayForBatch(context: Context, batchId: String): Int {
        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId } ?: return 1
        val todayKey = MonitoringCalendar.currentManilaDateKey()
        return MonitoringAggregator.resolveDayNumberForDate(batch.days, todayKey)
    }

    fun getNextSessionIndexForToday(context: Context, batchId: String): Int {
        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId } ?: return 1
        val todayKey = MonitoringCalendar.currentManilaDateKey()
        return MonitoringAggregator.resolveNextSessionIndexForDate(batch.days, todayKey)
    }

    fun markBatchCompleted(context: Context, batchId: String) {
        val sessions = getCompletedSessions(context)
        val updated = sessions.map { session ->
            if (session.effectiveBatchId == batchId) {
                session.copy(isBatchCompleted = true)
            } else {
                session
            }
        }
        getPrefs(context).edit()
            .putString(KEY_SESSION_HISTORY, Gson().toJson(updated))
            .apply()

        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                val historyRef = FirebaseConfig.database()
                    .getReference("users")
                    .child(uid)
                    .child("scan_history")
                for (s in updated) {
                    if (s.effectiveBatchId == batchId && s.id.isNotBlank()) {
                        historyRef.child(s.id).updateChildren(mapOf("batchCompleted" to true, "isBatchCompleted" to true))
                    }
                }
                syncBatchStructureToCloud(context, batchId)
            }
        } catch (_: Exception) {}
    }

    /**
     * Inserts a realistic Day 1 baseline record backdated to yesterday (Asia/Manila) so the user
     * can test multi-day continuation ("Continue Day 2") and same-day multi-session resumption.
     */
    fun seedTestBatch(context: Context): ScanSession {
        val activeZone = FarmZoneManager.getActiveZone(context)
        val (batchId, batchName) = createNewBatch(context, "Test Flock Batch")
        val baseline = DayBaseline(
            walkPct = 38.5,
            peckPct = 24.0,
            restPct = 25.5,
            standPct = 12.0,
            recumbentPct = 0.0,
            avgMotion = 3.4,
            dominantBehavior = "walk",
            dayVerdict = "Healthy",
            sampleCount = 1440
        )

        val endCal = Calendar.getInstance(MonitoringCalendar.MANILA_TZ, Locale.US).apply {
            add(Calendar.DAY_OF_YEAR, -1)
            set(Calendar.HOUR_OF_DAY, 14)
            set(Calendar.MINUTE, 0)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
        }
        val startMs = endCal.timeInMillis - (5L * 3600L * 1000L)
        val endMs = endCal.timeInMillis

        return recordCompletedSession(
            context = context,
            totalFlock = 6,
            healthyCount = 6,
            illCount = 0,
            barnId = activeZone.id,
            barnName = activeZone.barnName,
            zoneName = activeZone.zoneName,
            batchId = batchId,
            batchName = batchName,
            dayNumber = 1,
            durationHours = 5,
            durationSec = 18000.0,
            dayVerdict = "Healthy",
            dayBaseline = baseline,
            startTimeMillis = startMs,
            endTimeMillis = endMs,
            targetDurationMinutes = 300
        )
    }
}
