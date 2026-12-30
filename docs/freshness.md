# Freshness, timestamps, summaries, HTTP cache/timeout, fleet health and audit linkage

This page documents the envelope and integration upgrades for live probes:
honest freshness markers, UTC timestamps, optional summaries, per-probe HTTP
cache TTL/timeouts, refusal suggestions, fleet freshness listing and audit
linkage. Every change is additive and backwards-compatible: existing envelope
keys, refusal reasons, exit codes and deployment shapes are unchanged.

---

## 1. Freshness contract

### Probe-side declaration

`ProbeMeta` / `@probe(...)` accepts an optional freshness declaration:

```python
@probe(description="Availability today", triggers=["availability today"],
       freshness={"max_age_s": 86400, "kind": "day", "timezone": "UTC"},
       cache_ttl_s=30, timeout_s=20)
def availability_today(): ...
```

`kind` is `"timestamp"`, `"day"` or `"interval"`; a declaration without
`data_as_of` still reports `state: "unknown"` (never a false "fresh").

A probe can also return reserved `_freshness` metadata inside its result
dict/list row:

```json
{
  "days": [{"date": "2026-10-29", "runs": 765, "up": 764, "down": 1}],
  "_freshness": {
    "data_as_of": "2026-10-29T00:00:00+01:00",
    "max_age_s": 86400,
    "kind": "day",
    "timezone": "Africa/Lagos"
  }
}
```

Row-level `_freshness` overrides the probe declaration (merged key-by-key).
The router strips `_freshness` from public `results`; it never appears in a
client result list. `data_as_of` MUST be ISO-8601 **with an offset** (naive
timestamps are rejected and produce a warning).

### Envelope additions (additive)

```json
{
  "data_as_of": "2026-10-29T00:00:00+01:00",
  "freshness": {
    "state": "stale",
    "age_seconds": 4773600,
    "max_age_s": 86400,
    "checked_at": "2026-12-23T10:00:00Z"
  },
  "verification": {
    "level": "execution",
    "executed": true,
    "results_gate": "passed",
    "freshness_gate": "stale"
  }
}
```

- `freshness.state`: `fresh`, `stale` or `unknown`. No metadata → `unknown`.
- `freshness_gate`: `passed` (fresh), `stale` or `unknown`. It never changes
  `results_gate`; a stale answer can still be returned (the data is
  evidence), but is unmistakably marked stale.
