/*
 * Adapted from jqssun/android-airplay-server v0.0.36 (a46cca0); modified by GlassOS Aerial, 2026-10-25
 * Original work by jqssun and contributors, licensed under the GNU GPL v3 (see THIRD_PARTY_NOTICES.md).
 */
package io.github.abhishekkaisar.glassos.airplay.render

import android.graphics.SurfaceTexture
import android.opengl.EGL14
import android.opengl.EGLSurface
import android.opengl.GLES11Ext
import android.opengl.GLES20
import android.opengl.Matrix
import android.os.Handler
import android.os.HandlerThread
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.FloatBuffer

// decodes into an app-owned SurfaceTexture that outlives display surface
// gl thread blits it to any surface attached, so fullscreen toggles re-point display without restarting codec
class VideoPipeline {

    private val lock = Object()
    private var thread: Thread? = null
    /** GlassOS: from [start] until [release], or until the gl thread gives up (GL did not start, or its context was lost). */
    @Volatile var running = false; private set

    private var egl: EglCore? = null
    private var window: EGLSurface = EGL14.EGL_NO_SURFACE
    private var winW = 0
    private var winH = 0

    private var oesTex = 0
    private var program = 0
    private var aPos = 0
    private var aTex = 0
    private var uTexMatrix = 0
    private val texMatrix = FloatArray(16)
    // GlassOS: volatile, forgetFrame clears it from another thread
    @Volatile private var hasFrame = false

    private var surfaceTexture: SurfaceTexture? = null
    var inputSurface: Surface? = null; private set

    // GlassOS: frames signalled and not consumed yet (under lock). Counted: with a flag, two that came before the gl
    // thread woke up were one, and the last frame before the picture goes still waited for the next one.
    private var framesPending = 0
    // GlassOS: takes the SurfaceTexture's callbacks, which came through the main thread; owned by the gl thread
    private var frameThread: HandlerThread? = null
    private var pendingDisplay: Surface? = null
    private var displayDirty = false
    // GlassOS: display changes asked for and applied by the gl thread (under lock), so a detach can wait for it
    private var displayRequests = 0
    private var displayApplied = 0
    @Volatile private var videoW = 0
    @Volatile private var videoH = 0
    // GlassOS: frames drawn on the receiver screen, and frames consumed with no screen (headless drain)
    @Volatile private var shownFrames = 0L
    @Volatile private var headlessFrames = 0L

    fun stats() = "shown=$shownFrames headless=$headlessFrames"

    fun resetStats() {
        shownFrames = 0
        headlessFrames = 0
    }

    // GlassOS: the pipeline outlives a session: a screen that opens for the next one must not get this one's last frame
    fun forgetFrame() {
        hasFrame = false
    }

    fun start() = synchronized(lock) {
        if (running) return@synchronized
        running = true
        // GlassOS: a screen attached before this start (or kept from the last one) is bound by the new GL thread
        displayDirty = pendingDisplay != null
        framesPending = 0
        thread = Thread({ _loop() }, "VideoPipeline").also {
            // GlassOS: no memory for a thread: the next start tries again
            try { it.start() } catch (e: Throwable) { running = false; throw e }
        }
        while (inputSurface == null && running) lock.wait()
    }

    fun setDisplaySurface(surface: Surface?) = synchronized(lock) {
        pendingDisplay = surface
        displayDirty = true
        displayRequests++
        lock.notifyAll()
    }

    // GlassOS: SurfaceHolder.surfaceDestroyed must not return while the gl thread still draws into the surface, so
    // this waits (up to timeoutMs) until the gl thread has let go of it
    fun detachDisplay(timeoutMs: Long) = synchronized(lock) {
        pendingDisplay = null
        displayDirty = true
        val req = ++displayRequests
        lock.notifyAll()
        val end = SystemClock.uptimeMillis() + timeoutMs
        while (running && displayApplied < req) {
            val left = end - SystemClock.uptimeMillis()
            if (left <= 0) {
                Log.w(TAG, "display not released in $timeoutMs ms")
                break
            }
            lock.wait(left)
        }
    }

