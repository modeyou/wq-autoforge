"""Small thread-safe in-process caches."""

from collections import OrderedDict
from threading import Lock
from time import monotonic


class TTLCache:
    def __init__(self, *, ttl_seconds: float = 1800.0, max_entries: int = 512, clock=monotonic):
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._clock = clock
        self._values: OrderedDict = OrderedDict()
        self._lock = Lock()

    def get(self, key, default=None):
        now = self._clock()
        with self._lock:
            item = self._values.get(key)
            if item is None:
                return default
            expires_at, value = item
            if expires_at <= now:
                self._values.pop(key, None)
                return default
            self._values.move_to_end(key)
            return value

    def set(self, key, value, *, ttl_seconds: float | None = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        with self._lock:
            self._values[key] = (self._clock() + ttl, value)
            self._values.move_to_end(key)
            while len(self._values) > self.max_entries:
                self._values.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()