- `data_as_of` is omitted when not determinable.
- A `day` contract compares the local calendar date in its timezone to today
  (so yesterday's bucket is stale even when midnight was < `max_age_s` ago).
- A timestamp contract without `max_age_s` has no freshness threshold and
  stays `state: "unknown"` (age is still reported).

### AIOP3 before/after example

Before (3.11.41 — stale data passed as today):

```json
{"probe":"availability_today","mode":"deterministic","latency_ms":1634,
 "results":[{"days":[{"date":"2026-10-29","runs":765,"up":764,"down":1,
   "availability_pct":99.869,"avg_latency_ms":190.0,"p95_latency_ms":64,
   "max_latency_ms":70963}],"_tool":"availability_today"}],
 "verification":{"level":"execution","executed":true,"results_gate":"passed"}}
```

After (3.11.42 — returned as evidence, unmistakably stale):

```json
{"probe":"availability_today","mode":"deterministic","latency_ms":1634,
 "results":[{"days":[{"date":"2026-10-29","runs":765,"up":764,"down":1,
   "availability_pct":99.869,"avg_latency_ms":190.0,"p95_latency_ms":64,
   "max_latency_ms":70963}],"_tool":"availability_today"}],
 "data_as_of":"2026-10-29T00:00:00+01:00",
 "freshness":{"state":"stale","age_seconds":4773600,"max_age_s":86400,
              "checked_at":"2026-12-23T10:00:00Z"},
 "verification":{"level":"execution","executed":true,
                 "results_gate":"passed","freshness_gate":"stale"}}
```

### SDK helpers

```python
from neuralosd import (freshness_from_days, freshness_from_timestamp,
                       require_fresh_day, assert_day_is_today,
                       iso8601, StaleDataError)
```

- `freshness_from_days(days, key="date", tz="UTC", max_age_s=None)` →
  `_freshness` dict with `data_as_of` at local midnight, `kind: "day"`.
- `freshness_from_timestamp(value, max_age_s=None, tz=None)` → `_freshness`
  dict for an aware datetime/ISO string/epoch; naive input raises `ValueError`.
- `require_fresh_day(days, tz="UTC", key="date", max_age_s=86400,
  on_stale="mark")` → returns `_freshness` metadata, marking old days stale
  (or raising `StaleDataError` with `on_stale="raise"`).
- `assert_day_is_today(days, tz="UTC", key="date", now=None)` → `True` when
  the newest day is today in `tz`; otherwise raises `StaleDataError`.
- `iso8601(dt)` → UTC ISO-8601 ending `Z`; naive datetimes raise `ValueError`.

### Example rolling-log probe

`examples/probes/availability_today.py` (also bundled as
`neuralosd/templates/probes/availability_today.py`) reads a JSON/JSONL rolling
log from `NEURALOSD_AVAILABILITY_LOG`, respects `NEURALOSD_AVAILABILITY_TZ`,
returns `_freshness` via `require_fresh_day`, and includes an optional
`_summary`/headline. A stale newest day is marked stale with `data_as_of` set
to the newest day; a fresh newest day passes `freshness_gate`.

---

## 2. Timezone normalisation

- Normative core timestamps are **UTC ISO-8601 with `Z`**.
- Existing numeric `ts` is kept for compatibility; normative ISO fields are
  added alongside: `ts_utc`, `checked_utc`, `checked_at`, cache `cached_at`,
  `freshness.checked_at`, freshness-gate `checked_at`, and audit row `ts_utc`.
- `data_as_of` is an ISO-8601 timestamp **with its source offset** (e.g.
  `+01:00`); it is data provenance, not a core-generated clock.
- `iso8601(dt)` refuses naive datetimes; generated probe modules import the
  freshness/iso helpers and document the rolling-log helper.
- Naive timestamps in probe results (e.g. `"2026-12-22 23:57:49"` with no
  offset/Z) produce an additive `warnings` entry
  (`{"code":"naive_timestamp","path":"results[0].up",...}`) in the envelope,
  and `neuralosd shapes` reports them in its JSON/text output. They are
  flagged, not silently accepted.

---

## 3. Summary and headline

A probe may return reserved `_summary` in its dict result (or a result row):

```json
{"_summary": {"text": "Availability 99.869% on 2026-10-29 across 765 runs",
              "headline": {"availability_pct": 99.869, "runs": 765}}}
```

- `summary` is promoted to the envelope top level (string, max 240 chars);
  `headline` is promoted as an object. `_summary` is stripped from public
  `results` and never guessed when absent (no `summary`/`headline` fields).
- PII masking applies to summary/headline in responses (when enabled) and at
  storage time. `client_view()`/shape fingerprints strip reserved keys, so
  shapes/goldens match the client result contract.
- `neuralosd openapi`, `/openapi.json`, and per-probe OpenAPI responses
  expose `summary`, `headline`, `data_as_of`, `freshness`, `audit`,
  `verification.freshness_gate`, `timeout`, `warnings`, `suggestions`.

---

## 4. HTTP `serve`: per-probe cache TTL, timeout and freshness

- `ProbeMeta.cache_ttl_s` / `@probe(cache_ttl_s=...)` sets the per-probe TTL
  for ask results served over HTTP (and CLI/MCP ask): repeated identical asks
  within TTL return the cached envelope with `cached: true`, `cached_at`,
  `checked_at`, and integer `age_s`; `cache_ttl_s: 0` disables caching for
  that probe. Freshness state is re-evaluated on cache hits so an answer
  cannot stay "fresh" after its `data_as_of` ages out.
- `ProbeMeta.timeout_s` / `@probe(timeout_s=...)` or router config
  `probe_timeout_s` / `NEURALOSD_PROBE_TIMEOUT_S` (default 60 s; 0 disables)
  bounds a probe execution in a daemon thread. A timeout returns a normal
  HTTP/CLI envelope with `mode: "deterministic-error"`, `timeout: true`,
  `latency_ms`, and an error result such as
  `"probe ... timed out after 0.05s"`; the server stays healthy. The
  pre-existing request-level `timeout_ms` 504 behavior is unchanged.
- Both `/ask` (legacy raw envelope) and `/v1/instances/{instance}/ask` pass
  through `data_as_of`, `freshness`, `verification`, `summary`, `headline`,
  `audit`, UTC timestamps, cache metadata, `warnings` and `timeout`.
- OpenAPI documents the new schemas (`Freshness`, `AuditRef`, `Suggestion`)
  and per-probe extensions `x-neuralos-freshness`,
  `x-neuralos-cache-ttl-s`, `x-neuralos-timeout-s`; `/menu` includes the
  declared `freshness`, `cache_ttl_s`, `timeout_s`.

---

## 5. Refusal suggestions

For `no_probe_matches`, `below_floor` and `low_coverage`, refusals carry up to
three additive `suggestions` items:

```json
{"probe": "total_sales", "description": "Total sales across regions",
 "score": 2.5, "trigger_hint": "total sales"}
```

- `description` is truncated (≤120 chars), `trigger_hint` ≤80 chars, `score`
  is numeric. Suggestions never include request arguments or values.
- When lexical retrieval is empty, a deterministic fuzzy ranking over read
  probes supplies near-miss suggestions so an unmatched question still points
  at the closest capabilities in this instance's own menu.
- `neuralosd ask --explain` (`dry_run`) includes the same `suggestions`.
  Refusal reason enum and exit codes are unchanged. API refusals include both
  top-level `suggestions` and `refusal.suggestions`.

---

## 6. Fleet / instance health and freshness listing

`neuralosd instances --json` (and `--health --json`) emits per instance:

```json
{
  "name": "nip-inward", "path": "/path/nip-inward",
  "menu_version": "…", "probes": 12, "probe_count": 12,
  "health": "stale",
  "data_as_of": "2026-10-29T00:00:00+01:00",
  "freshness": {"state": "stale", "age_seconds": 4773600,
                "max_age_s": 86400, "checked_at": "2026-12-23T10:00:00Z"},
  "last_checked_at": "2026-12-23T10:00:00Z"
}
```

Evidence comes from the latest cache entry / audit ledger row
(`ask_audit.jsonl`); no evidence → `health: "unknown"` with null fields.
Freshness is re-evaluated against now where possible. `--health` also loads
each instance for its live `menu_version` and probe count. The same fields are
returned by `GET /v1/instances` and `GET /v1/instances/{instance}`.

---

## 7. Audit linkage

Each successful ledger append stamps the envelope with:

```json
"audit": {"seq": 1, "hash": "5f…"}
```

- `seq` is the 1-based ledger sequence and `hash` is the row hash
  (`sha256(prev_hash + canonical(row without hash))`) matching the
  `ask_audit.jsonl` row; audit rows carry `seq`, `hash` and `ts_utc`.
- `ask_id` is the idempotency key: a duplicate `_audit` call for the same
  `ask_id` reuses the existing reference instead of appending a second row;
  each `ask()` writes exactly one ledger row. Cache hits get a fresh `ask_id`
  and their own row.
- API audit rows (`audit.jsonl`) also carry `ts_utc`; ask/refusal responses
  include `audit`, `ts_utc`, `checked_utc`, `checked_at`.

---

## 8. Backwards compatibility / migration notes

- Existing envelope keys and semantics are preserved: numeric `ts`, refusal
  reasons, exit codes, `verification.level`, `results_gate`, `cached` and
  `probe_cached` keep their meaning. New fields are additive.
- Pre-change envelopes without `freshness` remain readable; verification
  computes `freshness_gate: "unknown"` for them.
- Cached entries from older versions load normally; the cache entry schema
  gained optional `ttl`, `cached_at`, `freshness_contract`.
- No instance menu rewrite is required. To adopt freshness, add
  `freshness=...` to `@probe` and/or return `_freshness` (helpers above).
- No core path requires third-party packages; helpers use stdlib only
  (`datetime`, `zoneinfo`), cross-platform and frozen-binary friendly.
