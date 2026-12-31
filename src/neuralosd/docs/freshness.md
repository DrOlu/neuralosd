# Freshness, timestamps, summary, cache/timeout, grace and stale policy

This page documents the envelope and integration upgrades for live probes:
honest freshness markers, UTC timestamps, optional summaries, per-probe HTTP
cache TTL/timeouts, refusal suggestions, fleet freshness listing, audit
linkage (3.11.42), and the 3.11.43 round: probe-source fingerprints and cache
identity, forced refresh and stale-cache refresh, timeout enforcement in every
probe path, timestamp normalization + source lint, day-granularity grace,
the optional refuse-stale policy and envelope/API consistency. Every change is
additive and backwards-compatible: existing envelope keys, refusal reasons,
exit codes and deployment shapes are unchanged.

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
                       iso8601, normalize_timestamps, StaleDataError)
```

- `freshness_from_days(days, key="date", tz="UTC", max_age_s=None,
  grace_s=None)` → `_freshness` dict with `data_as_of` at local midnight,
  `kind: "day"`; `grace_s` (optional) grants yesterday's bucket a window.
- `freshness_from_timestamp(value, max_age_s=None, tz=None)` → `_freshness`
  dict for an aware datetime/ISO string/epoch; naive input raises `ValueError`.
- `require_fresh_day(days, tz="UTC", key="date", max_age_s=86400,
  on_stale="mark", now=None, grace_s=0)` → returns `_freshness` metadata,
  marking old days stale (or raising `StaleDataError` with
  `on_stale="raise"`). With `grace_s > 0`, yesterday stays fresh until local
  midnight + `grace_s`.
- `assert_day_is_today(days, tz="UTC", key="date", now=None, grace_s=0)` →
  `True` when the newest day is today (or inside the day grace window) in
  `tz`; otherwise raises `StaleDataError`.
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


---

## 9. Probe-source fingerprint and cache identity (3.11.43)

### `code_hash`

Every router computes a `code_hash`: SHA-256 over the instance's sorted
Python sources (`*.py` recursively, relative path + NUL + file bytes + NUL).
Caches, audit files, backups and runtime scaffolding are excluded
(`__pycache__`, `.git`, `.agentic`, `tests`, `node_modules`, hidden dirs;
`_pump.py`, `_selftest.py`, `_start.py`, `_channel_probe.py`, `*.bak*`,
`*.orig`, `*.tmp`, `*~`, `.#*`). The property is mtime/size-cached and
recomputes when a source file is added, edited or removed.

- `code_hash` is in the **ask cache key**, every cache entry, the probe-result
  cache key, and the envelope (`"code_hash": "<64 hex>"`).
- On `ask`, an entry whose `code_hash` differs from the current fingerprint
  is a miss and the probe is re-executed even when `menu_version` is
  unchanged (a body-only edit leaves the menu version identical).
- The probe loader compiles the current `probes.py` source directly rather
  than relying on `__pycache__`: an edit within the same mtime second and
  the same file size can otherwise execute stale bytecode while `code_hash`
  already reports the new source.
- Legacy cache entries without `code_hash` still load (back-compat); new
  entries always carry it and old entries are evicted on the next write.

### Host + instance-path identity

Each cache entry also records:

```json
"host": "worker-1",
"instance_path_hash": "e85bc0c9ce75aa07"
```

`host` is `socket.gethostname()` or `NEURALOSD_CACHE_HOST`; the path hash is
the first 16 hex characters of SHA-256 over the real path of `config_dir` /
`state_dir` / the audit file's directory. Reading ignores an entry whose
`host` or `instance_path_hash` differs from the current identity (a miss,
then re-execute); the new entry is labelled with the current identity.
Copying `.ask_cache.json` from host A to host B, or to a different instance
path on the same host, therefore never serves the other deployment's data.
Entries lacking these fields (legacy) are still accepted.

---

## 10. Forced refresh and stale-cache policy (3.11.43)

- **CLI:** `neuralosd ask --refresh` (alias `--no-cache`) bypasses the ask
  cache and the probe-result cache, re-runs the probe, and writes the fresh
  answer back into the cache.
- **HTTP:** `POST /v1/instances/{instance}/ask` and legacy `POST /ask` accept
  `{"refresh": true}` in the body, `options.refresh: true` on `/v1`, or
  `?refresh=1` on the query string. All force a cache bypass and update the
  cache.
- **Automatic stale refresh:** on a cache hit, freshness is re-evaluated
  against the current time and the entry's stored contract. If the
  re-evaluated `freshness.state` is `stale`, the default policy
  `cache_when_stale: "refresh"` re-executes the probe (bypassing the
  probe-result cache) instead of serving a stale cached answer.
- **Serve stale mode:** `cache_when_stale: "serve"` (Router argument,
  `NEURALOSD_CACHE_WHEN_STALE=serve`, or `router.json` `cache_when_stale`)
  serves the cached answer with the re-evaluated `freshness.state: "stale"`
  and `verification.freshness_gate: "stale"` instead of refreshing.
  Invalid values fall back to `refresh`.
