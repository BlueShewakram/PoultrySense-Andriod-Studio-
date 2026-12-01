package com.example.poultrysense.data

import android.content.Context
import android.net.wifi.WifiManager
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.tasks.await
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.Dispatcher
import okhttp3.OkHttpClient
import okhttp3.Request
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

object AiServerScanner {

    data class CloudEndpoints(
        val lanIp: String?,
        val remoteUrl: String?
    )

    private val fastHttpClient = OkHttpClient.Builder()
        .connectTimeout(1800, TimeUnit.MILLISECONDS)
        .readTimeout(2000, TimeUnit.MILLISECONDS)
        .dispatcher(Dispatcher().apply {
            maxRequests = 128
            maxRequestsPerHost = 64
        })
        .build()

    private val remoteHttpClient = OkHttpClient.Builder()
        .connectTimeout(4500, TimeUnit.MILLISECONDS)
        .readTimeout(4500, TimeUnit.MILLISECONDS)
        .build()

    /**
     * Hybrid Auto-Discovery for PoultrySense AI Hub:
     * Tries local Wi-Fi first (Saved Endpoint -> Cloud LAN IP -> UDP Beacon -> Gateway -> Subnet Sweep),
     * then automatically falls back to the registered Remote Endpoint (Tailscale IP / HTTPS Tunnel).
     */
    suspend fun discoverServer(
        context: Context,
        onProgress: ((String) -> Unit)? = null
    ): String? = withContext(Dispatchers.IO) {

        val notifyProgress: suspend (String) -> Unit = { msg ->
            if (onProgress != null) {
                withContext(Dispatchers.Main) {
                    try {
                        onProgress(msg)
                    } catch (_: Exception) {}
                }
            }
        }

        val apiToken = ServerPreferences.getApiToken(context)

        // ─── STAGE 1: Saved Endpoint Check ──────────
        val savedEndpoint = ServerPreferences.getIp(context).trim()
        if (savedEndpoint.isNotEmpty()) {
            notifyProgress("Checking previous connection ($savedEndpoint)...")
            if (verifyServer(savedEndpoint, apiToken)) {
                ServerPreferences.saveIp(context, savedEndpoint)
                return@withContext savedEndpoint
            }
        }

        // ─── STAGE 2: Fetch Cloud Registry (LAN IP + Remote URL/Tailscale) ───
        notifyProgress("Checking Firebase Cloud registry for Edge PC...")
        val cloud = fetchCloudEndpoints()
        if (cloud != null) {
            ServerPreferences.saveCloudEndpoints(context, cloud.lanIp, cloud.remoteUrl)
            val cloudLan = cloud.lanIp
            if (!cloudLan.isNullOrBlank() && cloudLan != savedEndpoint) {
                notifyProgress("Testing Edge PC on local Wi-Fi ($cloudLan)...")
                if (verifyServer(cloudLan, apiToken)) {
                    ServerPreferences.saveIp(context, cloudLan, isRemoteOverride = false)
                    return@withContext cloudLan
                }
            }
            val cloudRemote = cloud.remoteUrl
            if (!cloudRemote.isNullOrBlank() && cloudRemote != savedEndpoint) {
                notifyProgress("Testing Tailscale / Remote Hub ($cloudRemote)...")
                if (verifyServer(cloudRemote, apiToken)) {
                    ServerPreferences.saveIp(context, cloudRemote, isRemoteOverride = true)
                    return@withContext cloudRemote
                }
            }
        }

        // ─── STAGE 3: UDP Broadcast Discovery with MulticastLock ───────
        notifyProgress("Searching local Wi-Fi with instant beacon...")
        val localIp = getDeviceLocalIp()
        val subnetPrefix = if (localIp != null && localIp.contains(".")) {
            localIp.substringBeforeLast(".") + "."
        } else {
            null
        }

        val udpResult = tryUdpDiscovery(context, subnetPrefix)
        if (udpResult != null && verifyServer(udpResult, apiToken)) {
            ServerPreferences.saveIp(context, udpResult, isRemoteOverride = false)
            return@withContext udpResult
        }

        // ─── STAGE 4: Default Gateway Check (Hotspot / PC Gateway) ─
        notifyProgress("Checking router / hotspot gateway...")
        val gatewayIp = getGatewayIp(context)
        if (gatewayIp != null && verifyServer(gatewayIp, apiToken)) {
            ServerPreferences.saveIp(context, gatewayIp, isRemoteOverride = false)
            return@withContext gatewayIp
        }

        // ─── STAGE 5: Fast Concurrent Subnet Sweep (skip Tailscale 100.x CGNAT) ───
        if (subnetPrefix != null && !subnetPrefix.startsWith("100.")) {
            notifyProgress("Scanning subnet ${subnetPrefix}x for AI Hub...")
            val sweepResult = sweepSubnet(subnetPrefix, apiToken)
            if (sweepResult != null) {
                ServerPreferences.saveIp(context, sweepResult, isRemoteOverride = false)
                return@withContext sweepResult
            }
        }

        // ─── STAGE 6: Hybrid Remote Fallback (Tailscale / HTTPS Tunnel) ───────
        val remoteCandidate = cloud?.remoteUrl?.takeIf { it.isNotBlank() }
            ?: ServerPreferences.getRemoteUrl(context).takeIf { it.isNotBlank() }
        if (!remoteCandidate.isNullOrBlank()) {
            notifyProgress("Trying remote endpoint ($remoteCandidate)...")
            if (verifyServer(remoteCandidate, apiToken)) {
                ServerPreferences.saveIp(context, remoteCandidate, isRemoteOverride = true)
                return@withContext remoteCandidate
            }
        }

        // Never overwrite active config with an unverified unreachable LAN IP.
        null
    }

