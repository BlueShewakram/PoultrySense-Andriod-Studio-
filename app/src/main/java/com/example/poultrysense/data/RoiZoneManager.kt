package com.example.poultrysense.data

import android.content.Context
import android.content.SharedPreferences
import com.example.poultrysense.ui.monitor.ZoneGeometry
import com.example.poultrysense.ui.monitor.ZoneOverlayView
import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.database.DataSnapshot
import com.google.firebase.database.DatabaseError
import com.google.firebase.database.ValueEventListener
import org.json.JSONObject

/**
 * Persists manual Feeder & Waterer ROI zones locally and in Firebase RTDB
 * (`/system_control/roi_zones` + `/users/{uid}/roi_zones`) so configured zones
 * remain active across app restarts, server reboots, and sessions.
 */
object RoiZoneManager {

    private const val PREFS_NAME = "poultrysense_roi_zones"
    private const val KEY_JSON = "roi_zones_json"

    data class Snapshot(
        val feeder: ZoneOverlayView.Zone? = null,
        val waterer: ZoneOverlayView.Zone? = null,
        val updatedAt: Long = 0L,
        val clearedAt: Long = 0L
    ) {
        fun hasAnyZone(): Boolean = feeder != null || waterer != null
    }

    private fun getPrefs(context: Context): SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun activeUid(): String? = try {
        FirebaseAuth.getInstance().currentUser?.uid?.takeIf { it.isNotBlank() }
    } catch (_: Exception) {
        null
    }

    fun getLocalSnapshot(context: Context): Snapshot {
        val raw = getPrefs(context).getString(KEY_JSON, null) ?: return Snapshot()
        return try {
            fromJson(JSONObject(raw))
        } catch (_: Exception) {
            Snapshot()
        }
    }

    fun saveLocalSnapshot(context: Context, snapshot: Snapshot) {
        getPrefs(context).edit()
            .putString(KEY_JSON, toJson(snapshot).toString())
            .apply()
    }

    fun saveZone(
        context: Context,
        name: String,
        x: Float,
        y: Float,
        radius: Float
    ): Snapshot {
        val cleanName = name.trim().lowercase()
        val clampedRadius = ZoneGeometry.clampRadius(radius)
        val clampedCenter = ZoneGeometry.clampCenter(x, y, clampedRadius)
        val zone = ZoneOverlayView.Zone(cleanName, clampedCenter.first, clampedCenter.second, clampedRadius)

        val prev = getLocalSnapshot(context)
        val now = System.currentTimeMillis()
        val updated = when (cleanName) {
            "feeder" -> Snapshot(feeder = zone, waterer = prev.waterer, updatedAt = now, clearedAt = prev.clearedAt)
            "waterer" -> Snapshot(feeder = prev.feeder, waterer = zone, updatedAt = now, clearedAt = prev.clearedAt)
            else -> prev
        }
        saveLocalSnapshot(context, updated)
        pushToFirebase(updated)
        return updated
    }

    fun clearZones(context: Context): Snapshot {
        val now = System.currentTimeMillis()
        val cleared = Snapshot(feeder = null, waterer = null, updatedAt = now, clearedAt = now)
        saveLocalSnapshot(context, cleared)
        pushToFirebase(cleared)
        return cleared
    }

    fun mergeRemote(context: Context, remote: Snapshot): Pair<Snapshot, Boolean> {
        val local = getLocalSnapshot(context)
        if (remote.updatedAt <= local.updatedAt) {
            return local to false
        }
        saveLocalSnapshot(context, remote)
        return remote to true
    }

    fun pushToFirebase(snapshot: Snapshot) {
        try {
            val payload = toFirebaseMap(snapshot)
            FirebaseConfig.database()
                .getReference("system_control")
                .child("roi_zones")
                .setValue(payload)
            val uid = activeUid()
            if (!uid.isNullOrBlank()) {
                FirebaseConfig.database()
                    .getReference("users")
                    .child(uid)
                    .child("roi_zones")
                    .setValue(payload)
            }
        } catch (_: Exception) {}
    }

