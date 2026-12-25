package io.github.abhishekkaisar.glassos.airplay.service

import io.github.abhishekkaisar.glassos.airplay.AirPlayStatus
import io.github.abhishekkaisar.glassos.airplay.AirPlayStatus.Mode
import io.github.abhishekkaisar.glassos.airplay.AirPlayStatus.State
import io.github.abhishekkaisar.glassos.airplay.audio.TrackInfo
import io.github.abhishekkaisar.glassos.airplay.ui.ReceiverScreen
import io.github.abhishekkaisar.glassos.airplay.ui.ReceiverScreen.Content
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SessionTest {
    private var now = 0L
    private fun session() = Session { now }

    /** What the service pushes for [s]. */
    private fun status(s: Session) = AirPlayStatus(state = State.RUNNING, name = "Den", port = 7000,
        connections = s.connections, mode = s.mode, title = s.track.title, artist = s.track.artist)

    /** As the service does for onMirrorRunning. */
    private fun Session.mirror(running: Boolean) { audioOnly = mirroring(running) }

    /** As the service does for onAudioFormat. */
    private fun Session.audio(music: Boolean) { audioStarts(music); if (music) audioOnly = true }

    @Test fun aSenderThatStopsMirroringAndStaysIsIdleNotPlaying() {
        val s = session()
        s.connections = 1
        s.mirror(true)
        s.audio(music = false)
        val mirroring = status(s)
        assertEquals(Mode.MIRROR, mirroring.mode)
        assertEquals(Content.VIDEO, ReceiverScreen.content(mirroring))

        s.mirror(false)
        val after = status(s)
        assertEquals(Mode.IDLE, after.mode)
        assertTrue("the screen goes back to what was there", ReceiverScreen.ended(mirroring, after))
        // Brought up again by hand meanwhile, it does not claim that something plays.
        assertEquals(Content.CONNECTING, ReceiverScreen.content(after))
        assertTrue("the sender can still be sent away", ReceiverScreen.offersDisconnect(after))

        s.connections = 0
        assertEquals(Content.READY, ReceiverScreen.content(status(s)))
    }

    @Test fun musicThatFollowsMirroringShowsOnceItsTrackIsKnown() {
        val s = session()
        s.connections = 1
        s.mirror(true)
        val mirroring = status(s)
        // The music stream is set up while the mirror stream still runs: the mirrored screen goes on showing.
        s.audio(music = true)
        assertEquals(Mode.MIRROR, s.mode)
        s.track = TrackInfo(title = "Song", artist = "Band")

        s.mirror(false)
        val music = status(s)
        assertEquals(Mode.AUDIO, music.mode)
        assertEquals(Content.NOW_PLAYING, ReceiverScreen.content(music))
        assertFalse(ReceiverScreen.ended(mirroring, music))
    }

    @Test fun musicThatPlayedBeforeMirroringAndGoesOnShowsAgain() {
        val s = session()
        s.connections = 1
        s.audio(music = true)
        assertEquals(Mode.AUDIO, s.mode)
        s.mirror(true)
        assertEquals(Mode.MIRROR, s.mode)
        s.mirror(false)
        assertEquals("no new stream was set up, the old one plays on", Mode.AUDIO, s.mode)
    }

    @Test fun musicThatEndedWhileMirroringDoesNotShowAfterIt() {
        val s = session()
        s.connections = 1
        s.mirror(true)
        s.audio(music = true)
        s.audioEnds()
        s.mirror(false)
        assertEquals(Mode.IDLE, s.mode)

        // The screen's own sound took the stream's place.
        s.mirror(true)
        s.audio(music = true)
        s.audio(music = false)
        s.mirror(false)
        assertEquals(Mode.IDLE, s.mode)
    }

    @Test fun mirroringThatEndsAfterItsSenderLeftLeavesNothingForTheNextOne() {
        val s = session()
        s.connections = 1
        s.mirror(true)
        s.audio(music = true)
        // The native side reports the end of the connection first, then of its mirror stream.
        s.sendersGone()
        s.mirror(false)
        s.connections = 1
        assertEquals(Mode.IDLE, s.mode)
    }

    @Test fun theLastSenderLeavingEndsTheMusic() {
        val s = session()
        s.connections = 1
        s.audioOnly = true
        s.track = TrackInfo(title = "Song")
        assertEquals(Mode.AUDIO, s.mode)
        s.sendersGone()
        assertEquals(Mode.IDLE, s.mode)
        assertEquals("", s.track.title)
    }

    @Test fun theCodeIsDoneOnceTheDeviceThatAskedStreams() {
        val s = session()
        assertTrue(s.pinAsked("1234"))
        assertFalse(s.pinDone)
        s.senderCame()
        assertTrue(s.pinDone)
        s.pinCleared()
        assertFalse(s.pinDone)
    }

    @Test fun aMirroredPhoneThatTurnsLeavesTheCodeAnotherDeviceAskedFor() {
        val s = session()
        s.pinAsked("1234")
        s.senderCame()
        s.pinCleared()
        s.mirror(true)
        // The second device asks: twice, as one that tries again does.
        assertTrue(s.pinAsked("5678"))
        assertFalse(s.pinAsked("5678"))
        assertFalse("the first one's picture changes its size", s.pinDone)
        // It gives the code and takes over: the first sender's end is reported before it counts.
        s.connections = 0
        s.sendersGone()
        assertEquals("5678", s.pin)
        s.senderCame()
        assertTrue(s.pinDone)
    }

    @Test fun aMirrorSizeIsOnlyWhatAScreenCanHave() {
        assertEquals(1920 to 1080, Session.videoSize(1920f, 1080f))
        assertEquals("portrait", 498 to 1080, Session.videoSize(498f, 1080f))
        assertEquals(8192 to 4320, Session.videoSize(8192f, 4320f))
        for ((w, h) in listOf(0f to 0f, 1920f to 0f, -1920f to 1080f, 0.5f to 0.5f, Float.NaN to 1080f, 1920f to Float.NaN,
            Float.POSITIVE_INFINITY to 1080f, 1e9f to 1080f, 8193f to 1080f)) {
            assertNull("$w x $h", Session.videoSize(w, h))
        }
    }

    @Test fun thePositionRunsOnFromTheLastReportWhilePlaying() {
        val s = session()
        now = 1_000
        assertTrue(s.progress(0, 44_100 * 10L, 44_100 * 200L))
        now = 6_000
        assertEquals(15_000L, s.currentPositionMs())
        s.setPlaying(false)
        now = 60_000
        assertEquals(15_000L, s.currentPositionMs())
        assertFalse("degenerate", s.progress(100, 100, 100))
    }
}
