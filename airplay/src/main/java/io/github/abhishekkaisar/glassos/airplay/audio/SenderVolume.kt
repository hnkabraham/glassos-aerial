/*
 * Adapted from jqssun/android-airplay-server v0.0.36 (a46cca0); modified by GlassOS Aerial, 2026-10-25
 * Original work by jqssun and contributors, licensed under the GNU GPL v3 (see THIRD_PARTY_NOTICES.md).
 */
package io.github.abhishekkaisar.glassos.airplay.audio

import kotlin.math.pow

// Pure (no android.* imports), unit tested on the JVM. GlassOS: was in AirPlayService's companion.

/** The sender's volume, in dB (-30..0, -144 = mute), as a slider position 0..1 and as a gain. */
object SenderVolume {
    // airplay volume is linear in dB along sender slider
    // GlassOS: null for "volume: nan", which the native side reads as a number: rounding it to a volume step throws
    fun dbToFrac(db: Float): Float? = when {
        db.isNaN() -> null
        db <= -144f -> 0f
        else -> ((db + 30f) / 30f).coerceIn(0f, 1f)
    }

    fun fracToDb(frac: Float) = if (frac <= 0f) -144f else -30f + 30f * frac

    fun gain(frac: Float) = if (frac <= 0f) 0f else 10f.pow(fracToDb(frac) / 20f)
}
