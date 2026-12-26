package io.github.abhishekkaisar.glassos

import java.util.concurrent.atomic.AtomicLong

/** What [HomeWatcher] and [AppLockGuard] share in polling usage events. Pure, unit tested on the JVM. */
object UsagePoll {
    /** How far past now a poll asks for events: one can be written while the poll runs. */
    const val AHEAD_MS = 1000L

    /**
     * The time after which events are new. That is the [last] event seen, unless the wall clock went back past it (the
     * network time arrived): every event would then count as seen until the clock caught up, so it is one poll
     * ([pollMs]) before [now]. Android moves the events it holds with the clock, so older ones stay older than that.
     */
    fun newAfter(last: Long, now: Long, pollMs: Long): Long = if (last > now + AHEAD_MS) now - pollMs else last

    /**
     * Pulls [mark], a time that events are compared with, back to [from] (what [newAfter] gave) when the wall clock
     * went back past it: [seen] is what it held before the clock read [now]. Any event counts as later than it then,
     * rather than none until the clock catches up. One that another thread has set meanwhile stays.
     */
    fun pullBack(mark: AtomicLong, seen: Long, now: Long, from: Long) {
        if (isAhead(seen, now)) mark.compareAndSet(seen, minOf(seen, from))
    }

    /** Whether a time noted before the clock read [now] is later than that. Long.MAX_VALUE stands for no time. */
    fun isAhead(seen: Long, now: Long): Boolean = seen > now && seen != Long.MAX_VALUE
}
