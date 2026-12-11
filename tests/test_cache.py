from wq_autoforge.cache import TTLCache


def test_ttl_cache_expires_and_evicts_least_recently_used_entry():
    now = [0.0]
    cache = TTLCache(ttl_seconds=5, max_entries=2, clock=lambda: now[0])
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1
    cache.set("c", 3)
    assert cache.get("b") is None
    assert cache.get("a") == 1 and cache.get("c") == 3
    now[0] = 6.0
    assert cache.get("a") is None
