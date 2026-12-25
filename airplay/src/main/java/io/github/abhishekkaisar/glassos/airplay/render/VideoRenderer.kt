/*
 * Adapted from jqssun/android-airplay-server v0.0.36 (a46cca0); modified by GlassOS Aerial, 2026-10-25
 * Original work by jqssun and contributors, licensed under the GNU GPL v3 (see THIRD_PARTY_NOTICES.md).
 */
package io.github.abhishekkaisar.glassos.airplay.render

import android.content.Context
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import io.github.abhishekkaisar.glassos.airplay.render.DecoderSelector.Companion.videoCaps

class VideoRenderer(ctx: Context) {

    private val lock = Object()
    private val pipeline = VideoPipeline()
    val selector = DecoderSelector(ctx)
    private var avcDecoder: MediaCodecInfo? = null
    private var hevcDecoder: MediaCodecInfo? = null
    private var maxFps = 0
    private var codec: MediaCodec? = null
    /** GlassOS: takes [codec]'s output; there is one exactly while there is a codec. */
    private var drain: Drain? = null
    private var displaySurface: Surface? = null
    private var currentH265 = false
    private var videoWidth = 0
    private var videoHeight = 0
    private var firstFrameQueued = false
    // GlassOS: frames are taken only between startSession and stopSession or release, so a late caller (the debug
    // MP4 feed racing a stop) cannot start a codec and pipeline thread again after release.
    private var accepting = false
    private var firstFrameDecoded = false

    // stats
    @Volatile var fps = 0; private set
    @Volatile var bitrateBps = 0L; private set
    @Volatile var frameCount = 0L; private set
    @Volatile var codecName = ""; private set
    @Volatile var droppedFrames = 0L; private set
    /** GlassOS: decoded frames released to the pipeline this session (it draws them, or drains them headless). */
    @Volatile var decodedFrames = 0L; private set
    @Volatile var framePacingJitterUs = 0L; private set

    var enforceSdr = true
    var keyAllowFrameDrop = true
    var scheduledOutputBufferRelease = true
    var benchmarkLog = false
    var benchmarkLogCallback: ((String) -> Unit)? = null
    private var _framesThisSec = 0
    private var _bytesThisSec = 0L
    private var _lastStatReset = 0L
    private val _frameIntervalsNs = LongArray(120)
    private var _frameIntervalIdx = 0
    private var _frameIntervalCount = 0
    private var _lastOutputFrameNs = 0L
    // anchors that map decoder PTS (us) to System.nanoTime() for scheduled rendering
    private var _ptsBaseUs = Long.MIN_VALUE
    private var _wallBaseNs = 0L

    fun setResolution(w: Int, h: Int) = synchronized(lock) {
        if (w == videoWidth && h == videoHeight) return@synchronized
        videoWidth = w
        videoHeight = h
        pipeline.setVideoSize(w, h)
        stopCodec()
    }

    // doesn't restart codec; decoder renders into pipeline's own persistent surface
    fun setSurface(surface: Surface) = synchronized(lock) {
        displaySurface = surface
        pipeline.setDisplaySurface(surface)
    }

    // GlassOS: returns once the pipeline no longer draws into it (surfaceDestroyed's contract)
    fun clearSurface(surface: Surface) = synchronized(lock) {
        if (displaySurface !== surface) return@synchronized
        displaySurface = null
        pipeline.detachDisplay(DETACH_WAIT_MS)
    }

    fun selectDecoders(w: Int, h: Int, fps: Int, h265: Boolean?): Boolean = synchronized(lock) {
        avcDecoder = selector.avc()
        hevcDecoder = if (h265 != false) selector.hevc(avcDecoder, w, h, fps, force = h265 == true) else null
        maxFps = fps
        Log.i(TAG, "decoders: avc=${avcDecoder?.name} hevc=${hevcDecoder?.name}")
        hevcDecoder != null
    }

    // unknown limits default to 1080p
    fun maxResolution(): Pair<Int, Int> =
        listOfNotNull(avcDecoder?.let { it to DecoderSelector.AVC }, hevcDecoder?.let { it to DecoderSelector.HEVC })
            .map { (info, mime) ->
                runCatching { info.videoCaps(mime).let { it.supportedWidths.upper to it.supportedHeights.upper } }
                    .getOrDefault(1920 to 1080)
            }
            .reduceOrNull { (w1, h1), (w2, h2) -> minOf(w1, w2) to minOf(h1, h2) } ?: (1920 to 1080)

