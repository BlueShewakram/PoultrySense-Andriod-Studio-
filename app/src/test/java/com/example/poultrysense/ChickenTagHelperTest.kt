package com.example.poultrysense

import com.example.poultrysense.data.ChickenTagHelper
import com.example.poultrysense.data.models.DetectionItem
import com.google.gson.Gson
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Test

class ChickenTagHelperTest {

    @Test
    fun tenSlotPalette_maps9ColorsAnd10thUnpainted() {
        assertEquals(9, ChickenTagHelper.getPaintPalette().size)
        assertEquals(10, ChickenTagHelper.getAllStandardTags().size)

        assertEquals("Red", ChickenTagHelper.getTagInfo(1).colorName)
        assertEquals("Blue", ChickenTagHelper.getTagInfo(2).colorName)
        assertEquals("Black", ChickenTagHelper.getTagInfo(9).colorName)
        assertEquals("Unpainted", ChickenTagHelper.getTagInfo(10).colorName)
    }

    @Test
    fun resolveByColorNameAndIdentityId_returnsDeterministicTag() {
        val blue = ChickenTagHelper.getTagByColorName("blue")
        assertNotNull(blue)
        assertEquals(2, blue?.tagNumber)

        val fromIdentity = ChickenTagHelper.getTagInfo("color_black")
        assertNotNull(fromIdentity)
        assertEquals(9, fromIdentity?.tagNumber)
        assertEquals("Black", fromIdentity?.colorName)

        val unpainted = ChickenTagHelper.getTagInfo("color_unpainted")
        assertNotNull(unpainted)
        assertEquals(10, unpainted?.tagNumber)
        assertEquals("Unpainted", unpainted?.colorName)
    }

    @Test
    fun detectionItem_parsesPaintColorAndReidSource() {
        val json = """
            {
              "track_id": 2,
              "behavior": "walk",
              "paint_color": "blue",
              "paint_confidence": 0.92,
              "reid_source": "color_paint"
            }
        """.trimIndent()
        val item = Gson().fromJson(json, DetectionItem::class.java)
        assertEquals(2, item.trackId)
        assertEquals("blue", item.paintColor)
        assertEquals(0.92, item.paintConfidence ?: 0.0, 0.001)
        assertEquals("color_paint", item.reidSource)
    }
}
