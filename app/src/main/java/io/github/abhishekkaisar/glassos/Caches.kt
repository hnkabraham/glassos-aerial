package io.github.abhishekkaisar.glassos

// Pure (no android.* imports), unit tested on the JVM. Neither recycles what it lets go: a tile or a frame being drawn
// may still use it.

/** Holds the [max] entries used last. */
class RecentMap<K, V>(private val max: Int) : LinkedHashMap<K, V>(16, 0.75f, true) {
    override fun removeEldestEntry(eldest: MutableMap.MutableEntry<K, V>?): Boolean = size > max
}

/** One value per id, made again when its version changes; the one before is let go. */
class LatestMap<V> {
    private val items = HashMap<String, Pair<String, V>>()
    val size: Int get() = items.size

    fun get(id: String, version: String, make: () -> V): V {
        items[id]?.let { (v, value) -> if (v == version) return value }
        return make().also { items[id] = version to it }
    }

    /** Lets go of every id not in [ids]. */
    fun keep(ids: Set<String>) { items.keys.retainAll(ids) }
}
