package io.github.abhishekkaisar.glassos

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicLong

class UsagePollTest {
    private val now = 1_800_000_000_000L
    private val poll = 120L

    @Test fun aSteadyClockChangesNothing() {
        assertEquals(now - 5, UsagePoll.newAfter(now - 5, now, poll))
        assertEquals(now, UsagePoll.newAfter(now, now, poll))
        // An event written while the last poll ran can be a little ahead.
        assertEquals(now + UsagePoll.AHEAD_MS, UsagePoll.newAfter(now + UsagePoll.AHEAD_MS, now, poll))
    }

    @Test fun lookingBackAfterABootStays() {
        assertEquals(now - 120_000, UsagePoll.newAfter(now - 120_000, now, poll))
        assertEquals(now - 86_400_000, UsagePoll.newAfter(now - 86_400_000, now, poll))
    }

    @Test fun afterTheClockWentBackOnlyTheLastPollIsNew() {
        val last = now + 3_600_000
        val from = UsagePoll.newAfter(last, now, poll)
        assertEquals(now - poll, from)
        assertTrue("an app opened since the last poll is seen", now - 20 > from)
        assertFalse("what was seen before is not", now - 5_000 > from)
        // The next polls carry on from there.
        assertEquals(from, UsagePoll.newAfter(from, now + poll, poll))
    }

    @Test fun aTimeFromBeforeTheClockWentBackIsPulledToWhereNewEventsBegin() {
        val mark = AtomicLong(now + 3_600_000)
        UsagePoll.pullBack(mark, mark.get(), now, now - poll)
        assertEquals(now - poll, mark.get())
        UsagePoll.pullBack(mark, mark.get(), now + poll, now)
        assertEquals("once", now - poll, mark.get())
    }

    @Test fun aTimeSetWhileThePollReadsTheClockStays() {
        val mark = AtomicLong(now - 5_000)
        val seen = mark.get()
        mark.set(now + 2)
        UsagePoll.pullBack(mark, seen, now, now - poll)
        assertEquals(now + 2, mark.get())
        // Set after the clock went back, before this poll noted it.
        val old = AtomicLong(now + 3_600_000)
        val noted = old.get()
        old.set(now - 1)
        UsagePoll.pullBack(old, noted, now, now - poll)
        assertEquals(now - 1, old.get())
    }

    @Test fun noTimeStaysNone() {
        val mark = AtomicLong(Long.MAX_VALUE)
        UsagePoll.pullBack(mark, mark.get(), now, now - poll)
        assertEquals(Long.MAX_VALUE, mark.get())
    }

    @Test fun aSlowPollLooksBackAsFar() {
        assertEquals(now - 2000, UsagePoll.newAfter(now + 60_000, now, 2000))
    }
}
