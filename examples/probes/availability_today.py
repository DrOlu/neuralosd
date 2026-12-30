"""Example "today" probe — rolling-log availability with freshness contract.

Drop this in an instance's probes.py (or import it there) and point
NEURALOSD_AVAILABILITY_LOG at a JSON array / JSONL file whose rows look like:

    {"date": "2026-10-29", "runs": 765, "up": 764, "down": 1,
     "availability_pct": 99.869, "avg_latency_ms": 190.0,
     "p95_latency_ms": 64, "max_latency_ms": 70963}

`require_fresh_day` returns `_freshness` metadata for the router. If the newest
day is not today in the probe's timezone, the router marks the answer stale
(`freshness.state == "stale"`, `verification.freshness_gate == "stale"`) with
`data_as_of` pointing at the newest day — stale data is never silently
presented as today. Set NEURALOSD_AVAILABILITY_TZ (e.g. Africa/Lagos).
"""
import json
import os

from neuralosd import probe, freshness_from_days, iso8601, require_fresh_day

_FIELDS = ("runs", "up", "down", "availability_pct", "avg_latency_ms",
           "p95_latency_ms", "max_latency_ms")


def _load_days():
    path = os.environ.get("NEURALOSD_AVAILABILITY_LOG",
                          "availability_log.jsonl")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read().strip()
    if not text:
        return []
    rows = []
    try:
        data = json.loads(text)
    except ValueError:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    else:
        if isinstance(data, list):
            rows = [r for r in data if isinstance(r, dict)]
        elif isinstance(data, dict):
            rows = [data]
    days = []
    for row in rows:
        day = row.get("date")
        if not isinstance(day, str) or len(day) < 10:
            continue
        item = {"date": day[:10]}
        for key in _FIELDS:
            if key in row:
                item[key] = row[key]
        days.append(item)
    return days


@probe(description="Availability today from the rolling probe log",
       triggers=["availability today", "availability today uptime",
                 "today availability", "today's uptime"],
       freshness={"max_age_s": 86400, "kind": "day",
                  "timezone": "UTC"})
def availability_today():
    days = _load_days()
    tz = os.environ.get("NEURALOSD_AVAILABILITY_TZ", "UTC")
    freshness = require_fresh_day(days, tz=tz, max_age_s=86400)
    newest = days[-1] if days else {}
    out = {"days": days, "_freshness": freshness}
    if newest:
        pct = newest.get("availability_pct")
        runs = newest.get("runs")
        text = f"Availability {pct}% on {newest.get('date')} across {runs} runs"
        out["_summary"] = {
            "text": text[:240],
            "headline": {"availability_pct": pct, "runs": runs,
                         "date": newest.get("date")},
        }
    return out