    // codec per mirror session; pipeline persists across sessions
    fun startSession() = synchronized(lock) {
        _resetStats()
        pipeline.forgetFrame()
        accepting = true
    }

    fun stopSession() = synchronized(lock) {
        accepting = false
        stopCodec()
    }

    /** GlassOS: this session's counters, for the debug feed's log and the benchmark line. */
    fun stats(): String = "fed=$frameCount decoded=$decodedFrames dropped=$droppedFrames ${pipeline.stats()}"

    private fun _resetStats() {
        fps = 0; bitrateBps = 0; frameCount = 0; codecName = ""
        droppedFrames = 0; framePacingJitterUs = 0; decodedFrames = 0
        _framesThisSec = 0; _bytesThisSec = 0
        pipeline.resetStats()
    }

    private fun _updateStats(size: Int) {
        val now = System.currentTimeMillis()
        if (now - _lastStatReset >= 1000) {
            fps = _framesThisSec
            bitrateBps = _bytesThisSec * 8
            framePacingJitterUs = _computeFramePacingJitterUs()
            _framesThisSec = 0
            _bytesThisSec = 0
            _lastStatReset = now
            if (benchmarkLog) _emitBenchmarkLine()
        }
        _framesThisSec++
        _bytesThisSec += size
        frameCount++
    }

    private fun _emitBenchmarkLine() {
        val msg = "fps=$fps bitrate=${bitrateBps / 1000}kbps " +
            "jitter=${framePacingJitterUs}us frames=$frameCount decoded=$decodedFrames " +
            "dropped=$droppedFrames codec=$codecName ${pipeline.stats()} " +
            "res=${videoWidth}x${videoHeight}"
        Log.i(BENCH_TAG, msg)
        benchmarkLogCallback?.invoke(msg)
    }

    fun feedFrame(data: ByteArray, ntpTimeNs: Long, isH265: Boolean) {
        synchronized(lock) {
            if (!accepting) return
            _updateStats(data.size)
            if (videoWidth == 0 || videoHeight == 0) return

            drain?.error?.let {
                Log.w(TAG, "Codec error, resetting", it)
                stopCodec()
            }
            if (codec != null && !pipeline.running) {
                Log.w(TAG, "Video pipeline gone, resetting")
                stopCodec()
            }
            if (codec == null || isH265 != currentH265) {
                // a stale reference frame decodes to corruption, so wait for a keyframe to (re)start
                if (!_isKeyframe(data, isH265)) {
                    if (codec != null) stopCodec()
                    return
                }
                stopCodec()
            }

            try {
                if (codec == null) startCodec(isH265)
                _feedToCodec(data, ntpTimeNs)
            } catch (e: Exception) {
                Log.w(TAG, "Codec error, resetting", e)
                stopCodec()
            }
        }
    }

    private fun _feedToCodec(data: ByteArray, ntpTimeNs: Long) {
        val c = codec ?: return
        // dropping a frame desyncs decoder until the next keyframe, but source would only send one on (re)connect
        val retries = if (firstFrameQueued) FEED_RETRIES else FIRST_FEED_RETRIES
        repeat(retries) {
            val idx = c.dequeueInputBuffer(FEED_WAIT_US)
            if (idx >= 0) {
                val buf = c.getInputBuffer(idx) ?: return
                buf.clear()
                buf.put(data)
                c.queueInputBuffer(idx, 0, data.size, ntpTimeNs / 1000, 0)
                firstFrameQueued = true
                return
            }
        }
        droppedFrames++
        Log.w(TAG, "Decoder input queue full; dropping frame. drops=$droppedFrames")
    }

    private fun _isKeyframe(data: ByteArray, isH265: Boolean): Boolean {
        if (data.size < 5) return false
        var i = 0
        while (i <= data.size - 5) {
            if (data[i] == 0.toByte() && data[i + 1] == 0.toByte() &&
                data[i + 2] == 0.toByte() && data[i + 3] == 1.toByte()) {
                val key = if (isH265) {
                    val type = (data[i + 4].toInt() shr 1) and 0x3F
                    type == 19 || type == 20 || type == 21 || type == 32 || type == 33
                } else {
                    val type = data[i + 4].toInt() and 0x1F
                    type == 5 || type == 7
                }
                if (key) return true
            }
            i++
        }
        return false
    }

