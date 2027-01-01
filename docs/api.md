# HTTP API

`neuralosd serve` exposes the runtime over an authenticated `/v1` API. It is
the same engine as the CLI: every answer comes from an allowlisted probe, a
refusal carries its reason, and the model never applies an action. The
OpenAPI 3.1 contract is at `GET /openapi.json`; a self-contained reference
(no CDN) is at `GET /docs`.

```bash
neuralosd serve --instance-dir ~/neuralos-instances/plasma-estate \
    --host 127.0.0.1 --port 9998 --api-key "$NEURALOSD_KEY"
```

Without `--api-key`, the lab key `neuralosd` is used. A non-loopback bind is
refused unless a non-default key is configured.

## Authentication

Send either header on every request except `/healthz`, `/openapi.json` and
`/docs`:

```bash
curl -H "Authorization: Bearer $KEY" http://127.0.0.1:9998/v1/instances
curl -H "X-API-Key: $KEY"             http://127.0.0.1:9998/v1/instances
```

- Constant-time comparison; a query-string key is never accepted.
- `--api-key-file` reads one key per line; `NEURALOSD_SERVE_API_KEY` (or the
  legacy `NEURALOSD_API_TOKEN`) also works.
- The key is never logged. Audit rows carry `key_id`: the first 12 hex
  characters of its SHA-256.

## Read-only mode

`--read-only` refuses every mutating endpoint — `apply`, `undo`, `reload` —
with `403 forbidden`. Reads and dry-runs (`{"dry_run": true}` on apply/undo)
still work.

## TLS

```bash
neuralosd serve ... --tls-cert server.crt --tls-key server.key
```

Both flags are required together; the listener is wrapped with a standard
TLS context. Terminate at a proxy if you prefer.

## Limits and timeouts

| Limit | Default | Flag |
|---|---|---|
| Per-call timeout | 300 s | `--timeout` |
| Request body | 1 MiB (`413`) | `--max-body` |
| Response output | 8 MiB (`500 internal`) | `--max-output` |
| Plan validity | 24 h (`410` after) | `--plan-ttl` |
| Concurrent requests | 64 (`503` overflow) | — |

`POST /ask` accepts `options.timeout_ms` (bounded by `--timeout`) and
`options.max_results`.

## Audit

Every authenticated request that names a loaded instance — successes and
failures alike, except rejected authentication — appends a row to
`<instance>/audit.jsonl`:

```json
{"event_id": "evt_...", "ts": 1790000000.0, "request_id": "req_...",
 "remote": "10.0.0.5", "key_id": "9f2c1a7b3d40", "method": "POST",
 "path": "/v1/instances/plasma-estate/ask", "instance": "plasma-estate",
 "probe": "health", "plan_id": null, "outcome": "answered", "status": 200,
 "duration_ms": 12, "refusal_reason": null,
 "question_sha256": "5d4f...", "prev": "00", "hash": "ab12..."}
```

- The raw question is **never** stored, only its SHA-256.
- Rows are hash-chained (`prev` + canonical row → `hash`); verify with
  `GET /v1/instances/{instance}/audit/verify`. A tampered row reports
  `{"ok": false, "broken_at": N}`.