- Both modes happen transparently inside `Router.ask`; `use_cache=False`
  (API, CLI, MCP, SDK) always bypasses read caching.

---

## 11. Per-probe timeout in every execution path (3.11.43)

Timeout resolution precedence for one probe execution:

1. explicit per-call override (`Router.ask(..., timeout_s=...)`, CLI
   `--case-timeout` on `golden`/`eval`/`shapes`, API probe-run limits);
2. `ProbeMeta.timeout_s` / `@probe(timeout_s=...)`;
3. router `probe_timeout_s` from `router.json` / `NEURALOSD_PROBE_TIMEOUT_S`
   (default **60 s**; `0` disables).

Enforcement by path:

- **`ask` / `serve`:** a probe exceeding its timeout yields a normal envelope
  with `mode: "deterministic-error"`, `timeout: true`, `latency_ms`, and an
  error result (`"probe ... timed out after ..."`). The server stays healthy;
  timed-out answers are never cached. Typed
  `POST /v1/instances/{instance}/probes/{probe}/run` enforces the same probe
  timeout and returns `504` with `{"timeout": true}` when it fires.
- **`golden`:** timeouts are modelled inside `golden_run`. A timed-out case
  prints a clear `TIMEOUT  '<q>' -> <probe> [<detail>]` line, counts in
  `summary.timeouts` (and `wrong`), later cases still run, and the command
  exits `1`.
- **`eval --execute`:** a timed-out probe is reported as
  `execute: "timeout"`, `"timeout": true`, increments `summary.timeouts`
  and makes the report fail (`ok: false`). A timeout before an earlier
  successful baseline is also a `--compare` regression.
- **`shapes`:** `_observe` runs under the same timeout contract; a timed-out
  probe is reported with `status: "timeout"`, JSON `timeouts`, and exits `1`.
- **Overall caps:** `--max-seconds S` on `golden`/`eval` bounds the whole
  replay/battery. Per-case execution also gets at most the remaining
  `max-seconds`, and cases/probes past the cap are reported as `TIMEOUT` /
  `timeout` (still non-zero).
- **Interaction with probe-owned subprocess timeouts:** neuralosd's timeout
  is enforced by the caller in a daemon thread around the probe function. If
  a probe already sets a shorter subprocess timeout (e.g. `subprocess.run(
  ..., timeout=...)` or an HTTP client timeout), the probe's own timeout
  fires first and surfaces as a normal probe error; if the probe timeout is
  shorter (or absent), neuralosd returns the timeout envelope. A daemon
  thread cannot kill a probe or its child subprocess in Python, so the
  timed-out worker may finish in the background; probes that launch
  subprocesses should set an explicit subprocess timeout slightly below the
  declared `ProbeMeta.timeout_s` so children are reaped promptly, and
  clients calling `ask` should allow at least `timeout_s` plus overhead.

---

## 12. Timestamp normalization and source lint (3.11.43)

Database helpers often return naive strings (`"YYYY-MM-DD HH:MM:SS"`). The
SDK exports:

```python
from neuralosd import normalize_timestamps
row = normalize_timestamps({"fetched_utc": "2026-12-30 23:50:00",
                            "db_now": "2026-12-30 23:50:02"}, tz="+01:00")
# {"fetched_utc": "2026-12-30T23:50:00+01:00", "db_now": ...}
```

- `normalize_timestamps(value, tz=...)` walks dicts/lists/tuples/strings
  recursively, converts every naive timestamp token to ISO-8601 with an
  explicit offset, preserves already-aware timestamps (`Z`, `+HH:MM`), leaves
  date-only values untouched, and never mutates the input.
- `tz` is **required and explicit**: `"UTC"`, an offset (`"+01:00"`,
  `"-0530"`), an IANA zone (`"Africa/Lagos"`), or a `tzinfo`. Missing, blank,
  malformed or unknown values raise `ValueError` — the helper never guesses
  the server's local timezone.
- `examples/probes/db_time.py` (bundled as
  `neuralosd/templates/probes/db_time.py`) shows normalizing a DB helper's
  `fetched_utc`/`db_now` snapshot with `NEURALOSD_DB_TZ`/`NEURALOSD_DB_SNAPSHOT`
  and building `_freshness` afterwards.
- `neuralosd shapes` and the router report naive timestamp strings in RESULTS
  with `{"code": "naive_timestamp", "path": ...}` (unchanged 3.11.42 code).
- `neuralosd lint <instance-dir>` (or a probe file) additionally performs a
  source-aware check over the instance's `*.py` files: a `.strftime(...)`
  call or f-string datetime format with date/time directives but no `%z`/`%Z`,
  and a naive timestamp string literal outside docstrings, are reported as
  `naive_timestamp` findings carrying `kind: "source"`, `source: "python"`,
  relative `path`, `line`, `col` and a message. Any finding exits `1`.