    private fun startCodec(h265: Boolean) {
        pipeline.start()
        pipeline.setVideoSize(videoWidth, videoHeight)
        val s = pipeline.inputSurface ?: return
        currentH265 = h265
        val mime = if (h265) DecoderSelector.HEVC else DecoderSelector.AVC
        val info = (if (h265) hevcDecoder else avcDecoder) ?: error("no decoder selected for $mime")

        firstFrameQueued = false
        firstFrameDecoded = false
        try {
            _startWithLadder(info, mime, s, h265)
        } catch (e: Exception) {
            // strict hw decoders reject configs beyond their real limits
            val sw = selector.software(mime, videoWidth, videoHeight) ?: throw e
            Log.w(TAG, "Hardware decoder failed, trying software fallback", e)
            _startWithLadder(sw, mime, s, h265)
        }
        Log.i(TAG, "Video codec started: $mime ${videoWidth}x${videoHeight} ($codecName)")
    }

    private fun _startWithLadder(info: MediaCodecInfo, mime: String, s: Surface, h265: Boolean) {
        var tryNum = 0
        while (true) {
            val format = _format(mime, info)
            val more = selector.lowLatencyOptions(format, info, mime, tryNum)
            try {
                _startDecoder(MediaCodec.createByCodecName(info.name), format, s, h265)
                return
            } catch (e: Exception) {
                if (!more) throw e
                Log.w(TAG, "configure try $tryNum failed: $format", e)
                tryNum++
            }
        }
    }

