package com.example.poultrysense.data

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities

object ServerPreferences {

    private const val PREFS_NAME = "poultrysense_server_prefs"
    private const val KEY_SERVER_IP = "server_ip"
    private const val KEY_LAN_IP = "lan_ip"
    private const val KEY_REMOTE_URL = "remote_url"
    private const val KEY_IS_REMOTE_MODE = "is_remote_mode"
    private const val KEY_API_TOKEN = "api_token"
    private const val KEY_REMOTE_LOW_BANDWIDTH = "remote_low_bandwidth"
    private const val KEY_REMOTE_ON_DEMAND_VIDEO = "remote_on_demand_video"
    private const val DEFAULT_IP = "10.0.0.30"
    private const val PORT = "5000"

    private const val KEY_DESKTOP_MAC = "desktop_mac"
    private const val DEFAULT_MAC = "FF:FF:FF:FF:FF:FF"

    /**
     * Normalizes an IP, host:port, or full http(s):// URL into a base URL without trailing slash.
     */
    fun toBaseUrl(endpointRaw: String): String {
        val trimmed = endpointRaw.trim().trimEnd('/')
        if (trimmed.isEmpty()) return "http://$DEFAULT_IP:$PORT"

        val hasScheme = trimmed.startsWith("http://", ignoreCase = true) ||
            trimmed.startsWith("https://", ignoreCase = true)
        if (hasScheme) {
            return trimmed
        }

        val hostPart = trimmed.substringBefore("/")
        return if (hostPart.contains(":")) {
            "http://$trimmed"
        } else {
            "http://$hostPart:$PORT"
        }
    }

    /**
     * Cleans user input without destroying https:// schemes or custom ports.
     */
    fun cleanEndpointInput(endpointRaw: String): String {
        val trimmed = endpointRaw.trim().trimEnd('/')
        if (trimmed.isEmpty()) return ""
        return if (trimmed.startsWith("http://", ignoreCase = true)) {
            val withoutScheme = trimmed.removePrefix("http://").removePrefix("HTTP://")
            if (withoutScheme.endsWith(":$PORT")) {
                withoutScheme.removeSuffix(":$PORT")
            } else if (!withoutScheme.contains(":")) {
                withoutScheme
            } else {
                trimmed
            }
        } else {
            trimmed
        }
    }

    fun isTailscaleIp(endpointRaw: String): Boolean {
        val host = extractHost(endpointRaw)
        val parts = host.split(".")
        if (parts.size != 4) return false
        val first = parts[0].toIntOrNull() ?: return false
        val second = parts[1].toIntOrNull() ?: return false
        return first == 100 && second in 64..127
    }

    fun isRemoteEndpoint(endpointRaw: String): Boolean {
        val trimmed = endpointRaw.trim()
        if (trimmed.startsWith("https://", ignoreCase = true)) return true
        if (isTailscaleIp(trimmed)) return true
        val host = extractHost(trimmed)
        if (host.isBlank()) return false
        val isPrivateV4 = host.startsWith("192.168.") ||
            host.startsWith("10.") ||
            host.startsWith("127.") ||
            is172Private(host)
        return !isPrivateV4
    }

    private fun is172Private(host: String): Boolean {
        val parts = host.split(".")
        if (parts.size != 4) return false
        val first = parts[0].toIntOrNull() ?: return false
        val second = parts[1].toIntOrNull() ?: return false
        return first == 172 && second in 16..31
    }

    fun extractHost(endpointRaw: String): String {
        return endpointRaw.trim()
            .removePrefix("http://")
            .removePrefix("https://")
            .removePrefix("HTTP://")
            .removePrefix("HTTPS://")
            .substringBefore("/")
            .substringBefore(":")
            .trim()
    }

    /** Returns the full base URL, e.g. "http://192.168.1.50:5000" or "https://barn.example.com" */
    fun getBaseUrl(context: Context): String {
        return toBaseUrl(getIp(context))
    }

    /** Returns the active saved endpoint (IP, host:port, or https:// URL) */
    fun getIp(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getString(KEY_SERVER_IP, DEFAULT_IP) ?: DEFAULT_IP
    }

    /** Saves an active endpoint (supports plain LAN IP, Tailscale IP, host:port, or https:// URL) */
    fun saveIp(context: Context, endpoint: String, isRemoteOverride: Boolean? = null) {
        val clean = cleanEndpointInput(endpoint)
        if (clean.isEmpty()) return
        val remote = isRemoteOverride ?: isRemoteEndpoint(clean)
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit().apply {
            putString(KEY_SERVER_IP, clean)
            putBoolean(KEY_IS_REMOTE_MODE, remote)
            if (remote) {
                putString(KEY_REMOTE_URL, clean)
            } else {
                putString(KEY_LAN_IP, clean)
            }
        }.apply()
    }

    fun saveCloudEndpoints(context: Context, lanIp: String?, remoteUrl: String?) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit().apply {
            if (!lanIp.isNullOrBlank()) putString(KEY_LAN_IP, cleanEndpointInput(lanIp))
            if (!remoteUrl.isNullOrBlank()) putString(KEY_REMOTE_URL, cleanEndpointInput(remoteUrl))
        }.apply()
    }

    fun getLanIp(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getString(KEY_LAN_IP, "") ?: ""
    }

    fun getRemoteUrl(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getString(KEY_REMOTE_URL, "") ?: ""
    }

    fun isRemoteMode(context: Context): Boolean {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getBoolean(KEY_IS_REMOTE_MODE, false) || isRemoteEndpoint(getIp(context))
    }

    fun isMeteredConnection(context: Context): Boolean {
        return try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
                ?: return false
            val network = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(network) ?: return false
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) ||
                !caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED)
        } catch (_: Exception) {
            false
        }
    }

    fun shouldUseLowBandwidthStream(context: Context): Boolean {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val enabled = prefs.getBoolean(KEY_REMOTE_LOW_BANDWIDTH, true)
        return enabled && (isRemoteMode(context) || isMeteredConnection(context))
    }

    fun isRemoteOnDemandEnabled(context: Context): Boolean {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getBoolean(KEY_REMOTE_ON_DEMAND_VIDEO, true)
    }

    fun getApiToken(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getString(KEY_API_TOKEN, "")?.trim() ?: ""
    }

    fun saveApiToken(context: Context, token: String) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit().putString(KEY_API_TOKEN, token.trim()).apply()
    }

    fun getDisplayLabel(context: Context): String {
        val endpoint = getIp(context)
        val mode = if (isRemoteMode(context)) "Remote" else "LAN"
        return if (endpoint.startsWith("http://", ignoreCase = true) || endpoint.startsWith("https://", ignoreCase = true)) {
            "$endpoint • $mode"
        } else {
            "$endpoint • Port $PORT ($mode)"
        }
    }

    /** Returns saved desktop MAC address for Wake-on-LAN */
    fun getDesktopMac(context: Context): String {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        return prefs.getString(KEY_DESKTOP_MAC, DEFAULT_MAC) ?: DEFAULT_MAC
    }

    /** Saves desktop MAC address for Wake-on-LAN */
    fun saveDesktopMac(context: Context, mac: String) {
        val clean = mac.trim().uppercase()
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        prefs.edit().putString(KEY_DESKTOP_MAC, clean).apply()
    }
}