- `GET /audit` filters by `outcome`, `since`, `limit`, `cursor`;
  `GET /refusals` lists recent refusals (question replaced by a hash).

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/healthz` | Liveness (no auth) |
| GET | `/v1/version` | Version, engine, model, gate/menu versions |
| GET | `/v1/instances` | List loaded instances |
| GET | `/v1/instances/{instance}` | Instance metadata/status |
| GET | `/v1/instances/{instance}/health` | Health/readiness |
| GET | `/v1/instances/{instance}/capabilities` | Capability list |
| GET | `/v1/instances/{instance}/menu` | Probe menu |
| GET | `/v1/instances/{instance}/menu/{probe}` | One probe's schema |
| GET | `/v1/instances/{instance}/gate` | Gate version, reasons, rules |
| GET | `/v1/instances/{instance}/model` | Model metadata |
| GET | `/v1/instances/{instance}/golden` | Golden cases |
| GET | `/v1/instances/{instance}/config` | Redacted configuration |
| GET | `/v1/instances/{instance}/stats` | Counts |
| POST | `/v1/instances/{instance}/ask` | Ask a question |
| POST | `/v1/instances/{instance}/confirm/{token}` | Complete a HITL confirmation |
| POST | `/v1/instances/{instance}/probes/{probe}/run` | Typed probe execution |
| GET | `/v1/instances/{instance}/requests/{request_id}` | Retrieve a prior result |
| GET | `/v1/instances/{instance}/requests/{request_id}/envelope` | Retrieve its envelope |
| GET | `/v1/instances/{instance}/plans` | List plans |
| GET | `/v1/instances/{instance}/plans/{plan_id}` | One plan |
| POST | `/v1/instances/{instance}/plans/{plan_id}/apply` | Apply a proposed plan |
| POST | `/v1/instances/{instance}/plans/{plan_id}/undo` | Undo an applied plan |
| GET | `/v1/instances/{instance}/plans/{plan_id}/events` | Plan lifecycle |
| GET | `/v1/instances/{instance}/audit` | Audit rows |
| GET | `/v1/instances/{instance}/audit/verify` | Verify the chain |
| GET | `/v1/instances/{instance}/audit/{event_id}` | One audit row |
| GET | `/v1/instances/{instance}/refusals` | Recent refusals |
| POST | `/v1/instances/{instance}/reload` | Reload menu/config (mutating) |
| GET | `/v1/instances/{instance}/metrics` | Prometheus-style metrics |
| GET | `/openapi.json` | OpenAPI 3.1 document (no auth) |
| GET | `/docs` | HTML reference (no auth) |

`/v1/instances/{instance}/health` runs the instance's first trigger inside the
readiness budget, `?timeout_s=` (default 10, clamped to 1–120). A gate refusal
counts as ready — the runtime refused, it is not down. When a live backend is
slower than the budget (a cloud API on a cold start), health answers `200`
with `"degraded": true` instead of 503: the menu, gate and model are loaded
and cached answers still work.

Plugin probes appear in `/v1/instances/{instance}/menu` and in the
probe-level OpenAPI document exactly like core probes; plugin model providers
are selected at server start (`serve --model-provider`). API audit rows for a
plugin probe include `plugin`, `plugin_version` and `plugin_digest`. There is
no API route that installs or enables a plugin: plugin management is an
operator action on the host.

## Ask

```bash
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"question":"is the estate healthy",
       "options":{"include_envelope":true,"max_results":10}}' \
  http://127.0.0.1:9998/v1/instances/plasma-estate/ask
```

```json
{"ok": true, "request_id": "req_...", "instance": "plasma-estate",
 "probe": "health", "mode": "deterministic", "refusal_reason": null,
 "results": [{"healthy": true}], "gate_version": 1,
 "menu_version": "272811b192f4", "duration_ms": 12}
```

An answer may also carry `probe_cached: true` (served from the
`(probe, args)` result cache rather than a repeat of the same question) and
`truncated` when a row/byte cap trimmed the payload. An `invalid_arguments`
refusal additionally carries the attempted call under `invalid_arguments`.

A refusal is `422` with `ok: false`, `code: "refused"`, the bare
`refusal_reason`, and the gate/menu versions. The reason is never translated
into a guess. The four reasons are `no_probe_matches`, `action_intent`,
`dropped_filter` and `low_coverage` (plus the other gate tokens documented in
the [reference](reference.md)).

## Probes

```bash
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"args":{"host":"WS1"}}' \
  http://127.0.0.1:9998/v1/instances/plasma-estate/probes/health/run
