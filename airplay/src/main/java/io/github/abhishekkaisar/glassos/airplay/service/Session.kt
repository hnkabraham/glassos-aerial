/*
 * Adapted from jqssun/android-airplay-server v0.0.36 (a46cca0); modified by GlassOS Aerial, 2026-10-25
 * Original work by jqssun and contributors, licensed under the GNU GPL v3 (see THIRD_PARTY_NOTICES.md).
 */
package io.github.abhishekkaisar.glassos.airplay.service

import io.github.abhishekkaisar.glassos.airplay.AirPlayStatus.Mode
import io.github.abhishekkaisar.glassos.airplay.audio.TrackInfo

// Pure (no android.* imports).

/**
 * The state of the senders connected to one receiver run, which jqssun kept in about 20 StateFlows
 * (AirPlayService.kt:95-160). Plain fields, main thread only: native callbacks post their changes there.
 * [clock] is a monotonic millisecond clock (SystemClock.elapsedRealtime in the service).
 */
internal class Session(private val clock: () -> Long) {
    /** Open sender connections. GlassOS: one counts from its first request on, or once it gave the PIN if there is one. */
    var connections = 0
    /** A mirror stream is running (mirror_video_running), reported before its first frame. */
    var mirrorRunning = false
    /** The mirror stream reported a real size. */
    var mirrorSized = false
    var videoWidth = 0
    var videoHeight = 0
    /** Music streaming, not the audio of a mirrored screen. */
    var audioOnly = false
    /** GlassOS: the audio stream set up last is music, not a mirrored screen's sound, and was not torn down since. */
    private var musicStream = false
    var pin: String? = null
        private set
    /** GlassOS: a sender came since the code was last asked for: with Require PIN on, only one that gave it does. */
    private var pinGiven = false
    var track = TrackInfo()
    var positionMs = 0L
    var durationMs = 0L
    var playing = true
        private set
    private var progressBaseMs = 0L
    private var progressBaseTime = 0L

    val mode: Mode
        get() = when {
            mirrorRunning -> Mode.MIRROR
            audioOnly && connections > 0 -> Mode.AUDIO
            else -> Mode.IDLE
        }

    /** GlassOS: a device asks for the code. Returns whether that changes what shows. */
    fun pinAsked(code: String): Boolean {
        pinGiven = false
        if (pin == code) return false
        pin = code
        return true
    }

    fun pinCleared() {
        pin = null
    }

    /**
     * GlassOS: whether a stream that starts, or changes, is the one the code was for. It is not while the sender
     * mirrors that was there before another device asked.
     */
    val pinDone: Boolean get() = pin != null && pinGiven

    fun senderCame() {
        connections++
        pinGiven = true
    }

    /** GlassOS: the sender set up its audio stream: [music], or the sound of its mirrored screen. */
    fun audioStarts(music: Boolean) {
        musicStream = music
    }

    fun audioEnds() {
        musicStream = false
    }

    /**
     * GlassOS: mirroring starts or ends. Returns whether the senders are streaming music from here on ([audioOnly]):
     * never as it starts, and as it ends only when the audio stream still up is music. Its own sound is not.
     */
    fun mirroring(running: Boolean): Boolean {
        mirrorRunning = running
        if (!running) mirrorSized = false
        return !running && musicStream
    }

    /** The track position, extrapolated from the last progress report while playing. */
    fun currentPositionMs(): Long {
        if (progressBaseTime == 0L || !playing) return positionMs
        val elapsed = clock() - progressBaseTime
        return (progressBaseMs + elapsed).coerceIn(0, durationMs.coerceAtLeast(0))
    }

    fun setPlaying(p: Boolean) {
        if (p) {
            // resume extrapolation from the current position
            progressBaseMs = positionMs
            progressBaseTime = clock()
        } else {
            // freeze the position
            positionMs = currentPositionMs()
            progressBaseTime = 0
        }
        playing = p
    }

    /** A RAOP progress report, in samples at 44.1 kHz; false when it was degenerate (pause/resume transitions). */
    fun progress(start: Long, curr: Long, end: Long): Boolean {
        val rate = 44100.0
        val posMs = ((curr - start) / rate * 1000).toLong().coerceAtLeast(0)
        val durMs = ((end - start) / rate * 1000).toLong().coerceAtLeast(0)
        if (durMs <= 0) return false
        positionMs = posMs
        durationMs = durMs
        progressBaseMs = posMs
        progressBaseTime = clock()
        playing = true
        return true
    }

    fun clearTrack() {
        track = TrackInfo()
        positionMs = 0
        durationMs = 0
        progressBaseTime = 0
    }

    /** The last sender left. */
    fun sendersGone() {
        connections = 0
        audioOnly = false
        musicStream = false
        clearTrack()
    }

    fun reset() {
        sendersGone()
        mirrorRunning = false
        mirrorSized = false
        videoWidth = 0
        videoHeight = 0
        pin = null
        playing = true
    }

    companion object {
        /** Twice 4K, the most any sender mirrors. */
        private const val MAX_SIDE = 8192

        /** GlassOS: a mirror stream's size in pixels from the unchecked floats it sends, or null when that is no size. */
        fun videoSize(w: Float, h: Float): Pair<Int, Int>? {
            val size = w.toInt() to h.toInt()
            return size.takeIf { it.first in 1..MAX_SIDE && it.second in 1..MAX_SIDE }
        }
    }
}