---

## 13. Day-granularity grace window (3.11.43)

`kind: "day"` freshness may declare `grace_s` (seconds):

```python
@probe(..., freshness={"kind": "day", "timezone": "Africa/Lagos",
                       "max_age_s": 86400, "grace_s": 1800})
# or: require_fresh_day(days, tz="Africa/Lagos", grace_s=1800)
# or: freshness_from_days(days, tz="Africa/Lagos", grace_s=1800)
```

- The newest bucket equals today's local date → `fresh` (as before).
- Yesterday's bucket stays `fresh` (gate `passed`) until **local midnight +
  `grace_s`** in the declared timezone. At 00:10 with `grace_s=1800` it is
  fresh; at 00:45 it is stale.
- `grace_s` omitted or `0` keeps the exact previous behaviour (yesterday is
  stale immediately after local midnight).
- When `grace_s > 0`, the envelope `freshness` object includes
  `grace_s` and the UTC ISO-8601 `grace_until` instant; otherwise neither key
  is emitted. `freshness_from_days` includes `grace_s` in its declaration.
- Tests can inject time: `Router(..., clock=callable)` returns an aware
  datetime (naive/non-datetime rejected); `require_fresh_day` /
  `assert_day_is_today` accept an aware `now`. The clock seam is also used
  for cache-hit freshness re-evaluation and `checked_at`.

---

## 14. Optional refuse-stale policy (3.11.43)

Default off; all existing behaviour is unchanged. Enable with any of:

- CLI `neuralosd ask --refuse-stale`
- `neuralosd serve --refuse-stale` (sets the env for the process)
- `NEURALOSD_REFUSE_STALE=1` (`1/true/yes/on`)
- `router.json` `{"refuse_stale": true}`
- `Router(..., refuse_stale=True)` or per-call `ask(..., refuse_stale=True)`

When the computed `freshness.state` is `stale`, the answer is replaced by a
refusal envelope with the new additive refusal token `stale_data`:

```json
{"mode": "refused", "probe": null, "results": null,
 "refusal_reason": "stale_data", "stale_probe": "availability_today",
 "error": "refused (stale_data): ...",
 "freshness": {"state": "stale", "age_seconds": 4773600,
               "max_age_s": 86400, "checked_at": "..."},
 "data_as_of": "2026-10-29T00:00:00+01:00"}
```

- CLI exits `2`; HTTP `/ask` and `/v1/.../ask` return `422` with the same
  `refusal_reason` and `refusal` contract; `freshness` and `data_as_of` are
  preserved; `verification.freshness_gate` stays `stale`.
- Fresh answers (and answers with no freshness metadata / `unknown`) are
  unaffected.
- Existing refusal reasons, exit codes and envelope keys are unchanged;
  `stale_data` is an additive member of `REFUSAL_REASONS`, exposed by
  `GET /v1/instances/{instance}/gate`, the OpenAPI refusal description and
  agentic suggestions (`retry` / `refresh_data_source`).
- The core hook is intentionally small (a policy check after freshness
  computation and before returning/caching; cache hits re-evaluate freshness
  and refuse too), so deployment shims/proxies can map `stale_data` to their
  own HTTP status without changing probe code.

---

## 15. Envelope/API consistency and OpenAPI (3.11.43)

- Top-level `cached` (boolean) is present on live (`false`) and cached
  (`true`) answers; cache hits carry `cached_at`, `checked_at` and integer
  `age_s` consistently in CLI ask and both HTTP ask routes. `code_hash` is on
  every answer and refusal.
- `POST /ask` (legacy raw envelope) and
  `POST /v1/instances/{instance}/ask` return the same `freshness`,
  `data_as_of`, `audit`, `verification`, `warnings`, `timeout`, `cached`,
  `cached_at`, `age_s`, `code_hash`, `stale_probe` (when refused as stale)
  and `summary`/`headline` fields; `/v1` adds its request wrapper
  (`ok`, `request_id`, `instance`, `duration_ms`).
- OpenAPI 3.1 (`GET /openapi.json`, `neuralosd openapi`) documents
  `code_hash`, `stale_probe`, `grace_s`, `grace_until`, `stale_data` in the
  refusal description, `refresh`/`options.refresh` on `AskRequest`, and the
  extended `Envelope`/`AskResponse`/`Freshness` schemas; per-probe OpenAPI
  includes `x-neuralos-freshness` with `grace_s` when declared.
- `neuralosd instances --health --json` and `GET /v1/instances` re-evaluate
  freshness from the latest cache entry/audit row using the stored
  `freshness_contract` (including `kind`, `timezone`, `grace_s`), so a
  previously fresh instance becomes `stale` as its timestamp ages or grace
  window ends, without a new ask.
- Audit rows persist `freshness_contract` (internal to the ledger) in
  addition to `freshness`/`data_as_of`, enabling accurate fleet
  re-evaluation even when only the audit ledger remains.