```

- Unknown probe → `404`; invalid/missing/extra args → `400`.
- Long row lists are capped (200 by default, `NEURALOSD_MAX_ROWS`) and the
  serialized answer is byte-capped (1 MiB by default,
  `NEURALOSD_MAX_RESULT_BYTES`); a capped response carries `truncated` with
  `rows_total`/`rows_returned` and, when the byte ceiling trimmed it,
  `bytes_total`/`bytes_returned`.
- When the instance recorded result-shape fingerprints
  (`neuralosd shapes --record`), the per-instance OpenAPI publishes them as
  the `results` schema, so codegen clients get types from what the probe
  actually returns.
- A `confirm=True` probe returns `409` from `/run`; ask it through `/ask`,
  which returns `409` with a `confirm_token` for `/confirm/{token}`.
- The probe executes through the same data layer; PII masking and
  JSON-normalisation apply.

## Plans

Plans are the actuation journal: `proposed` (dry-run) → `applied` → `undone`.
`apply` requires `proposed`; `undo` requires `applied`; everything else is
`409`. A proposed plan older than `--plan-ttl` is `410`. `apply`/`undo` are
serialized per instance and accept `Idempotency-Key`; a repeated key returns
the same result with `"replayed": true`. The API never auto-applies.

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" \
  -H 'Idempotency-Key: approval-42' -H 'Content-Type: application/json' \
  -d '{"reason":"operator approved"}' \
  http://127.0.0.1:9998/v1/instances/plasma-estate/plans/p_01H.../apply
```

`dry_run: true` returns `would_apply`/`would_undo` without a transition and
is allowed in read-only mode.

## Maintenance and operator endpoints

A **fixed allowlist** of typed operations — never a generic shell. Reads are
allowed in `--read-only`; anything that writes (`golden/run`,
`shadow/{name}/evaluate`, `shadow/{name}/promote`, `mothball` with
`apply=true`, `GET synonyms` — it writes its proposal file, `synonyms/apply`,
`calibrate`, `snapshot`, `reload`) is refused with `403`. Dry-runs (plan
`apply` with `dry_run=true`, `mothball` without `apply`) remain allowed.

| Method | Path | Function |
|---|---|---|
| GET | `/v1/instances/{instance}/lint` | Trigger-collision lint (`?top=8`) |
| GET | `/v1/instances/{instance}/gaps` | Mine refused/partial questions from the ask ledger, clustered |
| POST | `/v1/instances/{instance}/golden/run` | Replay the golden bank in the self-test ledger |
| GET | `/v1/instances/{instance}/shadow` | Shadowed-metric report |
| POST | `/v1/instances/{instance}/shadow/{name}/evaluate` | Evaluate one shadowed metric against its oracle |
| POST | `/v1/instances/{instance}/shadow/{name}/promote` | Promote after agreement (`min_agreement`, `min_runs`, `max_age_days`) |
| POST | `/v1/instances/{instance}/mothball` | Demote stale probes; `{"age_days":180,"apply":false}` |
| GET | `/v1/instances/{instance}/synonyms` | Propose synonym triggers from refusals |
| POST | `/v1/instances/{instance}/synonyms/apply` | Apply approved proposals (`{"proposals":[…]}` or the saved proposal file) |
| POST | `/v1/instances/{instance}/calibrate` | Fit refusal thresholds from the golden/trap banks; reloads the instance |
| GET | `/v1/instances/{instance}/catalog` | `CATALOG.md` (or generated Markdown) |
| GET | `/v1/instances/{instance}/openapi` | The probe-level OpenAPI document |
| GET | `/v1/instances/{instance}/slo` | Refusal SLO (`window_hours`, `max_refusal_rate`, `min_asks`) |
| GET | `/v1/instances/{instance}/snapshots` | Pinned observation snapshots |
| POST | `/v1/instances/{instance}/snapshot` | Pin a snapshot (`{"label":"q3"}`) |
| GET | `/v1/system/backends` | BoxLite/Microsandbox availability |
| GET | `/v1/system/doors` | Registered sandbox doors |
| POST | `/v1/instances/{instance}/mesh/discover` | Discover mesh peers matching a question |
| POST | `/v1/instances/{instance}/mesh/preflight` | Signed local would-you-answer preflight |
| POST | `/v1/instances/{instance}/mesh/delegate` | Delegate a question to a named peer |

