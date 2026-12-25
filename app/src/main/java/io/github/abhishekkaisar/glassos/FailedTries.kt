package io.github.abhishekkaisar.glassos

// Pure (no android.* imports), unit tested on the JVM.

/**
 * Clips that would not play and Top Shelf slides that would not load. Each is left out until its wait ends, then may be
 * tried again: [firstMs] after the first failure, twice as long after each one that follows, [maxMs] at most, until it
 * works. When a second try fails too and nothing has worked in between, the decoder or the memory is short rather than
 * that one item broken: then every failed item waits [firstMs] more, so they are tried one at a time and not in a burst.
 * [clock] gives monotonic ms.
 */
class FailedTries(private val firstMs: Long, private val maxMs: Long, private val clock: () -> Long) {
    private class Tries { var count = 0; var until = 0L }
    private val items = HashMap<String, Tries>()
    /** Something worked since the last failure. */
    private var anyWorked = true
    private var allUntil = 0L

    fun add(id: String) {
        val now = clock()
        val t = items.getOrPut(id) { Tries() }
        t.until = now + (0 until t.count).fold(firstMs) { ms, _ -> minOf(ms * 2, maxMs) }
        t.count++
        if (t.count > 1 && !anyWorked) allUntil = now + firstMs
        anyWorked = false
    }

    fun worked(id: String) {
        items.remove(id)
        anyWorked = true
        allUntil = 0
    }

    /** These may be tried at once, as if they had never failed (chosen by hand, changed or gone). */
    fun forget(ids: Collection<String>) { items.keys.removeAll(ids.toSet()) }

    fun clear() { items.clear(); anyWorked = true; allUntil = 0 }

    private fun left(t: Tries, now: Long) = maxOf(t.until, allUntil) - now

    fun isWaiting(id: String): Boolean = items[id]?.let { left(it, clock()) > 0 } == true

    /** Everything left out now. */
    fun waiting(): Set<String> {
        if (items.isEmpty()) return emptySet()
        val now = clock()
        return items.filterValues { left(it, now) > 0 }.keys.toSet()
    }

    /** Ms until the next wait ends; null while nothing waits. */
    fun nextMs(): Long? {
        val now = clock()
        return items.values.map { left(it, now) }.filter { it > 0 }.minOrNull()
    }

    companion object {
        /**
         * The place after [from] in a ring of [size], in direction [dir] (1 or -1), that [skip] lets through; null when
         * it turns every other one down.
         */
        inline fun next(from: Int, dir: Int, size: Int, skip: (Int) -> Boolean): Int? {
            for (n in 1 until size) {
                val i = ((from + dir * n) % size + size) % size
                if (!skip(i)) return i
            }
            return null
        }
    }
}