    // GlassOS: under the lock, the gl thread may be releasing the SurfaceTexture
    fun setVideoSize(w: Int, h: Int) = synchronized(lock) {
        videoW = w
        videoH = h
        surfaceTexture?.setDefaultBufferSize(w, h)
        Unit
    }

    fun release() {
        synchronized(lock) {
            if (!running) return
            running = false
            lock.notifyAll()
        }
        thread?.join()
        thread = null
    }

    private fun _loop() {
        val input = try {
            egl = EglCore()
            _initGl()
            Surface(surfaceTexture)
        } catch (e: Throwable) {
            // GlassOS: Throwable, as a thread that cannot start is an OutOfMemoryError
            Log.e(TAG, "GL init failed", e)
            _releaseGl()
            synchronized(lock) { running = false; lock.notifyAll() }
            return
        }
        Matrix.setIdentityM(texMatrix, 0)
        synchronized(lock) {
            inputSurface = input
            lock.notifyAll()
        }
        var refused = 0
        while (true) {
            var newDisplay: Surface? = null
            var displayChanged = false
            var doFrame = false
            var request = 0
            synchronized(lock) {
                while (running && framesPending == 0 && !displayDirty) lock.wait()
                if (running && displayDirty) {
                    newDisplay = pendingDisplay
                    displayChanged = true
                    displayDirty = false
                    request = displayRequests
                }
                if (running && framesPending > 0) {
                    framesPending--
                    doFrame = true
                }
            }
            if (!running) break
            if (displayChanged) {
                _bindDisplay(newDisplay)
                synchronized(lock) {
                    displayApplied = request
                    lock.notifyAll()
                }
            }
            if (doFrame) try {
                _consumeAndDraw()
                refused = 0
            } catch (e: RuntimeException) {
                // GlassOS: updateTexImage refused the frame (a lost screen does not throw, its swap only fails). One
                // frame is no loss, and the screen stays; a lost GL context refuses them all, so this thread ends then
                // and VideoRenderer starts a new one with its next codec.
                Log.w(TAG, "frame not drawn", e)
                if (++refused == MAX_REFUSED) break
            }
        }
        _releaseGl()
        synchronized(lock) { running = false; lock.notifyAll() }
    }

    private fun _bindDisplay(surface: Surface?) {
        val egl = egl ?: return
        if (window != EGL14.EGL_NO_SURFACE) {
            egl.makeCurrent()
            egl.destroySurface(window)
            window = EGL14.EGL_NO_SURFACE
        }
        if (surface == null || !surface.isValid) return
        window = egl.windowSurface(surface)
        if (window == EGL14.EGL_NO_SURFACE) {
            Log.w(TAG, "eglCreateWindowSurface failed: ${EGL14.eglGetError()}")
            return
        }
        egl.makeCurrent(window)
        winW = egl.query(window, EGL14.EGL_WIDTH)
        winH = egl.query(window, EGL14.EGL_HEIGHT)
        // an idle source sends no new frames, so repaint last one or new surface stays black
        if (hasFrame) _render()
    }

    private fun _consumeAndDraw() {
        val st = surfaceTexture ?: return
        val egl = egl ?: return
        if (window == EGL14.EGL_NO_SURFACE) {
            // no display: keep consuming so decoder doesn't stall
            egl.makeCurrent()
            st.updateTexImage()
            // GlassOS: a screen attached later draws this frame, with its own matrix
            st.getTransformMatrix(texMatrix)
            hasFrame = true
            headlessFrames++
            return
        }
        egl.makeCurrent(window)
        st.updateTexImage()
        st.getTransformMatrix(texMatrix)
        hasFrame = true
        shownFrames++
        _render()
    }

