package io.github.abhishekkaisar.glassos

import org.junit.Assert.assertEquals
import org.junit.Assert.assertSame
import org.junit.Test

class CachesTest {
    @Test fun recentMapKeepsTheEntriesUsedLast() {
        val m = RecentMap<String, Int>(3)
        for ((i, k) in listOf("a", "b", "c").withIndex()) m[k] = i
        // Drawn again: a is newer than b now.
        assertEquals(0, m.getOrPut("a") { 9 })
        m["d"] = 3
        assertEquals(setOf("a", "c", "d"), m.keys.toSet())
    }

    @Test fun recentMapNeverGrowsPastItsLimit() {
        val m = RecentMap<Int, Int>(64)
        for (i in 0 until 1000) { m.getOrPut(i) { i }; assertEquals(minOf(i + 1, 64), m.size) }
    }

    @Test fun latestMapKeepsOneValuePerId() {
        val m = LatestMap<Any>()
        val first = m.get("folder:1", "v1") { Any() }
        assertSame(first, m.get("folder:1", "v1") { error("made twice") })
        val second = m.get("folder:1", "v2") { Any() }
        assertSame(second, m.get("folder:1", "v2") { error("made twice") })
        assertEquals(1, m.size)
    }

    @Test fun latestMapLetsGoOfIdsThatAreGone() {
        val m = LatestMap<Any>()
        for (id in listOf("folder:1", "folder:2", "folder:3")) m.get(id, "v") { Any() }
        m.keep(setOf("folder:2", "folder:9"))
        assertEquals(1, m.size)
        m.get("folder:2", "v") { error("made twice") }
    }
}
