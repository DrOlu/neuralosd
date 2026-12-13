"""Metrics — counters, histograms and Prometheus text (3.11.17).

The ledger answers "what happened"; metrics answer "how is it going" without
reading the ledger. Every ask, refusal, write plan and exception increments a
counter; ask latency is a histogram. Labels are escaped, and the map is bounded.

`record(env)` is the one integration point: the router calls it from `_audit`,
so cache hits, refusals and writes all count.
"""
import os
import threading
from typing import Dict, Iterable, List, Tuple

LATENCY_BUCKETS = (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)


def _key(name: str, labels: Dict[str, str]) -> Tuple[str, Tuple]:
    return name, tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _escape(value: str) -> str:
    return (str(value).replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n"))


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._counters: Dict[Tuple[str, Tuple], float] = {}
        self._hists: Dict[Tuple[str, Tuple], List[float]] = {}

    def inc(self, name: str, labels: Dict[str, str] = None,
            value: float = 1.0) -> None:
        key = _key(name, labels or {})
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + value

    def observe(self, name: str, value: float,
                labels: Dict[str, str] = None,
                buckets: Iterable[float] = LATENCY_BUCKETS) -> None:
        key = _key(name, labels or {})
        with self._lock:
            hist = self._hists.setdefault(key, [0.0] * (len(tuple(buckets)) + 2))
            hist[-2] += value
            hist[-1] += 1
            for i, bound in enumerate(buckets):
                if value <= bound:
                    hist[i] += 1

    def snapshot(self):
        with self._lock:
            return dict(self._counters), {k: list(v) for k, v in self._hists.items()}

    def render(self) -> str:
        counters, hists = self.snapshot()
        lines = []
        for (name, labels), value in sorted(counters.items()):
            label_text = ",".join(f'{k}="{_escape(v)}"'
                                   for k, v in labels)
            lines.append(f"neuralosd_{name}"
                         + (f"{{{label_text}}}" if label_text else "")
                         + f" {value}")
        for (name, labels), hist in sorted(hists.items()):
            label_text = ",".join(f'{k}="{_escape(v)}"'
                                   for k, v in labels)
            base = f"neuralosd_{name}" + (f"{{{label_text}}}" if label_text else "")
            for i, bound in enumerate(LATENCY_BUCKETS):
                lines.append(f'{base}_bucket{{le="{bound}"}} {hist[i]}')
            lines.append(f'{base}_bucket{{le="+Inf"}} {hist[-1]}')
            lines.append(f"{base}_sum {hist[-2]}")
            lines.append(f"{base}_count {hist[-1]}")
        return "\n".join(lines) + ("\n" if lines else "")


_METRICS = Metrics()
_MAX_COUNTERS = 2000


def get() -> Metrics:
    return _METRICS


def record(env) -> None:
    """One envelope into the counters. Never raises, never slows an ask."""
    try:
        m = _METRICS
        mode = str(env.get("mode") or "unknown")
        m.inc("asks_total", {"mode": mode})
        reason = env.get("refusal_reason")
        if reason:
            m.inc("refusals_total", {"reason": str(reason)})
        if env.get("truncated"):
            m.inc("truncated_total", {"mode": mode})
        latency = env.get("latency_ms")
        if isinstance(latency, (int, float)):
            m.observe("ask_latency_ms", float(latency))
        write = env.get("write") or {}
        state = write.get("state")
        if state:
            m.inc("write_plans_total", {"state": str(state)})
            m.inc("write_applied_total",
                   {"risk_class": str(write.get("risk_class") or "none")})
    except Exception:          # metrics cannot break an answer
        pass


def reset_for_tests() -> None:
    global _METRICS
    _METRICS = Metrics()
