package io.github.abhishekkaisar.glassos.airplay.audio

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.util.Log

/**
 * Decodes a track's cover. The bytes come from the network and a small file can claim a huge picture, so its size is
 * read first and it is decoded no larger than about [MAX_SIDE] pixels a side.
 */
object CoverArt {
    /** Plenty for the receiver screen (150 dp) and Now Playing. */
    const val MAX_SIDE = 1024
    /** Larger pictures are refused: some formats need the whole picture in memory even to decode it small. */
    const val MAX_SOURCE_SIDE = 8192
    const val MAX_SOURCE_PIXELS = 4096L * 4096L

    /** The cover in [data], or null when it is no picture, too large or there is no memory for it. Never throws. */
    fun decode(data: ByteArray): Bitmap? = try {
        val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(data, 0, data.size, o)
        val sample = sampleSize(o.outWidth, o.outHeight)
        if (sample == 0) {
            Log.w(TAG, "cover not shown: ${data.size} bytes, ${o.outWidth}x${o.outHeight}")
            null
        } else {
            o.inJustDecodeBounds = false
            o.inSampleSize = sample
            BitmapFactory.decodeByteArray(data, 0, data.size, o)
        }
    } catch (t: Throwable) {
        // OutOfMemoryError included: music without its cover goes on.
        Log.w(TAG, "cover not decoded: ${data.size} bytes", t)
        null
    }

    /** How many times smaller to decode a [w] x [h] picture (a power of two, as BitmapFactory wants), or 0 to refuse it. */
    fun sampleSize(w: Int, h: Int): Int {
        if (w !in 1..MAX_SOURCE_SIDE || h !in 1..MAX_SOURCE_SIDE || w.toLong() * h > MAX_SOURCE_PIXELS) return 0
        var s = 1
        while (maxOf(w, h) / s > MAX_SIDE) s *= 2
        return s
    }

    private const val TAG = "CoverArt"
}