Mesh endpoints are **off by default**: start with `--allow-mesh` to enable
them, and configure the gateway through `REACTORPRO_GATEWAY_URL` or the
request's `gateway`. Delegation respects the mesh trust policy and loop/hop
limits. `deploy` and `door` remain CLI-only: publishing ports and creating
sandboxes from a web API is a different blast-radius class.

## Errors

```json
{"ok": false, "code": "not_found", "error": "unknown instance: x",
 "request_id": "req_..."}
```

Codes: `unauthorized`, `forbidden`, `not_found`, `invalid_request`,
`refused`, `conflict`, `gone`, `timeout`, `internal`. Every response carries
`X-Request-Id`; the body carries `request_id` except `/openapi.json`,
`/docs` and `/metrics`.

## Multi-instance

`--instance-dir` is repeatable; the directory basename is the instance name:

```bash
neuralosd serve --instance-dir ~/neuralos-instances/plasma-estate \
                --instance-dir ~/neuralos-instances/finance --port 9998
```

Each instance has its own menu, plans, audit and model. Unknown instance →
`404`. (The legacy `--instances-dir` / `/{name}/ask` mode still exists for
backwards compatibility.)

## Deployment

A minimal systemd unit:

```ini
[Unit]
Description=neuralOSd API
After=network.target

[Service]
ExecStart=/usr/local/bin/neuralosd serve \
  --instance-dir /srv/neuralos/plasma-estate \
  --host 127.0.0.1 --port 9998 --api-key-file /etc/neuralos/api-keys \
  --read-only
Environment=NEURALOSD_SERVE_API_KEY=
Restart=on-failure
User=neuralos

[Install]
WantedBy=multi-user.target
```

Put TLS or an authenticating proxy in front, keep `--read-only` until the
plan workflow is approved, and rotate keys with `--api-key-file`.

## CLI equivalents

| API | CLI |
|---|---|
| `GET /v1/instances/{i}/menu` | `neuralosd openapi <menu>` |
| `GET /v1/instances/{i}/golden` | `neuralosd golden --dir` |
| `GET /v1/instances/{i}/gate` | `neuralosd doctor` / `neuralosd docs reference` |
| `GET /v1/instances/{i}/audit` | `neuralosd audit` / `neuralosd scrub` |
| plans apply/undo | `neuralosd actuate --apply/--undo` |
| `POST /ask` | `neuralosd ask` |
| `POST /probes/{p}/run` | typed probe call via the SDK |


---

## Agent loops, validation and response shaping (3.11.41)

### Validation and compact discovery

- `POST /v1/instances/{instance}/validate` — body `{"question": ...}` or
  `{"probe": ..., "args": {...}}`; validates without executing/auditing.
- `GET /v1/instances/{instance}/menu?detail=compact|full` — compact profiles
  (short descriptions, required args only, first 3 triggers, write/confirm).
- `GET /v1/instances/{instance}/capabilities` — machine-readable capability
  summary.

### Shaping on `POST /v1/instances/{instance}/ask`

Accepted at top level, inside `options`, or (except `fields`) as query
parameters: `detail=auto|compact|full`, `fields`, `limit`, `cursor`,
`explain_cost`. Responses may include `truncated: {why, next_cursor, total}`
and `cost` (`latency_ms`, `rows`, `result_bytes`, `cached`, `mode`, `probe`).
Refusals (`422`) include the actionable `refusal` contract.

### Agent-loop endpoints

