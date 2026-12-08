package com.example.poultrysense.util

import java.util.Locale

private val LEGACY_GEMINI_PREFIX = Regex("^\\s*gemini\\s*:\\s*", RegexOption.IGNORE_CASE)

/**
 * Older builds stored summaries with a literal "Gemini:" prefix. Strip it so
 * the UI can show a single, consistent source marker instead.
 */
fun String.withoutGeminiPrefix(): String = replaceFirst(LEGACY_GEMINI_PREFIX, "").trim()

/**
 * Formats a verdict summary for display.
 *
 * Gemini-sourced text gets a leading check mark; local/edge text is shown
 * exactly as-is so the farmer can tell the two apart.
 */
fun formatVerdictSummary(summary: String?, fromGemini: Boolean): String {
    val raw = summary.orEmpty().trim()
    val legacyGemini = LEGACY_GEMINI_PREFIX.containsMatchIn(raw)
    val text = raw.withoutGeminiPrefix()
    if (text.isBlank()) return ""
    return if (fromGemini || legacyGemini) "\u2713 $text" else text
}

/** True when a Firebase verdict document says Gemini produced the verdict. */
fun isGeminiVerdict(verdict: Map<*, *>): Boolean {
    val source = verdict["verdict_source"]?.toString()?.lowercase(Locale.ROOT).orEmpty()
    val summary = verdict["gemini_summary"]?.toString().orEmpty()
    val reason = verdict["reason"]?.toString().orEmpty()
    return verdict["gemini_evaluated"] == true ||
        verdict["gemini_verified"] == true ||
        source == "gemini" ||
        summary.contains("Gemini:", ignoreCase = true) ||
        reason.contains("Gemini:", ignoreCase = true)
}
