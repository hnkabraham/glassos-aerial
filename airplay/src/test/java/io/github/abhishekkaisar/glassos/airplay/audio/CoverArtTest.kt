package io.github.abhishekkaisar.glassos.airplay.audio

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class CoverArtTest {
    @Test fun coversUpToTheLimitAreDecodedAsTheyAre() {
        assertEquals(1, CoverArt.sampleSize(1, 1))
        assertEquals(1, CoverArt.sampleSize(600, 600))
        assertEquals(1, CoverArt.sampleSize(CoverArt.MAX_SIDE, CoverArt.MAX_SIDE))
    }

    @Test fun largerOnesAreDecodedSmaller() {
        assertEquals(2, CoverArt.sampleSize(1025, 1025))
        assertEquals(2, CoverArt.sampleSize(1200, 1200))
        assertEquals(4, CoverArt.sampleSize(3000, 3000))
        assertEquals(4, CoverArt.sampleSize(4096, 4096))
        // The longer side counts, whichever it is.
        assertEquals(8, CoverArt.sampleSize(8192, 100))
        assertEquals(8, CoverArt.sampleSize(100, 8192))
        for (side in 1..4096) {
            val s = CoverArt.sampleSize(side, side)
            assertTrue("$side / $s", side / s in 1..CoverArt.MAX_SIDE)
            assertEquals("a power of two", 0, s and (s - 1))
        }
    }

    @Test fun whatIsNoPictureOrTooLargeIsRefused() {
        // BitmapFactory's bounds for bytes that are no picture.
        assertEquals(0, CoverArt.sampleSize(-1, -1))
        assertEquals(0, CoverArt.sampleSize(0, 500))
        assertEquals(0, CoverArt.sampleSize(500, 0))
        assertEquals(0, CoverArt.sampleSize(8193, 1))
        assertEquals("too many pixels", 0, CoverArt.sampleSize(8192, 8192))
        assertEquals(0, CoverArt.sampleSize(4097, 4096))
        assertEquals("no overflow", 0, CoverArt.sampleSize(Int.MAX_VALUE, Int.MAX_VALUE))
    }
}