| Method & path | Purpose |
|---|---|
| `GET/POST .../agent/plan(s)` | list/create+validate plans |
| `GET .../agent/plans/{plan_id}` | fetch a stored plan |
| `POST .../agent/plans/{plan_id}/edit` | create a new edited plan version |
| `POST .../agent/plans/{plan_id}/approve` | approve/reject a plan (`approve` boolean, `by`, `note`) |
| `POST .../agent/plans/{plan_id}/run` | start a run from an approved plan |
| `GET/POST .../agent/runs` | list/start durable runs (`wait`, `idempotency_key`) |
| `GET .../agent/runs/{run_id}` | run timeline/steps/usage/approvals |
| `GET .../agent/runs/{run_id}/events` | lifecycle events (`format=json|ndjson|sse`, `after`) |
| `GET .../agent/runs/{run_id}/wait` | long-poll (`timeout_ms` ≤ 60000) |
| `POST .../agent/runs/{run_id}/cancel` | cancel; requires `X-Run-Token` or body `run_token` |
| `POST .../agent/runs/{run_id}/resume` | resume from checkpoint (`wait`); requires run token |
| `GET .../agent/approvals` | list approvals (`status=pending|approved|rejected|expired`) |
| `GET .../agent/approvals/{token}` | inspect one approval (masked payload) |
| `POST .../agent/approvals/{token}/decide` | approve/reject (`approve` boolean required) |
| `GET .../agent/tools` | task-scoped tool bundle (`names`, `detail=compact|full`, token estimate) |
| `GET .../agent/trace` | sanitized trace export (`run_id`, `limit`); tokens/secrets/PII redacted |
| `GET .../agent/explain/{ident}` | explain run/plan/approval/audit id with refusal contract |

Plan specs accept `tools` (task-scoped probe allow-list), `callback_url`
(async approval webhook), and `approval_ttl` (1–86400 s, default 300).
`Idempotency-Key` on run creation and `/ask` is durable in the SQLite loop
store. Plans needing approval return `409 plan_not_approved` until approved;
write capability is required (`403 write_capability_required`) and read-only
API mode refuses mutating agent routes.

### Multi-instance server (`neuralosd serve --instances-dir DIR`)

- `GET /capabilities?q=&detail=compact|full&limit=&instance=` — cross-instance
  catalog/search with `instance` + `role` provenance.
- `GET /{instance}/capabilities` — per-instance catalog.
- `POST /ask` — `{"question": ..., "instance": "name"}` routes with
  `provenance`; without `instance` fans out and returns `answers`,
  `provenance`, `answered`, `selected`.
- `POST /validate` — validate across instances or for one `instance`.

All routes require the server auth token (`Authorization: Bearer` or
`X-API-Token`); `X-NeuralOS-Role` preserves per-instance RBAC and unknown
roles return `403`.

See [Agent Loops](agent-loops.md) for step schema, guardrails, budgets and
examples.


---

## Freshness, timestamps, summary, cache/timeout and fleet health (3.11.42)

- **Freshness fields:** `POST /ask` and `POST /v1/instances/{instance}/ask`
  pass through `data_as_of`, `freshness` (`state` fresh/stale/unknown,
  `age_seconds`, `max_age_s`, `checked_at`), `verification.freshness_gate`
  (passed/stale/unknown; `results_gate` semantics unchanged), `summary`,
  `headline`, `warnings`, `timeout`, `suggestions`, UTC ISO-8601 Z fields
  (`ts_utc`, `checked_utc`, `checked_at`, `cached_at`) and `audit`
  (`{seq, hash}` ledger reference).
- **Per-probe cache TTL:** `@probe(cache_ttl_s=...)` bounds the ask cache for
  that probe. A repeated identical ask within TTL returns `cached: true`,
  `cached_at`, `checked_at` and `age_s`; `cache_ttl_s=0` disables caching.
- **Per-probe timeout:** `@probe(timeout_s=...)`, `router.json`
  `probe_timeout_s` or `NEURALOSD_PROBE_TIMEOUT_S` (default 60 s) returns a
  clean `200` envelope with `mode: "deterministic-error"`, `timeout: true`
  and `latency_ms` instead of blocking; the server remains healthy. Request
  `timeout_ms` 504 behavior is unchanged.
- **Refusal suggestions:** `422` refusal responses include up to 3
  `suggestions` (`probe`, `description`, `score`, `trigger_hint`) for
  `no_probe_matches`, `below_floor` and `low_coverage`; never arguments or
  values.
- **Fleet health:** `GET /v1/instances` and `GET /v1/instances/{instance}`
  add `probe_count`, `health` (fresh/stale/unknown), `data_as_of`,
  `freshness` and `last_checked_at` from cache/audit evidence.