    fun fetchFromFirebase(context: Context, onResult: (Snapshot) -> Unit) {
        try {
            val sysRef = FirebaseConfig.database().getReference("system_control").child("roi_zones")
            sysRef.addListenerForSingleValueEvent(object : ValueEventListener {
                override fun onDataChange(snapshot: DataSnapshot) {
                    val parsed = fromFirebaseSnapshot(snapshot)
                    if (parsed != null && parsed.updatedAt > 0L) {
                        val (merged, _) = mergeRemote(context, parsed)
                        onResult(merged)
                        return
                    }
                    // Fallback to per-user node if system_control/roi_zones was not populated yet
                    val uid = activeUid()
                    if (uid.isNullOrBlank()) {
                        onResult(getLocalSnapshot(context))
                        return
                    }
                    FirebaseConfig.database().getReference("users").child(uid).child("roi_zones")
                        .addListenerForSingleValueEvent(object : ValueEventListener {
                            override fun onDataChange(userSnap: DataSnapshot) {
                                val userParsed = fromFirebaseSnapshot(userSnap)
                                if (userParsed != null && userParsed.updatedAt > 0L) {
                                    val (merged, _) = mergeRemote(context, userParsed)
                                    onResult(merged)
                                } else {
                                    val local = getLocalSnapshot(context)
                                    if (local.hasAnyZone()) pushToFirebase(local)
                                    onResult(local)
                                }
                            }

                            override fun onCancelled(error: DatabaseError) {
                                onResult(getLocalSnapshot(context))
                            }
                        })
                }

                override fun onCancelled(error: DatabaseError) {
                    onResult(getLocalSnapshot(context))
                }
            })
        } catch (_: Exception) {
            onResult(getLocalSnapshot(context))
        }
    }

    fun fromJson(obj: JSONObject): Snapshot {
        val zonesObj = obj.optJSONObject("zones")
        fun parseZone(name: String): ZoneOverlayView.Zone? {
            val z = zonesObj?.optJSONObject(name) ?: obj.optJSONObject(name) ?: return null
            val x = z.optDouble("x", Double.NaN)
            val y = z.optDouble("y", Double.NaN)
            if (x.isNaN() || y.isNaN()) return null
            val r = z.optDouble("radius", 0.10).toFloat()
            return ZoneOverlayView.Zone(name, x.toFloat().coerceIn(0f, 1f), y.toFloat().coerceIn(0f, 1f), ZoneGeometry.clampRadius(r))
        }
        val updatedAt = obj.optLong("updated_at", 0L)
        val clearedAt = obj.optLong("cleared_at", 0L)
        val feeder = parseZone("feeder")
        val waterer = parseZone("waterer")
        if (clearedAt >= updatedAt && clearedAt > 0L && feeder == null && waterer == null) {
            return Snapshot(null, null, updatedAt, clearedAt)
        }
        return Snapshot(feeder, waterer, updatedAt, clearedAt)
    }

    fun toJson(snapshot: Snapshot): JSONObject {
        val zonesObj = JSONObject()
        snapshot.feeder?.let { f ->
            zonesObj.put("feeder", JSONObject().put("x", f.x.toDouble()).put("y", f.y.toDouble()).put("radius", f.radius.toDouble()))
        }
        snapshot.waterer?.let { w ->
            zonesObj.put("waterer", JSONObject().put("x", w.x.toDouble()).put("y", w.y.toDouble()).put("radius", w.radius.toDouble()))
        }
        return JSONObject()
            .put("zones", zonesObj)
            .put("updated_at", snapshot.updatedAt)
            .put("cleared_at", snapshot.clearedAt)
    }

    private fun fromFirebaseSnapshot(snapshot: DataSnapshot): Snapshot? {
        if (!snapshot.exists()) return null
        val updatedAt = snapshot.child("updated_at").getValue(Long::class.java) ?: 0L
        val clearedAt = snapshot.child("cleared_at").getValue(Long::class.java) ?: 0L
        fun parseNode(name: String): ZoneOverlayView.Zone? {
            val child = snapshot.child("zones").child(name).takeIf { it.exists() }
                ?: snapshot.child(name).takeIf { it.exists() }
                ?: return null
            val x = (child.child("x").value as? Number)?.toFloat() ?: return null
            val y = (child.child("y").value as? Number)?.toFloat() ?: return null
            val r = (child.child("radius").value as? Number)?.toFloat() ?: 0.10f
            return ZoneOverlayView.Zone(name, x.coerceIn(0f, 1f), y.coerceIn(0f, 1f), ZoneGeometry.clampRadius(r))
        }
        return Snapshot(parseNode("feeder"), parseNode("waterer"), updatedAt, clearedAt)
    }

    private fun toFirebaseMap(snapshot: Snapshot): Map<String, Any> {
        val zonesMap = mutableMapOf<String, Any>()
        snapshot.feeder?.let { f ->
            zonesMap["feeder"] = mapOf(
                "x" to f.x.toDouble(),
                "y" to f.y.toDouble(),
                "radius" to f.radius.toDouble()
            )
        }
        snapshot.waterer?.let { w ->
            zonesMap["waterer"] = mapOf(
                "x" to w.x.toDouble(),
                "y" to w.y.toDouble(),
                "radius" to w.radius.toDouble()
            )
        }
        return mapOf(
            "zones" to zonesMap,
            "updated_at" to snapshot.updatedAt,
            "cleared_at" to snapshot.clearedAt
        )
    }
}