    private fun _format(mime: String, info: MediaCodecInfo) = MediaFormat.createVideoFormat(mime, videoWidth, videoHeight).apply {
        setInteger(MediaFormat.KEY_FRAME_RATE, maxFps)
        if (selector.adaptive(info, mime)) {
            setInteger(MediaFormat.KEY_MAX_WIDTH, videoWidth)
            setInteger(MediaFormat.KEY_MAX_HEIGHT, videoHeight)
        }
        setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, maxOf(videoWidth * videoHeight * 3 / 4, 1024 * 1024))
        // GlassOS: the colour keys are API 24 (ignored before)
        if (enforceSdr && android.os.Build.VERSION.SDK_INT >= 24) {
            setInteger(MediaFormat.KEY_COLOR_STANDARD, MediaFormat.COLOR_STANDARD_BT709)
            setInteger(MediaFormat.KEY_COLOR_RANGE, MediaFormat.COLOR_RANGE_LIMITED)
            setInteger(MediaFormat.KEY_COLOR_TRANSFER, MediaFormat.COLOR_TRANSFER_SDR_VIDEO)
        }
        if (android.os.Build.VERSION.SDK_INT >= 29) {
            // GlassOS: MediaFormat.KEY_ALLOW_FRAME_DROP is published at API 31; decoders read the key from API 29
            setInteger("allow-frame-drop", if (keyAllowFrameDrop) 1 else 0)
        }
    }

    private fun _startDecoder(c: MediaCodec, format: MediaFormat, surface: Surface, h265: Boolean) {
        val d = Drain(c)
        try {
            c.configure(format, surface, null, 0)
            c.start()
            codecName = (if (h265) "H.265" else "H.264") + " (${c.name})"
            d.start()
        } catch (e: Throwable) {
            // GlassOS: Throwable, as a thread that cannot start is an OutOfMemoryError
            try { c.release() } catch (_: Exception) {}
            throw e
        }
        codec = c
        drain = d
    }

    private fun stopCodec() {
        // GlassOS: before the codec stops, and before its counters below start over
        drain?.finish()
        drain = null
        _frameIntervalIdx = 0
        _frameIntervalCount = 0
        _lastOutputFrameNs = 0L
        _ptsBaseUs = Long.MIN_VALUE
        _wallBaseNs = 0L
        codec?.let {
            // GlassOS: a codec in error throws from stop, and still holds its decoder until release
            try { it.stop() } catch (e: Exception) { Log.w(TAG, "codec stop failed", e) }
            try { it.release() } catch (e: Exception) { Log.w(TAG, "codec release failed", e) }
            // GlassOS: so a log shows the mirror's decoder gone before the scenery's opens
            Log.i(TAG, "Video codec released ($codecName)")
        }
        codec = null
    }

    /**
     * GlassOS: takes the frames of codec [c] as soon as they are decoded. jqssun drained the output while feeding the
     * next frame, so the last one before the picture went still stayed in the decoder. No other thread calls
     * dequeueOutputBuffer or releaseOutputBuffer. It must never take [lock]: stopCodec holds that while it waits for
     * this thread. An error only sets [error]; feedFrame, which owns the codec, resets it.
     */
    private inner class Drain(private val c: MediaCodec) : Thread("VideoDrain") {
        @Volatile var error: Exception? = null; private set
        @Volatile private var finishing = false

        override fun run() {
            Process.setThreadPriority(Process.THREAD_PRIORITY_DISPLAY)
            val info = MediaCodec.BufferInfo()
            try {
                while (!finishing) {
                    val idx = c.dequeueOutputBuffer(info, DRAIN_WAIT_US)
                    // negative: nothing yet, or only a new output format
                    if (idx >= 0) _releaseOutput(c, idx, info.presentationTimeUs)
                }
            } catch (e: Exception) {
                error = e
            }
        }

        /** Returns once the thread has ended (at most [DRAIN_WAIT_US] and one frame), so the codec can be stopped. */
        fun finish() {
            finishing = true
            // An interrupt (the debug feed's end) must not leave the thread behind on a released codec.
            var interrupted = false
            val end = SystemClock.uptimeMillis() + DRAIN_JOIN_MS
            while (isAlive) {
                val left = end - SystemClock.uptimeMillis()
                if (left <= 0) {
                    // Stuck in the media service: stopping the codec is what gets it out, with an exception it catches.
                    Log.w(TAG, "drain thread still busy after $DRAIN_JOIN_MS ms")
                    break
                }
                try { join(left) } catch (_: InterruptedException) { interrupted = true }
            }
            if (interrupted) currentThread().interrupt()
        }
    }

    // drain thread
    private fun _releaseOutput(c: MediaCodec, idx: Int, ptsUs: Long) {
        _recordOutputFrameTime()
        decodedFrames++
        if (!firstFrameDecoded) {
            firstFrameDecoded = true
            Log.i(TAG, "first frame decoded ($codecName)")
        }
        if (scheduledOutputBufferRelease) {
            // schedule frame at VSYNC matching its NTP presentation time
            if (_ptsBaseUs == Long.MIN_VALUE) {
                _ptsBaseUs = ptsUs
                _wallBaseNs = System.nanoTime()
            }
            c.releaseOutputBuffer(idx, _wallBaseNs + (ptsUs - _ptsBaseUs) * 1000L)
        } else {
            c.releaseOutputBuffer(idx, true)
        }
    }

    fun release() = synchronized(lock) {
        accepting = false
        stopCodec()
        pipeline.release()
        _resetStats()
    }

    // GlassOS: the drain thread records, the feeding thread computes; this monitor guards only the intervals
    private fun _recordOutputFrameTime() = synchronized(_frameIntervalsNs) {
        val now = System.nanoTime()
        if (_lastOutputFrameNs > 0) {
            _frameIntervalsNs[_frameIntervalIdx % _frameIntervalsNs.size] = now - _lastOutputFrameNs
            _frameIntervalIdx++
            _frameIntervalCount++
        }
        _lastOutputFrameNs = now
    }

    private fun _computeFramePacingJitterUs(): Long = synchronized(_frameIntervalsNs) {
        val count = _frameIntervalCount.coerceAtMost(_frameIntervalsNs.size)
        if (count < 2) return 0

        var sum = 0.0
        var sumSq = 0.0
        for (i in 0 until count) {
            val interval = _frameIntervalsNs[i].toDouble()
            sum += interval
            sumSq += interval * interval
        }
        val mean = sum / count
        val variance = (sumSq / count) - (mean * mean)
        return (kotlin.math.sqrt(variance.coerceAtLeast(0.0)) / 1000.0).toLong()
    }

    companion object {
        private const val TAG = "VideoRenderer"
        private const val BENCH_TAG = "BENCHMARK"
        private const val FEED_WAIT_US = 20_000L
        private const val FEED_RETRIES = 10
        private const val FIRST_FEED_RETRIES = 50
        private const val DETACH_WAIT_MS = 500L
        private const val DRAIN_WAIT_US = 20_000L
        private const val DRAIN_JOIN_MS = 2_000L
    }
}
