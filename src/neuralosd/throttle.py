"""Target-system rate governor (3.11.17).

The agent must not lock humans out of the system it writes to. A write probe
declares the target's own rate and burst:

    @probe(..., write=True, target_rate=5.0, target_burst=10)

`guard` is a token bucket in code, keyed by (instance, target). A probe that
would have to wait is REFUSED — the exception queue records it — never slept
and never hammered. The registry is bounded: target names are caller-supplied.
"""
import threading
import time
from typing import Dict, Optional, Tuple


class ThrottleRefused(Exception):
    """The target's own rate budget is exhausted right now."""

    def __init__(self, message: str, wait_s: float = 0.0,
                 reason: str = "write_rate_limited"):
        self.wait_s = wait_s
        self.reason = reason
        super().__init__(message)


class TokenBucket:
    """A deterministic token bucket; `acquire` returns the wait in seconds."""

    def __init__(self, rate: float, burst: int,
                 now: Optional[float] = None):
        self.rate = max(0.0001, float(rate))
        self.burst = max(1, int(burst))
        self.level = float(self.burst)
        self.updated = time.time() if now is None else now
        self.lock = threading.Lock()

    def acquire(self, tokens: float = 1.0,
                now: Optional[float] = None) -> float:
        now = time.time() if now is None else now
        with self.lock:
            self.level = min(self.burst,
                             self.level + max(0.0, now - self.updated)
                             * self.rate)
            self.updated = now
            if self.level >= tokens:
                self.level -= tokens
                return 0.0
            return (tokens - self.level) / self.rate


_BUCKETS: Dict[Tuple[str, str], TokenBucket] = {}
_LOCK = threading.Lock()
MAX_TARGETS = 256


def guard(instance_dir: str, target: str, rate: float,
           burst: Optional[int] = None, tokens: float = 1.0,
           now: Optional[float] = None, max_wait: float = 0.0) -> float:
    """Take one token for `target`; raise instead of waiting too long."""
    if not rate:
        return 0.0
    key = (str(instance_dir), str(target))
    with _LOCK:
        bucket = _BUCKETS.get(key)
        if bucket is None or bucket.rate != float(rate) \
                or bucket.burst != int(burst or rate):
            bucket = _BUCKETS[key] = TokenBucket(rate, burst or int(rate),
                                                  now=now)
        while len(_BUCKETS) > MAX_TARGETS:
            _BUCKETS.pop(next(iter(_BUCKETS)))
    wait = bucket.acquire(tokens, now=now)
    if wait > max_wait:
        raise ThrottleRefused(
            f"target {target!r} rate budget exhausted — retry in "
            f"{wait:.1f}s", wait_s=wait)
    return wait