    /**
     * Fetches both LAN IP and remote endpoint (Tailscale IP / Tunnel URL) from Firebase RTDB.
     */
    suspend fun fetchCloudEndpoints(): CloudEndpoints? = withContext(Dispatchers.IO) {
        try {
            val snapshot = withTimeoutOrNull(5000L) {
                FirebaseConfig.database()
                    .getReference("system_control")
                    .child("ai_server_ip")
                    .get()
                    .await()
            } ?: return@withContext null

            if (!snapshot.exists()) return@withContext null
            when (val value = snapshot.value) {
                is String -> CloudEndpoints(lanIp = value.trim().ifEmpty { null }, remoteUrl = null)
                is Map<*, *> -> {
                    val lan = ((value["lan_ip"] as? String) ?: (value["ip"] as? String))?.trim()?.ifEmpty { null }
                    val remote = ((value["remote_url"] as? String) ?: (value["tailscale_ip"] as? String))
                        ?.trim()
                        ?.ifEmpty { null }
                    CloudEndpoints(lanIp = lan, remoteUrl = remote)
                }
                else -> null
            }
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Backward-compatible helper returning the best reachable candidate reported in Firebase.
     */
    suspend fun fetchCloudServerIp(): String? {
        val endpoints = fetchCloudEndpoints() ?: return null
        return endpoints.lanIp ?: endpoints.remoteUrl
    }

    /**
     * Broadcasts UDP beacon on port 5005 to 255.255.255.255 and directed subnet broadcast.
     */
    private fun tryUdpDiscovery(context: Context, subnetPrefix: String?): String? {
        val wifiManager = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        val multicastLock = try {
            wifiManager?.createMulticastLock("poultrysense_udp_lock")?.apply {
                setReferenceCounted(true)
                acquire()
            }
        } catch (_: Exception) {
            null
        }

        var socket: DatagramSocket? = null
        return try {
            socket = DatagramSocket()
            socket.broadcast = true
            socket.soTimeout = 1200

            val message = "POULTRYSENSE_DISCOVER"
            val buffer = message.toByteArray()

            // 1. Send to global broadcast
            try {
                val packetAll = DatagramPacket(
                    buffer,
                    buffer.size,
                    InetAddress.getByName("255.255.255.255"),
                    5005
                )
                socket.send(packetAll)
            } catch (_: Exception) {}

            // 2. Also send to directed subnet broadcast (e.g. 192.168.0.255)
            if (subnetPrefix != null) {
                try {
                    val directedPacket = DatagramPacket(
                        buffer,
                        buffer.size,
                        InetAddress.getByName("${subnetPrefix}255"),
                        5005
                    )
                    socket.send(directedPacket)
                } catch (_: Exception) {}
            }

            // Receive reply
            val receiveBuffer = ByteArray(1024)
            val receivePacket = DatagramPacket(receiveBuffer, receiveBuffer.size)
            socket.receive(receivePacket)

            val reply = String(receivePacket.data, 0, receivePacket.length)
            if (reply.contains("poultrysense")) {
                receivePacket.address.hostAddress
            } else {
                null
            }
        } catch (_: Exception) {
            null
        } finally {
            socket?.close()
            try {
                if (multicastLock?.isHeld == true) {
                    multicastLock.release()
                }
            } catch (_: Exception) {}
        }
    }

    /**
     * Checks if an endpoint (LAN IP, Tailscale IP, host:port, or https:// URL) is running PoultrySense AI.
     */
    fun verifyServer(endpoint: String, apiToken: String = ""): Boolean {
        val clean = endpoint.trim()
        if (clean.isEmpty()) return false
        val isRemote = clean.startsWith("https://", ignoreCase = true) ||
            clean.startsWith("http://", ignoreCase = true) ||
            clean.startsWith("100.")
        val client = if (isRemote) remoteHttpClient else fastHttpClient
        return try {
            val baseUrl = ServerPreferences.toBaseUrl(clean)
            val builder = Request.Builder().url("$baseUrl/status")
            if (apiToken.isNotBlank()) {
                builder.header("X-API-Key", apiToken)
                builder.header("Authorization", "Bearer $apiToken")
            }
            client.newCall(builder.build()).execute().use { response ->
                response.isSuccessful
            }
        } catch (_: Exception) {
            false
        }
    }

    /**
     * Ultra-fast TCP socket connect probe (for rapid /24 LAN sweeps).
     */
    private fun isPortOpen(ip: String, port: Int, timeoutMs: Int): Boolean {
        return try {
            Socket().use { socket ->
                socket.connect(InetSocketAddress(ip, port), timeoutMs)
                true
            }
        } catch (_: Exception) {
            false
        }
    }

    /**
     * Retrieves the Wi-Fi default gateway IP (common for Windows Hotspot: 192.168.137.1).
     */
    private fun getGatewayIp(context: Context): String? {
        return try {
            val wifiManager = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
            val dhcpInfo = wifiManager?.dhcpInfo ?: return null
            val ip = dhcpInfo.gateway
            if (ip == 0) return null
            String.format(
                "%d.%d.%d.%d",
                ip and 0xff,
                ip shr 8 and 0xff,
                ip shr 16 and 0xff,
                ip shr 24 and 0xff
            )
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Retrieves the device's local IPv4 address on Wi-Fi (prioritizing wlan interfaces).
     */
    private fun getDeviceLocalIp(): String? {
        return try {
            val interfaces = NetworkInterface.getNetworkInterfaces()?.toList() ?: return null
            // Prioritize Wi-Fi and Ethernet interfaces over mobile data or virtual adapters
            val sorted = interfaces.sortedByDescending {
                val n = it.name.lowercase()
                n.startsWith("wlan") || n.startsWith("eth") || n.startsWith("ap")
            }
            for (intf in sorted) {
                if (intf.isLoopback || !intf.isUp) continue
                val addrs = intf.inetAddresses ?: continue
                for (addr in addrs) {
                    if (!addr.isLoopbackAddress && addr is Inet4Address) {
                        val host = addr.hostAddress
                        if (host != null && !host.startsWith("127.") && !host.startsWith("169.254.")) {
                            return host
                        }
                    }
                }
            }
            null
        } catch (_: Exception) {
            null
        }
    }

    /**
     * Parallel async sweep across host numbers 1..254 using fast TCP socket probes.
     */
    private suspend fun sweepSubnet(prefix: String, apiToken: String = ""): String? = coroutineScope {
        val foundIp = java.util.concurrent.atomic.AtomicReference<String?>(null)
        val stopFlag = AtomicBoolean(false)

        val deferreds = (1..254).map { hostNum ->
            async(Dispatchers.IO) {
                if (stopFlag.get()) return@async null
                val candidateIp = "$prefix$hostNum"
                if (isPortOpen(candidateIp, 5000, 350)) {
                    if (verifyServer(candidateIp, apiToken)) {
                        stopFlag.set(true)
                        foundIp.set(candidateIp)
                        candidateIp
                    } else {
                        null
                    }
                } else {
                    null
                }
            }
        }

        deferreds.awaitAll()
        foundIp.get()
    }
}
