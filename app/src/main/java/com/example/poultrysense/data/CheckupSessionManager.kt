package com.example.poultrysense.data

import android.content.Context
import android.content.SharedPreferences
import com.example.poultrysense.data.models.BarnZone
import com.example.poultrysense.data.models.ChickenSessionDetail
import com.example.poultrysense.data.models.DayBaseline
import com.example.poultrysense.data.models.ScanSession
import com.google.gson.Gson
import com.google.gson.reflect.TypeToken
import kotlinx.coroutines.tasks.await
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException
import com.google.firebase.database.DataSnapshot
import com.google.firebase.database.DatabaseError
import com.google.firebase.database.ValueEventListener
import com.google.firebase.auth.FirebaseAuth
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Locale
import java.util.concurrent.TimeUnit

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

    data class BatchGroup(
        val batchId: String,
        val batchName: String,
        val barnName: String,
        val zoneName: String,
        val isCompleted: Boolean,
        val latestDayNumber: Int,
        val latestVerdict: String,
        val days: List<ScanSession>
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

    private fun dispatchFirebaseScanCommand(action: String, barnName: String = "") {
        try {
            val data = mutableMapOf<String, Any>(
                "action" to action,
                "timestamp" to System.currentTimeMillis()
            )
            if (barnName.isNotBlank()) {
                data["barn_name"] = barnName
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
    private fun notifyScanEvent(context: Context, path: String, payload: String?) {
        val action = if (path.contains("start")) "scan_start" else "scan_stop"
        try {
            val baseUrl = ServerPreferences.getBaseUrl(context)
            if (baseUrl.isBlank()) {
                dispatchFirebaseScanCommand(action)
                return
            }
            val body = (payload ?: "{}")
                .toRequestBody("application/json; charset=utf-8".toMediaType())
            val request = AiServerClient.newRequest(context, path) { post(body) }
            scanHttpClient.newCall(request).enqueue(object : Callback {
                override fun onFailure(call: Call, e: IOException) {
                    dispatchFirebaseScanCommand(action)
                }

                override fun onResponse(call: Call, response: Response) {
                    val ok = response.isSuccessful
                    response.close()
                    if (!ok) dispatchFirebaseScanCommand(action)
                }
            })
        } catch (_: Exception) {
            dispatchFirebaseScanCommand(action)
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
        val effDay = dayNumber.coerceAtLeast(1)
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

        val prevBaselines = getAllBatches(context)
            .firstOrNull { it.batchId == effBatchId }
            ?.days
            ?.mapNotNull { it.dayBaseline?.takeIf { b -> b.sampleCount > 0 } }
            .orEmpty()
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
        notifyScanEvent(context, "/scan/start", startPayloadObj.toString())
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
        val prefs = getPrefs(context)
        val wasActive = prefs.getBoolean(KEY_IS_ACTIVE, false)

        val fallbackActive = FarmZoneManager.getActiveZone(context)
        val barnId = barnZone?.id ?: prefs.getString(KEY_ACTIVE_BARN_ID, fallbackActive.id) ?: fallbackActive.id
        val barnName = barnZone?.barnName ?: prefs.getString(KEY_ACTIVE_BARN_NAME, fallbackActive.barnName) ?: fallbackActive.barnName
        val zoneName = barnZone?.zoneName ?: prefs.getString(KEY_ACTIVE_ZONE_NAME, fallbackActive.zoneName) ?: fallbackActive.zoneName
        val batchId = prefs.getString(KEY_ACTIVE_BATCH_ID, "") ?: ""
        val batchName = prefs.getString(KEY_ACTIVE_BATCH_NAME, "") ?: ""
        val dayNumber = prefs.getInt(KEY_ACTIVE_DAY_NUMBER, 1)
        val durationMins = prefs.getInt(KEY_DURATION_MINS, 240)
        val durationHours = if (durationMins > 0) (durationMins / 60).coerceIn(1, 7) else 4

        prefs.edit()
            .putBoolean(KEY_IS_ACTIVE, false)
            .putLong(KEY_START_TIME, 0L)
            .apply()

        if (wasActive) {
            val payload = JSONObject().put("barn_name", barnName).toString()
            val baseUrl = ServerPreferences.getBaseUrl(context)

            if (baseUrl.isNotBlank()) {
                val body = payload.toRequestBody("application/json; charset=utf-8".toMediaType())
                val request = AiServerClient.newRequest(context, "/scan/stop") { post(body) }
                scanHttpClient.newCall(request).enqueue(object : Callback {
                    override fun onFailure(call: Call, e: IOException) {
                        dispatchFirebaseScanCommand("scan_stop", barnName)
                        // Fall back to app's local detections
                        val session = recordCompletedSession(
                            context = context,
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
                            durationHours = durationHours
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
                                            sampleCount = baseObj.optInt("sample_count", 0)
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
                                                        geminiSummary = item.optString("gemini_summary", "")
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
                            context = context,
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
                            videoUrl = effVideoUrl
                        )
                        onComplete?.invoke(session)
                    }
                })
            } else {
                val session = recordCompletedSession(
                    context = context,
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
                    durationHours = durationHours
                )
                onComplete?.invoke(session)
            }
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
        videoUrl: String = ""
    ): ScanSession {
        val activeZone = FarmZoneManager.getActiveZone(context)
        val effectiveBarnId = barnId.ifBlank { activeZone.id }
        val effectiveBarnName = barnName.ifBlank { activeZone.barnName }
        val effectiveZoneName = zoneName.ifBlank { activeZone.zoneName }

        val prefs = getPrefs(context)
        val currentUid = activeUid().orEmpty()
        val counter = prefs.getInt(KEY_SESSION_COUNTER, 0) + 1
        val editor = prefs.edit().putInt(KEY_SESSION_COUNTER, counter)
        if (currentUid.isNotEmpty()) {
            editor.putString(KEY_LAST_UID, currentUid)
        }
        editor.apply()

        val cal = Calendar.getInstance()
        val dateStr = SimpleDateFormat("MMM d, yyyy", Locale.getDefault()).format(cal.time)
        val timeStr = SimpleDateFormat("hh:mm a", Locale.getDefault()).format(cal.time)

        val flock = if (totalFlock > 0) totalFlock else 0
        val healthy = if (healthyCount > 0) healthyCount else (flock - illCount).coerceAtLeast(0)
        val ill = if (illCount >= 0) illCount else (flock - healthy).coerceAtLeast(0)

        val healthIndex = if (flock > 0) {
            String.format(Locale.getDefault(), "%.1f%%", (healthy.toFloat() / flock.toFloat()) * 100f)
        } else {
            "--"
        }

        val effBatchId = batchId.ifBlank { "batch_${cal.timeInMillis}_$counter" }
        val effBatchName = batchName.ifBlank { "Batch #$counter" }
        val effVerdict = dayVerdict.ifBlank {
            dayBaseline?.dayVerdict?.takeIf { it.isNotBlank() }
                ?: when {
                    ill > 0 -> "Action Needed"
                    flock > 0 -> "Healthy"
                    else -> "No Birds Detected"
                }
        }
        val effBaseline = dayBaseline ?: DayBaseline(
            dayVerdict = effVerdict
        )

        val newSession = ScanSession(
            id = "session-$counter",
            sessionNumber = "$effBatchName • Day $dayNumber",
            date = dateStr,
            time = timeStr,
            status = effVerdict,
            totalFlock = flock,
            healthyCount = healthy,
            illCount = ill,
            healthIndex = healthIndex,
            barnId = effectiveBarnId,
            barnName = effectiveBarnName,
            zoneName = effectiveZoneName,
            chickenDetails = chickenDetails,
            timestamp = cal.timeInMillis,
            batchId = effBatchId,
            batchName = effBatchName,
            dayNumber = dayNumber.coerceAtLeast(1),
            durationHours = durationHours.coerceIn(1, 7),
            durationSec = durationSec,
            dayVerdict = effVerdict,
            dayBaseline = effBaseline,
            videoPath = videoPath,
            videoUrl = videoUrl,
            isBatchCompleted = false
        )

        val currentList = getCompletedSessions(context).toMutableList()
        currentList.add(0, newSession)

        val trimmed = if (currentList.size > 30) currentList.subList(0, 30) else currentList
        val json = Gson().toJson(trimmed)
        prefs.edit().putString(KEY_SESSION_HISTORY, json).apply()

        // Sync to the signed-in farmer's cloud history so it can be restored on
        // another device. Signed-out installs keep the session locally only.
        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                FirebaseConfig.database()
                    .getReference("users")
                    .child(uid)
                    .child("scan_history")
                    .child("session-$counter")
                    .setValue(newSession)
            }
        } catch (_: Exception) {}

        return newSession
    }

    fun getCompletedSessions(context: Context): List<ScanSession> {
        val currentUid = activeUid().orEmpty()
        val prefs = getPrefs(context)
        val savedUid = prefs.getString(KEY_LAST_UID, null)

        // Fail closed: history is only ever shown for the account that wrote
        // it. A missing saved UID (fresh install/upgrade) is not proof that the
        // cached rows belong to the signed-in account, so purge them.
        if (currentUid.isEmpty() || savedUid != currentUid) {
            prefs.edit()
                .remove(KEY_SESSION_HISTORY)
                .remove(KEY_SESSION_COUNTER)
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
                    // One-time cleanup of demo scans and old "Barn Alpha/Beta" labels.
                    val cleaned = list
                        .filterNot { isLegacyDemoSession(it) }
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

        // No demo sessions: an empty history is the honest state until a real scan runs.
        return emptyList()
    }

    /** Clears all local and cloud scan session records. */
    fun clearAllSessions(context: Context) {
        val prefs = getPrefs(context)
        prefs.edit()
            .remove(KEY_SESSION_HISTORY)
            .putInt(KEY_SESSION_COUNTER, 0)
            .apply()

        try {
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                FirebaseConfig.database()
                    .getReference("users")
                    .child(uid)
                    .child("scan_history")
                    .removeValue()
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
                // Stop the edge server without recording a session. This runs
                // during logout/account switch, when the next account's UID may
                // already be active, so recording here could leak the previous
                // account's run into the new account's history.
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
            .remove(KEY_SCHEDULE_ENABLED)
            .remove(KEY_SCHEDULE_HOUR)
            .remove(KEY_SCHEDULE_MINUTE)
            .remove(KEY_SCHEDULE_DURATION)
            .remove(KEY_SCHEDULE_REPEAT)
            .remove(KEY_SCHEDULE_DATE_MILLIS)
            .apply()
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
            // Account switched, or local rows predate per-account tagging.
            // Never merge another account's cached sessions into this one.
            prefs.edit()
                .remove(KEY_SESSION_HISTORY)
                .remove(KEY_SESSION_COUNTER)
                .putString(KEY_LAST_UID, uid)
                .apply()
        }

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
            // Cloud has 0 sessions for this user. Return only sessions verified for this user.
            return getCompletedSessions(context)
        }

        val cloud = snapshot.children.mapNotNull { child ->
            try {
                Gson().fromJson(Gson().toJson(child.value), ScanSession::class.java)
            } catch (_: Exception) {
                null
            }
        }.filterNot { isLegacyDemoSession(it) }
            .map { normalizeLegacySession(context, it) }

        val local = getCompletedSessions(context)

        val merged = (cloud + local)
            .filterNot { isLegacyDemoSession(it) }
            .associateBy { it.id }
            .values
            .sortedByDescending { sessionCounter(it) }
            .take(30)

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
        if (duration == 0) return -1L // Continuous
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

        return sessions.groupBy { it.effectiveBatchId }
            .map { (batchId, group) ->
                val sortedDays = group.sortedWith(compareBy<ScanSession> { it.dayNumber }.thenBy { it.timestamp })
                val latest = sortedDays.last()
                val completed = sortedDays.any { it.isBatchCompleted }
                BatchGroup(
                    batchId = batchId,
                    batchName = latest.effectiveBatchName,
                    barnName = latest.barnName.ifBlank { "Main Barn" },
                    zoneName = latest.zoneName.ifBlank { "Zone 1" },
                    isCompleted = completed,
                    latestDayNumber = latest.dayNumber.coerceAtLeast(sortedDays.size),
                    latestVerdict = latest.effectiveDayVerdict,
                    days = sortedDays
                )
            }
            .sortedByDescending { it.days.maxOfOrNull { d -> d.timestamp } ?: 0L }
    }

    fun getActiveBatches(context: Context): List<BatchGroup> {
        return getAllBatches(context).filter { !it.isCompleted }
    }

    fun wasLastDayScannedToday(context: Context, batchId: String): Boolean {
        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId } ?: return false
        val lastDay = batch.days.lastOrNull() ?: return false
        val todayStr = SimpleDateFormat("MMM d, yyyy", Locale.getDefault()).format(Calendar.getInstance().time)
        return lastDay.date.equals(todayStr, ignoreCase = true)
    }

    fun getNextDayForBatch(context: Context, batchId: String): Int {
        val batch = getAllBatches(context).firstOrNull { it.batchId == batchId } ?: return 1
        return (batch.latestDayNumber + 1).coerceAtLeast(1)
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
            }
        } catch (_: Exception) {}
    }

    /**
     * Inserts a realistic Day 1 baseline record so the user can test
     * "Continue Day 2", "Scan Monitoring -> Continue Previous Batch", and "Done Monitoring"
     * even when no live chickens are in front of the camera.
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
        val session = recordCompletedSession(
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
            dayBaseline = baseline
        )

        // Backdate Test Batch Day 1 to yesterday so continuing to Day 2 today shows realistic multi-day dates
        val yesterdayCal = Calendar.getInstance().apply { add(Calendar.DAY_OF_YEAR, -1) }
        val yesterdayDate = SimpleDateFormat("MMM d, yyyy", Locale.getDefault()).format(yesterdayCal.time)
        val backdated = session.copy(
            date = yesterdayDate,
            timestamp = yesterdayCal.timeInMillis
        )
        val updatedList = getCompletedSessions(context).map { if (it.id == session.id) backdated else it }
        getPrefs(context).edit().putString(KEY_SESSION_HISTORY, Gson().toJson(updatedList)).apply()
        return backdated
    }
}
