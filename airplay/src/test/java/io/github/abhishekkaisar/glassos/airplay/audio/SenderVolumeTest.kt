package io.github.abhishekkaisar.glassos.airplay.audio

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SenderVolumeTest {
    @Test fun theSliderIsLinearInDecibels() {
        assertEquals(1f, SenderVolume.dbToFrac(0f)!!, 0f)
        assertEquals(0.5f, SenderVolume.dbToFrac(-15f)!!, 1e-6f)
        assertEquals(0f, SenderVolume.dbToFrac(-30f)!!, 0f)
        assertEquals("mute", 0f, SenderVolume.dbToFrac(-144f)!!, 0f)
        for (f in listOf(0.1f, 0.25f, 0.5f, 1f)) assertEquals(f, SenderVolume.dbToFrac(SenderVolume.fracToDb(f))!!, 1e-5f)
        assertEquals(-144f, SenderVolume.fracToDb(0f), 0f)
    }

    @Test fun volumesOutsideTheRangeAreHeldInIt() {
        assertEquals(1f, SenderVolume.dbToFrac(20f)!!, 0f)
        assertEquals(1f, SenderVolume.dbToFrac(Float.POSITIVE_INFINITY)!!, 0f)
        assertEquals(0f, SenderVolume.dbToFrac(-100f)!!, 0f)
        assertEquals(0f, SenderVolume.dbToFrac(Float.NEGATIVE_INFINITY)!!, 0f)
    }

    @Test fun aVolumeThatIsNoNumberIsIgnored() {
        assertNull(SenderVolume.dbToFrac(Float.NaN))
    }

    @Test fun theGainIsOneAtTheTopAndZeroWhenMuted() {
        assertEquals(1f, SenderVolume.gain(1f), 0f)
        assertEquals(0f, SenderVolume.gain(0f), 0f)
        assertEquals("-15 dB", 0.1778f, SenderVolume.gain(0.5f), 1e-3f)
    }
}
