package io.github.abhishekkaisar.glassos

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class FailedTriesTest {
    private val min = 60_000L
    private var now = 5_000L
    private val failed = FailedTries(min, 10 * min) { now }

    @Test fun aFailedClipIsSkippedAtOnceAndTriedAgainAfterAMinute() {
        failed.add("a")
        assertTrue(failed.isWaiting("a"))
        assertEquals(setOf("a"), failed.waiting())
        assertEquals(min, failed.nextMs())
        now += min - 1
        assertTrue(failed.isWaiting("a"))
        now += 1
        assertFalse(failed.isWaiting("a"))
        assertEquals(emptySet<String>(), failed.waiting())
        assertNull(failed.nextMs())
    }

    @Test fun waitsDoubleUpToTenMinutes() {
        for (wait in listOf(1, 2, 4, 8, 10, 10, 10)) {
            failed.add("a")
            assertEquals(wait * min, failed.nextMs())
            now += wait * min
            assertFalse(failed.isWaiting("a"))
        }
    }

    @Test fun manyFailuresNeverOverflow() {
        repeat(200) { failed.add("a") }
        assertEquals(10 * min, failed.nextMs())
    }

    @Test fun playingClearsTheRecord() {
        failed.add("a"); now += min
        failed.add("a"); now += 2 * min
        failed.worked("a")
        failed.add("a")
        assertEquals("the next failure counts as the first", min, failed.nextMs())
    }

    @Test fun aChosenChangedOrRemovedClipIsFreeAtOnce() {
        failed.add("a"); failed.add("b"); failed.add("c")
        failed.forget(setOf("a", "c", "never failed"))
        assertEquals(setOf("b"), failed.waiting())
        failed.clear()
        assertEquals(emptySet<String>(), failed.waiting())
    }

    @Test fun oneBrokenClipDoesNotHoldBackTheOthers() {
        failed.add("bad"); failed.worked("good")
        now += min
        failed.add("other"); failed.worked("good")
        failed.add("bad")
        failed.worked("good")
        now += min
        assertEquals("only its own wait counts", setOf("bad"), failed.waiting())
    }

    @Test fun aSecondFailureWithNothingPlayingInBetweenHoldsEveryFailedClipBack() {
        failed.add("a"); failed.add("b"); failed.add("c")
        now += min
        assertEquals(emptySet<String>(), failed.waiting())
        failed.add("a")
        assertEquals(setOf("a", "b", "c"), failed.waiting())
        assertFalse("a clip that never failed is not held", failed.isWaiting("d"))
        now += min
        assertEquals(setOf("a"), failed.waiting())
        failed.add("b")
        failed.worked("c")
        assertEquals("playing again ends the hold", setOf("a", "b"), failed.waiting())
    }

    /** What the player does with its policy: skip on a failure, filter again when a wait ends. Returns when each try was. */
    private fun play(library: List<String>, untilMs: Long, works: (String) -> Boolean): Pair<List<Long>, String?> {
        val playlist = ScenePlaylist().apply { setLibrary(library) }
        val tries = ArrayList<Long>()
        while (now < untilMs) {
            val r = SceneFilter.eligible(library, emptySet(), emptySet(), false, failed.waiting())
            if (r.eligible.isEmpty()) {
                assertEquals(SceneFilter.Reason.ALL_FAILED, r.reason)
                playlist.setEligible(r.eligible)
                now += failed.nextMs()!!
                continue
            }
            if (!playlist.setEligible(r.eligible)) playlist.next()
            val clip = playlist.current!!
            tries.add(now)
            now += 100
            if (works(clip)) { failed.worked(clip); return tries to clip }
            failed.add(clip)
        }
        return tries to null
    }

    @Test fun withEveryClipFailingTriesDoNotComeInBursts() {
        val library = (1..98).map { "%02d.mp4".format(it) }
        val start = now
        val (tries, playing) = play(library, untilMs = start + 60 * min) { false }
        assertNull(playing)
        // Each clip once at first, as each may be fine; after that about one a minute.
        val first = tries.take(98)
        assertTrue(first.last() - start < 10_000)
        assertTrue("${tries.size}", tries.size in 98 + 50..98 + 60)
        for ((a, b) in tries.drop(98).zipWithNext()) assertTrue("${b - a}", b - a >= min)
    }

    @Test fun aLoneClipBacksOffToTenMinutes() {
        val start = now
        val (tries, _) = play(listOf("a.mp4"), untilMs = start + 60 * min) { false }
        assertEquals(listOf(1L, 2L, 4L, 8L, 10L, 10L), tries.zipWithNext { a, b -> (b - a) / min }.take(6))
    }

    @Test fun sceneryComesBackOnItsOwnOnceClipsPlayAgain() {
        val start = now
        val (tries, playing) = play(listOf("a.mp4", "b.mp4", "c.mp4"), untilMs = start + 60 * min) { now - start > 90_000 }
        assertTrue(playing != null)
        assertTrue("within a minute or so of the decoder coming back", tries.last() - start < 90_000 + min)
        assertTrue(failed.isWaiting(playing!!).not())
    }

    @Test fun nextPassesByWhatIsSkippedInEitherDirection() {
        val skip = setOf(1, 2)
        assertEquals(3, FailedTries.next(0, 1, 5) { it in skip })
        assertEquals(0, FailedTries.next(3, -1, 5) { it in skip })
        assertEquals(4, FailedTries.next(0, -1, 5) { it in skip })
        assertEquals(0, FailedTries.next(4, 1, 5) { it in skip })
    }

    @Test fun nextIsNullWhenEveryOtherIsSkippedOrThereIsNoOther() {
        assertNull(FailedTries.next(0, 1, 3) { it != 0 })
        assertNull(FailedTries.next(0, 1, 1) { false })
        assertNull(FailedTries.next(0, 1, 0) { false })
        // A place left over from a longer list is brought into this one.
        assertEquals(2, FailedTries.next(7, 1, 3) { false })
    }
}
