"""Unit tests — the MCP module-level caches are LRU-bounded.

An MCP server is a long-lived process; the caches used to be bare dicts,
so a host touching many instance dirs accumulated loaded instances (with
resident engine weights) until the process died. These tests pin the
bound, the eviction order, and the dict-compatible surface the mcp module
actually uses.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from neuralosd.mcp import _Lru, _INSTANCES, _SESSIONS, _TRACES  # noqa: E402


class TestLru(unittest.TestCase):
    def test_evicts_oldest_when_over_capacity(self):
        lru = _Lru(3)
        for k in "abcd":
            lru[k] = k.upper()
        self.assertEqual(sorted(lru.keys()), ["b", "c", "d"])
        self.assertEqual(lru.evictions, 1)

    def test_get_refreshes_recency(self):
        lru = _Lru(3)
        lru["a"], lru["b"], lru["c"] = 1, 2, 3
        self.assertEqual(lru.get("a"), 1)      # a becomes newest
        lru["d"] = 4                            # b (oldest) evicted, not a
        self.assertIn("a", lru)
        self.assertNotIn("b", lru)
        self.assertEqual(lru.evictions, 1)

    def test_pop_and_clear_and_contains(self):
        lru = _Lru(2)
        lru["x"] = 1
        self.assertIn("x", lru)
        self.assertEqual(lru.pop("x"), 1)
        self.assertNotIn("x", lru)
        self.assertIsNone(lru.pop("x", None))
        lru["y"] = 2
        lru.clear()
        self.assertEqual(len(lru), 0)

    def test_setitem_existing_key_does_not_evict(self):
        lru = _Lru(2)
        lru["a"], lru["b"] = 1, 2
        lru["a"] = 10                           # overwrite in place
        self.assertEqual(lru["a"], 10)
        self.assertIn("b", lru)
        self.assertEqual(lru.evictions, 0)

    def test_minimum_capacity_is_one(self):
        lru = _Lru(0)
        lru["a"] = 1
        lru["b"] = 2
        self.assertEqual(sorted(lru.keys()), ["b"])


class TestModuleCachesAreBounded(unittest.TestCase):
    def test_cache_globals_are_lru_instances(self):
        for cache in (_INSTANCES, _SESSIONS, _TRACES):
            self.assertIsInstance(cache, _Lru, type(cache))

    def test_instance_cache_holds_at_most_its_cap(self):
        cap = _INSTANCES._max
        for i in range(cap + 5):
            _INSTANCES["/tmp/instance-%d" % i] = object()
        self.assertEqual(len(_INSTANCES), cap)
        self.assertGreaterEqual(_INSTANCES.evictions, 5)
        # the OLDEST dirs were evicted; the newest survive
        self.assertIn("/tmp/instance-%d" % (cap + 4), _INSTANCES)
        self.assertNotIn("/tmp/instance-0", _INSTANCES)
        _INSTANCES.clear()

    def test_eviction_is_a_cache_miss_not_an_error(self):
        _SESSIONS["k"] = "store"
        self.assertEqual(_SESSIONS.get("k"), "store")
        _SESSIONS.pop("k", None)
        self.assertIsNone(_SESSIONS.get("k"))
        _SESSIONS.clear()


if __name__ == "__main__":
    unittest.main()
