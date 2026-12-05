package com.example.poultrysense.data

import kotlin.math.abs

/**
 * Model representing a physical color marker (back paint #1..#9 or unpainted #10) on a chicken.
 */
data class ChickenTagInfo(
    val tagNumber: Int,
    val colorName: String,
    val colorHex: String,
    val textColorHex: String,
    val chipBgHex: String,
    val chipBorderHex: String,
    val chipTextHex: String,
    val emoji: String,
    val shortLabel: String,
    val displayLabel: String,
    val physicalDescription: String
)

/**
 * Helper providing deterministic color-to-ID mappings for up to 10 monitored chickens:
 * slots #1..#9 correspond to 9 distinct back-paint colors, and slot #10 represents
 * the single unpainted chicken.
 */
object ChickenTagHelper {

    const val MAX_FLOCK_SLOTS = 10
    const val UNPAINTED_SLOT = 10

    private data class TagColorDef(
        val name: String,
        val colorHex: String,
        val textColorHex: String,
        val chipBgHex: String,
        val chipBorderHex: String,
        val chipTextHex: String,
        val emoji: String
    )

    // 9 High-Contrast Back-Paint Colors (#1..#9) + #10 Unpainted
    private val PALETTE = listOf(
        TagColorDef(
            name = "Red",
            colorHex = "#FF1744",
            textColorHex = "#FFFFFF",
            chipBgHex = "#FFF1F2",
            chipBorderHex = "#FECDD3",
            chipTextHex = "#BE123C",
            emoji = "🔴"
        ),
        TagColorDef(
            name = "Blue",
            colorHex = "#0091EA",
            textColorHex = "#FFFFFF",
            chipBgHex = "#F0F9FF",
            chipBorderHex = "#BAE6FD",
            chipTextHex = "#0369A1",
            emoji = "🔵"
        ),
        TagColorDef(
            name = "Yellow",
            colorHex = "#FFD600",
            textColorHex = "#000000",
            chipBgHex = "#FEFCE8",
            chipBorderHex = "#FEF08A",
            chipTextHex = "#854D0E",
            emoji = "🟡"
        ),
        TagColorDef(
            name = "Green",
            colorHex = "#00E676",
            textColorHex = "#000000",
            chipBgHex = "#F0FDF4",
            chipBorderHex = "#BBF7D0",
            chipTextHex = "#15803D",
            emoji = "🟢"
        ),
        TagColorDef(
            name = "Orange",
            colorHex = "#FF6D00",
            textColorHex = "#FFFFFF",
            chipBgHex = "#FFF7ED",
            chipBorderHex = "#FED7AA",
            chipTextHex = "#C2410C",
            emoji = "🟠"
        ),
        TagColorDef(
            name = "Purple",
            colorHex = "#AA00FF",
            textColorHex = "#FFFFFF",
            chipBgHex = "#FAF5FF",
            chipBorderHex = "#E9D5FF",
            chipTextHex = "#7E22CE",
            emoji = "🟣"
        ),
        TagColorDef(
            name = "Pink",
            colorHex = "#FF4081",
            textColorHex = "#FFFFFF",
            chipBgHex = "#FDF2F8",
            chipBorderHex = "#FBCFE8",
            chipTextHex = "#BE185D",
            emoji = "🌸"
        ),
        TagColorDef(
            name = "Cyan",
            colorHex = "#00E5FF",
            textColorHex = "#000000",
            chipBgHex = "#ECFEFF",
            chipBorderHex = "#A5F3FC",
            chipTextHex = "#0E7490",
            emoji = "🔷"
        ),
        TagColorDef(
            name = "Black",
            colorHex = "#1E293B",
            textColorHex = "#FFFFFF",
            chipBgHex = "#F1F5F9",
            chipBorderHex = "#CBD5E1",
            chipTextHex = "#0F172A",
            emoji = "⚫"
        ),
        TagColorDef(
            name = "Unpainted",
            colorHex = "#64748B",
            textColorHex = "#FFFFFF",
            chipBgHex = "#F8FAFC",
            chipBorderHex = "#E2E8F0",
            chipTextHex = "#475569",
            emoji = "⚪"
        )
    )

