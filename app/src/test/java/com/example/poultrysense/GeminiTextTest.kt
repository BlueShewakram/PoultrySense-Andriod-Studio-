package com.example.poultrysense

import com.example.poultrysense.util.formatVerdictSummary
import com.example.poultrysense.util.isGeminiVerdict
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class GeminiTextTest {

    @Test
    fun geminiSummaryGetsCheckAndLosesLiteralLabel() {
        assertEquals(
            "\u2713 Clean plumage and normal gait.",
            formatVerdictSummary("Gemini: Clean plumage and normal gait.", true)
        )
    }

    @Test
    fun localSummaryStaysUnmarked() {
        assertEquals(
            "Bird is resting in the litter.",
            formatVerdictSummary("Bird is resting in the litter.", false)
        )
    }

    @Test
    fun legacyPrefixInfersGeminiSourceEvenWithoutFlag() {
        assertEquals(
            "\u2713 Clean plumage and normal gait.",
            formatVerdictSummary("Gemini: Clean plumage and normal gait.", false)
        )
    }

    @Test
    fun blankSummaryStaysBlank() {
        assertEquals("", formatVerdictSummary("  Gemini:  ", true))
        assertEquals("", formatVerdictSummary(null, false))
    }

    @Test
    fun verdictSourceDetectionUsesFlagsBeforeText() {
        assertTrue(isGeminiVerdict(mapOf("gemini_evaluated" to true)))
        assertTrue(isGeminiVerdict(mapOf("gemini_verified" to true)))
        assertTrue(isGeminiVerdict(mapOf("verdict_source" to "gemini")))
        assertTrue(isGeminiVerdict(mapOf("gemini_summary" to "Gemini: legacy")))
        assertFalse(isGeminiVerdict(mapOf("verdict_source" to "local_fallback")))
        assertFalse(isGeminiVerdict(mapOf("gemini_summary" to "Local edge summary")))
    }
}
