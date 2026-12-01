package com.example.poultrysense.data

import android.content.Context
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.concurrent.TimeUnit

/**
 * Shared OkHttp client & request helper for talking to the PoultrySense Edge PC.
 * Automatically attaches the optional API token header when configured in ServerPreferences.
 */
object AiServerClient {

    val sharedClient: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(3500, TimeUnit.MILLISECONDS)
        .readTimeout(4500, TimeUnit.MILLISECONDS)
        .retryOnConnectionFailure(true)
        .build()

    fun newRequest(context: Context, path: String, block: (Request.Builder.() -> Unit)? = null): Request {
        val baseUrl = ServerPreferences.getBaseUrl(context)
        val cleanPath = if (path.startsWith("/")) path else "/$path"
        val builder = Request.Builder().url("$baseUrl$cleanPath")
        val token = ServerPreferences.getApiToken(context)
        if (token.isNotEmpty()) {
            builder.header("X-API-Key", token)
            builder.header("Authorization", "Bearer $token")
        }
        block?.invoke(builder)
        return builder.build()
    }

    fun newRawUrlRequest(context: Context?, fullUrl: String): Request {
        val builder = Request.Builder().url(fullUrl)
        val token = if (context != null) ServerPreferences.getApiToken(context) else ""
        if (token.isNotEmpty()) {
            builder.header("X-API-Key", token)
            builder.header("Authorization", "Bearer $token")
        }
        return builder.build()
    }
}

