"""Example DB-helper timestamps probe — normalize naive fetches explicitly.

Some database helpers (for example WEMA-style `fetched_utc` / `db_now`
columns) return NAIVE timestamp strings such as "YYYY-MM-DD HH:MM:SS" with no
timezone offset. A naive value has no defined instant. `normalize_timestamps`
rewrites every naive timestamp token in a result dict/list to ISO-8601 with an
explicit offset, and REFUSES to guess: pass the source timezone explicitly
("UTC", "+01:00", or an IANA zone such as "Africa/Lagos").

Point NEURALOS_DB_SNAPSHOT at a JSON object from your DB helper, e.g.:

    {"fetched_utc": "2026-12-30 23:50:00",
     "db_now": "2026-12-30 23:50:02",
     "rows": [{"id": 1, "updated_at": "2026-12-29 08:00:00"}]}

Set NEURALOS_DB_TZ to the timezone those naive values were recorded in
(default UTC). Result timestamps end up as e.g. "2026-12-30T23:50:00+00:00";
aware values (already carrying Z or +HH:MM) pass through untouched.
"""
import json
import os

from neuralosd import (freshness_from_timestamp, normalize_timestamps,
                       probe)


def _load_snapshot():
    path = os.environ.get("NEURALOS_DB_SNAPSHOT", "db_snapshot.json")
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        try:
            data = json.load(fh)
        except ValueError:
            return {}
    return data if isinstance(data, dict) else {}


@probe(description="Latest DB helper fetch timestamps, normalized to ISO-8601",
       triggers=["db snapshot time", "db fetch time", "database fetched at",
                 "db snapshot freshness"],
       freshness={"max_age_s": 900, "kind": "timestamp", "timezone": "UTC"})
def db_snapshot_time():
    tz = os.environ.get("NEURALOS_DB_TZ", "UTC")   # explicit; never guessed
    raw = _load_snapshot()
    normalized = normalize_timestamps(raw, tz=tz)
    fresh = None
    if isinstance(normalized, dict) and isinstance(
            normalized.get("fetched_utc"), str):
        try:
            fresh = freshness_from_timestamp(normalized["fetched_utc"],
                                             max_age_s=900, tz=tz)
        except ValueError:
            fresh = None
    if fresh is not None:
        normalized["_freshness"] = fresh
    return normalized