    private fun _render() {
        GLES20.glViewport(0, 0, winW, winH)
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
        GLES20.glUseProgram(program)
        GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTex)
        GLES20.glUniformMatrix4fv(uTexMatrix, 1, false, texMatrix, 0)
        GLES20.glEnableVertexAttribArray(aPos)
        GLES20.glVertexAttribPointer(aPos, 2, GLES20.GL_FLOAT, false, 0, POS)
        GLES20.glEnableVertexAttribArray(aTex)
        GLES20.glVertexAttribPointer(aTex, 2, GLES20.GL_FLOAT, false, 0, TEX)
        GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
        GLES20.glDisableVertexAttribArray(aPos)
        GLES20.glDisableVertexAttribArray(aTex)
        egl?.swap(window)
    }

    private fun _initGl() {
        program = _buildProgram()
        aPos = GLES20.glGetAttribLocation(program, "aPos")
        aTex = GLES20.glGetAttribLocation(program, "aTex")
        uTexMatrix = GLES20.glGetUniformLocation(program, "uTexMatrix")
        val tex = IntArray(1)
        GLES20.glGenTextures(1, tex, 0)
        oesTex = tex[0]
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, oesTex)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)
        val frames = HandlerThread("VideoFrames", Process.THREAD_PRIORITY_DISPLAY).also { it.start() }
        frameThread = frames
        val st = SurfaceTexture(oesTex)
        synchronized(lock) {
            surfaceTexture = st
            if (videoW > 0 && videoH > 0) st.setDefaultBufferSize(videoW, videoH)
        }
        st.setOnFrameAvailableListener({
            synchronized(lock) { framesPending++; lock.notifyAll() }
        }, Handler(frames.looper))
    }

    private fun _buildProgram(): Int {
        val vs = _shader(GLES20.GL_VERTEX_SHADER, VERT)
        val fs = _shader(GLES20.GL_FRAGMENT_SHADER, FRAG)
        return GLES20.glCreateProgram().also {
            GLES20.glAttachShader(it, vs)
            GLES20.glAttachShader(it, fs)
            GLES20.glLinkProgram(it)
            GLES20.glDeleteShader(vs)
            GLES20.glDeleteShader(fs)
        }
    }

    private fun _shader(type: Int, src: String): Int {
        return GLES20.glCreateShader(type).also {
            GLES20.glShaderSource(it, src)
            GLES20.glCompileShader(it)
            val ok = IntArray(1)
            GLES20.glGetShaderiv(it, GLES20.GL_COMPILE_STATUS, ok, 0)
            if (ok[0] == 0) Log.e(TAG, "shader compile failed: ${GLES20.glGetShaderInfoLog(it)}")
        }
    }

    private fun _releaseGl() {
        // GlassOS: the callbacks end first (nothing here holds the lock they take), so none reaches the next start
        surfaceTexture?.setOnFrameAvailableListener(null)
        frameThread?.let { it.quit(); it.join() }
        frameThread = null
        hasFrame = false
        synchronized(lock) {
            surfaceTexture?.release()
            surfaceTexture = null
        }
        inputSurface?.release()
        inputSurface = null
        egl?.let {
            if (window != EGL14.EGL_NO_SURFACE) it.destroySurface(window)
            it.close()
        }
        egl = null
        window = EGL14.EGL_NO_SURFACE
    }

    companion object {
        private const val TAG = "VideoPipeline"
        /** GlassOS: frames refused in a row before the gl thread takes its context for lost. */
        private const val MAX_REFUSED = 10

        private val POS = _fb(floatArrayOf(-1f, -1f, 1f, -1f, -1f, 1f, 1f, 1f))
        private val TEX = _fb(floatArrayOf(0f, 0f, 1f, 0f, 0f, 1f, 1f, 1f))

        private fun _fb(a: FloatArray): FloatBuffer =
            ByteBuffer.allocateDirect(a.size * 4).order(ByteOrder.nativeOrder())
                .asFloatBuffer().apply { put(a); position(0) }

        private const val VERT =
            "attribute vec2 aPos;\n" +
            "attribute vec2 aTex;\n" +
            "uniform mat4 uTexMatrix;\n" +
            "varying vec2 vTex;\n" +
            "void main() {\n" +
            "  gl_Position = vec4(aPos, 0.0, 1.0);\n" +
            "  vTex = (uTexMatrix * vec4(aTex, 0.0, 1.0)).xy;\n" +
            "}\n"

        private const val FRAG =
            "#extension GL_OES_EGL_image_external : require\n" +
            "precision mediump float;\n" +
            "varying vec2 vTex;\n" +
            "uniform samplerExternalOES sTex;\n" +
            "void main() {\n" +
            "  gl_FragColor = texture2D(sTex, vTex);\n" +
            "}\n"
    }
}