- **OpenAPI:** `components.schemas.Freshness`, `AuditRef`, `Suggestion` and
  the extended `Envelope`/`AskResponse`/`Instance` schemas document all new
  fields; per-probe OpenAPI operations include `x-neuralos-freshness`,
  `x-neuralos-cache-ttl-s` and `x-neuralos-timeout-s`.


---

## Cache correctness, refresh, timeouts and stale policy (3.11.43)

- **Cache identity and code hash:** ask cache entries carry `code_hash`
  (SHA-256 of the instance's probe Python sources, also in the cache key and
  every envelope/refusal), `host` (`socket.gethostname()` or
  `NEURALOSD_CACHE_HOST`) and `instance_path_hash`. Editing a probe file
  changes `code_hash` and makes the entry a miss even when `menu_version` is
  unchanged; a cache file copied from another host/instance path is ignored
  and re-executed. Legacy entries without these fields still load.
- **Forced refresh:** `POST /v1/instances/{instance}/ask` and legacy
  `POST /ask` accept `{"refresh": true}` in the body, `options.refresh: true`
  on `/v1`, or `?refresh=1`. The probe re-runs (bypassing ask and probe-result
  caches) and the fresh answer updates the cache.
- **Stale cache refresh:** on a cache hit the server re-evaluates freshness
  against the current time; if it is `stale`, the default
  `cache_when_stale=refresh` policy re-executes the probe instead of returning
  stale data. Configure `NEURALOSD_CACHE_WHEN_STALE=serve` (or `router.json`)
  to serve the cached answer marked `freshness.state: "stale"` /
  `freshness_gate: "stale"`.
- **Cache metadata consistency:** live answers carry `cached: false`; cache
  hits carry `cached: true`, `cached_at`, `checked_at` and integer `age_s`
  identically in CLI ask, `POST /ask` and `POST /v1/.../ask`. `/ask` and
  `/v1` pass through the same `freshness`, `data_as_of`, `verification`,
  `audit`, `warnings`, `timeout`, `cached`, `cached_at`, `age_s` and
  `code_hash` fields.
- **Timeout enforcement:** per-probe timeouts (`ProbeMeta.timeout_s`, router
  `probe_timeout_s`/`NEURALOSD_PROBE_TIMEOUT_S`, default 60 s) apply to ask,
  HTTP ask, typed `POST .../probes/{probe}/run` (returns `504` with
  `{"timeout": true}`), `golden`, `eval --execute` and `shapes`. A timed-out
  ask returns the normal `200` deterministic-error envelope with
  `timeout: true`; timed-out answers are not cached. `eval --execute` reports
  `execute: "timeout"` and `summary.timeouts`; `--max-seconds` caps the whole
  battery; `--case-timeout` overrides the per-probe timeout.
- **Day grace:** `freshness` may declare `grace_s` for `kind: "day"`;
  yesterday's bucket stays fresh until local midnight + `grace_s`. Envelopes
  include `freshness.grace_s` and UTC ISO-8601 `freshness.grace_until` only
  when `grace_s > 0`.
- **Refuse-stale policy:** `--refuse-stale`, `NEURALOSD_REFUSE_STALE=1` or
  `router.json {"refuse_stale": true}` turns a stale freshness gate into a
  refusal: HTTP `422` with `ok: false`, `refusal_reason: "stale_data"`,
  `stale_probe`, and preserved `freshness`/`data_as_of`. Fresh answers are
  unaffected; default off preserves stale-but-answered behaviour. `stale_data`
  is listed by `GET /v1/instances/{instance}/gate` and in OpenAPI.
- **OpenAPI:** `code_hash`, `stale_probe`, `grace_s`, `grace_until`,
  `refresh`/`options.refresh` and `stale_data` are documented in
  `/openapi.json` (`Freshness`, `Envelope`, `AskRequest`, `AskResponse`);
  per-probe OpenAPI includes `x-neuralos-freshness.grace_s` when declared.
