package io.github.abhishekkaisar.glassos

import android.content.ComponentCallbacks2
import android.content.Context
import android.content.res.Configuration

/**
 * Gives memory back while Glass is out of sight or the TV runs short: the launcher stays in memory behind video apps on
 * sticks with little of it. Lets go only of what is made again when it is next needed (the slides around the one shown,
 * Live glass's buffers, the glows), never of what a view, [Backdrop] or a crossfade shows, so the home is drawn at once
 * on coming back. Main thread.
 */
object MemoryTrim : ComponentCallbacks2 {
    private var registered = false

    /** Follows Android's memory warnings from now on (once per process, from each home). */
    fun register(ctx: Context) {
        if (registered) return
        registered = true
        ctx.applicationContext.registerComponentCallbacks(this)
    }

    override fun onTrimMemory(level: Int) {
        // Below this the TV is only starting to run low.
        if (level < ComponentCallbacks2.TRIM_MEMORY_RUNNING_LOW) return
        trim(hidden = level >= ComponentCallbacks2.TRIM_MEMORY_UI_HIDDEN)
    }

    override fun onLowMemory() = trim(hidden = false)

    override fun onConfigurationChanged(newConfig: Configuration) { }

    /**
     * [hidden]: no home is on screen. Android may not say so to a process with a foreground service (the watcher, the
     * app lock), so MainActivity and the overlay call this as they go.
     */
    fun trim(hidden: Boolean) {
        HeroView.trimAll()
        for (s in listOfNotNull(HomeShare.main, HomeOverlay.screen).distinct()) s.trimMemory()
        // On screen these would only be made again for the next frame.
        if (hidden) GlowCache.clear()
    }
}