    /**
     * Deterministically maps a chicken ID number to its paint color / unpainted tag.
     */
    fun getTagInfo(chickenNumber: Int): ChickenTagInfo {
        val safeNumber = if (chickenNumber <= 0) 1 else chickenNumber
        val index = (abs(safeNumber - 1)) % PALETTE.size
        val colorDef = PALETTE[index]
        val isUnpainted = colorDef.name.equals("Unpainted", ignoreCase = true)

        return ChickenTagInfo(
            tagNumber = safeNumber,
            colorName = colorDef.name,
            colorHex = colorDef.colorHex,
            textColorHex = colorDef.textColorHex,
            chipBgHex = colorDef.chipBgHex,
            chipBorderHex = colorDef.chipBorderHex,
            chipTextHex = colorDef.chipTextHex,
            emoji = colorDef.emoji,
            shortLabel = "${colorDef.name.uppercase()} #$safeNumber",
            displayLabel = if (isUnpainted) {
                "${colorDef.emoji} Unpainted #$safeNumber"
            } else {
                "${colorDef.emoji} ${colorDef.name} Paint #$safeNumber"
            },
            physicalDescription = if (isUnpainted) {
                "Unpainted Natural Bird #$safeNumber"
            } else {
                "Bright ${colorDef.name} Back Paint #$safeNumber"
            }
        )
    }

    /**
     * Resolves tag info directly from a detected paint color name (e.g. "red", "blue", "black", "unpainted").
     */
    fun getTagByColorName(colorName: String?): ChickenTagInfo? {
        if (colorName.isNullOrBlank()) return null
        val idx = PALETTE.indexOfFirst { it.name.equals(colorName.trim(), ignoreCase = true) }
        if (idx < 0) return null
        return getTagInfo(idx + 1)
    }

    /**
     * Resolves tag info from a string ID or color-keyed identity ID (e.g., "color_blue" -> #2 Blue).
     */
    fun getTagInfo(chickenIdStr: String?): ChickenTagInfo? {
        if (chickenIdStr.isNullOrBlank()) return null
        if (chickenIdStr.startsWith("color_", ignoreCase = true)) {
            val colorKey = chickenIdStr.removePrefix("color_")
            getTagByColorName(colorKey)?.let { return it }
        }
        val digits = chickenIdStr.filter { it.isDigit() }
        val num = digits.toIntOrNull() ?: (abs(chickenIdStr.hashCode()) % PALETTE.size + 1)
        return getTagInfo(num)
    }

    /**
     * Resolves chicken tag information from alert fields.
     */
    fun resolveTag(chickenId: String?, title: String? = null, description: String? = null): ChickenTagInfo? {
        if (!chickenId.isNullOrBlank()) {
            return getTagInfo(chickenId)
        }

        val combined = "${title.orEmpty()} ${description.orEmpty()}"
        val match = Regex("""(?:Chicken|Tag|Band|Bird|Paint)\s*#?(\d+)""", RegexOption.IGNORE_CASE).find(combined)
            ?: Regex("""#(\d+)""").find(combined)

        if (match != null) {
            val num = match.groupValues[1].toIntOrNull()
            if (num != null) {
                return getTagInfo(num)
            }
        }

        return null
    }

    /** Returns the 9 paint color tags (#1..#9) excluding the unpainted #10 slot. */
    fun getPaintPalette(): List<ChickenTagInfo> {
        return (1 until PALETTE.size).map { getTagInfo(it) }
    }

    /** Returns all 10 standard tags (#1..#9 Paint Colors + #10 Unpainted). */
    fun getAllStandardTags(): List<ChickenTagInfo> {
        return (1..PALETTE.size).map { getTagInfo(it) }
    }
}
