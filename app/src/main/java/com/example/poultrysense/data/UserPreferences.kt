package com.example.poultrysense.data

import android.content.Context
import android.content.SharedPreferences
import com.example.poultrysense.data.models.User
import com.google.gson.Gson

object UserPreferences {
    private const val PREFS_NAME = "poultrysense_user_prefs"
    private const val KEY_CACHED_USER = "cached_user_json"
    private const val KEY_PENDING_SYNC = "profile_pending_cloud_sync"

    private fun getPrefs(context: Context): SharedPreferences {
        return context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    }

    fun saveUser(context: Context, user: User) {
        val json = Gson().toJson(user)
        getPrefs(context).edit().putString(KEY_CACHED_USER, json).apply()
    }

    fun getCachedUser(context: Context): User? {
        val json = getPrefs(context).getString(KEY_CACHED_USER, null) ?: return null
        return try {
            Gson().fromJson(json, User::class.java)
        } catch (e: Exception) {
            null
        }
    }

    fun clearUser(context: Context) {
        getPrefs(context).edit()
            .remove(KEY_CACHED_USER)
            .remove(KEY_PENDING_SYNC)
            .apply()
    }

    /**
     * Clears all user-specific data from the device including cached profile,
     * local avatar file, farm barns/zones, and scan history.
     */
    fun clearAllUserData(context: Context) {
        // Remove any alert notifications that belong to the previous account.
        try {
            NotificationHelper.cancelAll(context)
        } catch (_: Exception) {}
        clearUser(context)
        try {
            java.io.File(context.filesDir, "profile_avatar.jpg").delete()
        } catch (_: Exception) {}
        try {
            FarmZoneManager.resetToDefault(context)
        } catch (_: Exception) {}
        try {
            CheckupSessionManager.clearSessionData(context)
        } catch (_: Exception) {}
    }

    /** Marks that the last database write failed and should be retried on the next launch. */
    fun markPendingSync(context: Context) {
        getPrefs(context).edit().putBoolean(KEY_PENDING_SYNC, true).apply()
    }

    fun isPendingSync(context: Context): Boolean {
        return getPrefs(context).getBoolean(KEY_PENDING_SYNC, false)
    }

    fun clearPendingSync(context: Context) {
        getPrefs(context).edit().remove(KEY_PENDING_SYNC).apply()
    }
}