- **Fleet health:** `GET /v1/instances` re-evaluates freshness from the latest
  cache entry/audit row with the stored freshness contract (kind, timezone,
  grace window), so health moves fresh → stale without a new ask.


---

## Plugin API v2, enterprise endpoints and REST improvements (3.11.45)

### Plugin management routes

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/plugins` | Plugin inventory across loaded instances |
| GET | `/v1/instances/{instance}/plugins` | Configured + loaded plugins (`?kind=`, `?enabled=`) |
| GET | `/v1/instances/{instance}/plugins/{plugin}` | Plugin detail: manifest metadata, capabilities, health, config schema |
| GET | `/v1/instances/{instance}/plugins/{plugin}/health` | Loaded/process health |
| POST | `/v1/instances/{instance}/plugins/{plugin}/reload` | Reload bundle (mutating) |
| PATCH | `/v1/instances/{instance}/plugins/{plugin}` | Update `enabled`, `quarantined`, `config` (schema-validated) then reload |
| DELETE | `/v1/instances/{instance}/plugins/{plugin}` | Disable a plugin (mutating) |
| GET | `/v1/instances/{instance}/sbom` | CycloneDX-style plugin SBOM |
| GET | `/v1/instances/{instance}/compliance` | Compliance evidence pack |
| POST | `/v1/instances/{instance}/legal-hold` | Set/clear `{enabled, reason, by}` retention legal hold |

All mutating plugin routes return `403 forbidden` in `--read-only` mode.
Plugin inventory rows include `name`, `version`, `path`, `loaded`, `enabled`,
`quarantined`, `plugin_api`, `runtime`, `sandbox`, `kinds_declared`,
`kinds_registered`, `permissions`, `depends_on`, `signature`, `digest`,
`capabilities`, `health`, `config_schema` and `source`.

### Enterprise capabilities over HTTP

- **Auth providers:** plugin `auth_provider` implementations authenticate
  requests when no static API key matches; trusted-proxy SSO headers (e.g.
  `X-Auth-Request-User`/`-Groups`/`-Tenant`) can authenticate without a bearer
  token. Static keys and constant-time comparison are unchanged.
- **Tenants & RBAC:** `tenant_resolver` plugins resolve the request tenant
  from identity or trusted headers; tenants scope ask/result cache keys and
  are recorded on API and ask audit rows with `subject` and `role`. Identity
  roles bind the existing role ACL.
- **Rate limits:** `serve --rate-limit N --rate-window S` returns
  `429 rate_limited` with `Retry-After` and `X-RateLimit-Limit/Remaining` per
  key+tenant; `/healthz` is never throttled.
- **Audit/export/policy:** exporter plugins receive every masked audit row;
  policy engines and validators apply to read and write probes (write probes
  are vetoed before a plan/confirmation is minted); notifiers/approval
  channels receive `write_pending` and `write_applied`.
- **Legal hold:** `POST /v1/instances/{instance}/legal-hold` writes or clears
  `legal_hold.json`; `audit_bundle.prune` skips pruning/archiving while held.

### REST correctness

- Supported methods: `GET`, `POST`, `PATCH`, `PUT`, `DELETE`, `HEAD`,
  `OPTIONS`. A wrong method on an existing path returns `405` with an `Allow`
  header (`method_not_allowed`); `OPTIONS` returns `204` with `Allow`.
- Strong `ETag` on `/v1/instances`, `/v1/instances/{instance}`,
  `.../menu`, `.../plugins`, `.../plugins/{plugin}`; `If-None-Match` returns
  `304`. `HEAD` returns headers without a body.
- Error bodies retain `ok`, `code`, `error`, `request_id` and add
  RFC 7807-style `type`, `title`, `status`, `detail`. `401` adds
  `WWW-Authenticate: Bearer`; `429` adds `Retry-After`. Responses carry
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Cache-Control: no-store`.
- Ask responses add `plugin_effects` (recorded middleware/transformer actions)
  and `lineage` (probe, plugin version/digest, menu_version, code_hash, role,
  tenant, effects). OpenAPI documents all new routes, schemas and codes.
