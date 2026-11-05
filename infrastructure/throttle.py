import threading
import time


class Throttle:
    """Process-wide pacing: each acquire() reserves the next free slot so
    concurrent callers queue at `rate` requests/sec instead of bursting."""

    def __init__(self, rate: float):
        self._interval  = 1.0 / rate
        self._lock      = threading.Lock()
        self._next_free = 0.0

    def acquire(self) -> None:
        with self._lock:
            now  = time.monotonic()
            wait = max(0.0, self._next_free - now)
            self._next_free = max(now, self._next_free) + self._interval
        if wait > 0:
            time.sleep(wait)

    def penalize(self, seconds: float) -> None:
        """Hold every caller's next slot back by `seconds` (after a 429 or a
        failed connection), so the whole process backs off, not one thread."""
        with self._lock:
            self._next_free = max(self._next_free, time.monotonic() + seconds)
