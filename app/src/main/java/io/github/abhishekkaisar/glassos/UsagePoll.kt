package io.github.abhishekkaisar.glassos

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
}
