## 3.12.1 — docs map, lint quality gate and source cleanup

- **Documentation navigation:** new [Start here](start-here.md) documentation
  map with role-based reading paths (new user, instance builder, operator,
  evaluator, write-agent author, plugin author, embedder, auditor), a
  60-second mental model and install verification commands; added to the docs
  site navigation.
- **Quality gate:** CI now installs and runs `ruff check --select F,E9
  src/neuralosd` on every push/PR, preventing
  undefined names, duplicate imports, dead local variables and similar
  pyflakes-grade regressions.
- **Source cleanup:** resolved all 95 outstanding pyflakes-grade findings
  (unused imports, placeholder-less f-strings, dead variables and duplicate
  imports) across the runtime while keeping intentional module exports and
  guarded optional dependency imports explicit.
- **Tests:** full suite unchanged and green; docs/help tests pass.

## 3.12.0 — security and state-machine hardening review

Overall code review and security pass across plugins, writes, agent loops, the
HTTP API and URL handling. Fail-closed by default; every fix has a regression
test.

- **Plugins fail closed:** middleware `veto` errors refuse with
  `plugin_error:<stage>`; validator exceptions refuse with
  `plugin_validator_error`; policy-engine exceptions refuse with
  `policy_engine_error`; policy-hook exceptions refuse reads and writes with
  `policy_error`; result-transformer exceptions refuse the answer with
  `plugin_transform_failed` instead of serving untransformed (potentially
  unredacted) data. `plugin_effects` records the failing plugin.
- **Plugin cache correctness:** a plugin fingerprint now covers manifest
  identity/kinds, code tree digest and effective resolved config. It is mixed
  into ask/result cache keys, stored in cache entries and checked on load, so
  a tightened policy/redaction/config can never be bypassed by an older
  cached answer. Editing a plugin's code or config invalidates old entries.
- **Plugin loading security:** `tree_digest` rejects symlinks anywhere in a
  plugin tree; plugin modules compile the current source instead of trusting
  stale `__pycache__`; a failed registration rolls back registry mutations and
  shuts down any already-started process plugins; `Registry.add` is
  transactional; the widget validation error no longer raises `NameError`.
- **Process plugins:** `env_read` accepts a single string as well as a list or
  `*`; init `probes`/`providers`/`capabilities` types are validated and a bad
  registration kills the child process; webhook/exporter plugins validate
  `http(s)` URLs and reject CRLF/NUL headers.
- **Writes state machine:** `undo` now receives the stored masked apply args
  for outcome verification, and an `undo` callable exception is journaled and
  returned as an error while the plan stays applied. TTL expiry uses the
  latest plan row (`plan_expires_at`, `plan_diff`, `gc_plans`, re-plan);
  `list_plans` reports `expired`; an exception acknowledgement only covers
  rows recorded up to the ack timestamp so later exceptions stay open.
- **Agent loop state machine:** `decide_approval` is serialized, atomic and
  refuses to resume a run that is no longer `waiting_approval` (cancelled or
  terminal runs can never be resurrected); `_spawn` prevents duplicate
  concurrent execution; `_execute` ignores terminal/running runs.
  `upsert_step` rejects unknown field names before SQL construction (no SQL
  injection via kwargs); malformed `depends_on` entries produce a validation
  error instead of an uncaught `ValueError`; approval callbacks use
  `require_http_url`.
- **HTTP API:** plugin PATCH/DELETE configuration updates are transactional —
  a reload failure restores the previous `plugins.json` and reloads the old
  configuration, returning 400; unexpected 500s log details server-side and
  return a generic message; unread request bodies are drained or the
  connection closed (keep-alive desync fix); broken-pipe writes no longer
  raise; tenant identifiers and legal-hold fields are validated; rate-limit
  bucket map is pruned.
- **URL and hygiene:** remaining URL entry points (synapse gateway, update
  fetcher, boxlite REST) validate `http(s)` URLs; SHA-1 usages are marked
  `usedforsecurity=False`; dead variables and duplicate imports removed.
- **Tests:** new `tests/test_3_12_0_review.py` covers every fix above
  (16 tests); full suite 2522 passed, 3 skipped.

## 3.11.45 — plugin API v2, enterprise capabilities and REST overhaul

- **Plugin API v2:** manifest schema `/2` (with `/1` compatibility) and
  plugin_api `"2"` (accepting `"1"`); 21 kinds adding transformer, validator,
  retriever, auth_provider, secret_provider, cache_store, state_store,
  notifier, approval_channel, exporter, tenant_resolver, widget, adapter,
  policy_engine and sandbox_runtime; permissions validation and capability
  checks (`secrets`, `state`); `depends_on` topological ordering with
  missing/cycle errors; `scopes`/`tags`/`sandbox`; layered config with
  `config_schema` validation and `$secret` resolution; bundles/profiles;
  disabled/quarantined skip; PluginContext v2 registration methods, middleware
  and event hooks.
- **Middleware pipeline:** ordered observe/transform/veto middleware at named
  stages plus retriever/validator/policy-engine/transformer integration in
  Router.ask; transformers run before masking/caps; validators and policy
  engines veto reads and writes before plans are minted; every effect is
  recorded in `plugin_effects` and `lineage` (probe, plugin version/digest,
  menu_version, code_hash, role, tenant, effects). Hard invariants preserved:
  vetoes only add refusals, transformers cannot create results or bypass the
  gate/audit chain.
- **Process protocol v2:** init negotiates `protocol: "2"` and capabilities;
  `health`, `reload_config`, `event` and generic `call` methods; `env_read`
  allowlist for process environment; protocol v1 plugins still work.
- **Enterprise helpers (`neuralosd.plugins.enterprise`):** static/hashed/
  trusted-proxy-header auth providers, header tenant resolver, JSON
  policy-as-code engine, env/mapping secret providers, memory/file cache and
  state stores, recording/webhook notifiers, approval webhook channel, JSONL/
  WORM/HTTP audit exporters, redact transformer, required-field validator,
  weighted retriever. `examples/plugins/enterprise-suite` reference plugin.
- **Live enterprise controls:** API auth providers (including SSO headers
  without bearer token), tenant resolver with tenant-scoped cache keys and
  audit `tenant`/`subject`/`role`, per-key/tenant rate limits
  (`serve --rate-limit/--rate-window`, 429 + Retry-After), exporter plugins
  receiving masked audit rows, notifier/approval channel `write_pending` and
  `write_applied` events, plugin cache_store backing Router ask cache,
  state_store wired to context, legal hold blocking retention pruning and
  compliance evidence pack (`compliance` CLI/API with ask/API audit chain
  verification, SBOM summary, refusal and attribution stats). ContextVars now
  propagate through timeout worker threads for attribution correctness.
- **Lifecycle/supply chain:** lockfile v2 (`neuralosd.plugins.lock/2`) with
  per-file hashes/kinds/runtime/permissions/dependencies; `plugin sbom`,
  `plugin verify`, `plugin conformance`, `plugin reload`,
  `plugin quarantine`/`unquarantine`; `plugin new` scaffolds every kind;
  `plugin test` uses conformance checks; `plugin lock` JSON includes v2
  metadata; hot reload preserves operator-attached hooks while swapping
  plugin-derived hooks.
- **REST overhaul:** methods GET/POST/PATCH/PUT/DELETE/HEAD/OPTIONS; 405
  `method_not_allowed` with `Allow`; OPTIONS `204` + `Allow`; strong ETag on
  instances/menu/plugins + `If-None-Match` 304; HEAD without body; additive
  RFC 7807-style error fields (`type`, `title`, `status`, `detail`) and
  `WWW-Authenticate`/`Retry-After`; security headers; plugin CRUD/reload/
  health routes, `/v1/plugins`, `/sbom`, `/compliance`, `/legal-hold`;
  OpenAPI schemas (`Plugin`, `PluginList`, `PluginPatchRequest`,
  `LegalHoldRequest`, `SBOM`, `Compliance`, new error codes, envelope
  `plugin_effects`/`lineage`).
- **Tests:** new `tests/test_plugin_v2_enterprise.py` (27 tests) covering
  manifest/config/registry v2, enterprise helpers, dependency/bundle/
  quarantine lifecycle, plugin cache/state stores, transformer/validator/
  middleware/policy/retriever pipeline, process protocol v2 + env grants,
  lock v2/SBOM/verify/conformance/scaffolds, REST plugin lifecycle, ETag/
  HEAD/OPTIONS/405/problem errors, auth/tenant/audit attribution, rate
  limits, legal hold/pruning, compliance CLI and secret/SSO/write-policy
  integrations; updated obsolete plugin_api compatibility assertion. Full
  suite: 2490 passed, 3 skipped. See docs/plugins.md, docs/api.md and
  docs/cli.md.

## 3.11.44 — components update (boxlite)

- Automated component snapshot release from the upstream auto-update workflow
  (boxlite component drift); no runtime code changes. The plugin API v2 and
  REST overhaul shipped in 3.11.45.

## 3.11.43 — cache correctness, refresh, timeouts, timestamp hygiene, day grace, stale policy

- **T1 probe-source fingerprint:** Router computes `code_hash` (SHA-256 over
  the instance's sorted `*.py` sources, excluding caches/audit/backups/
  scaffolding; mtime/size cached). `code_hash` is in the ask cache key, every
  cache entry, the probe-result cache key and the envelope. An entry whose
  fingerprint differs from the current code is a miss and the probe is
  re-executed even when `menu_version` is unchanged. The probe loader compiles
  the current `probes.py` source directly so a same-second/same-size edit
  cannot execute stale `__pycache__` bytecode. Legacy entries without
  `code_hash` still load.
- **T2 forced refresh + stale-cache refresh:** `neuralosd ask --refresh`
  (alias `--no-cache`) and HTTP `{"refresh": true}` / `options.refresh` /
  `?refresh=1` bypass ask and probe-result caches and update the cache. Cache
  hits re-evaluate freshness with the injectable clock; a re-evaluated
  `stale` state triggers automatic probe re-execution by default
  (`cache_when_stale=refresh`), or serves the cached answer marked stale under
  `cache_when_stale=serve` (`NEURALOSD_CACHE_WHEN_STALE` / `router.json`).
- **T3 host + instance-path cache identity:** cache entries carry `host`
  (`socket.gethostname()` or `NEURALOSD_CACHE_HOST`) and
  `instance_path_hash` (16 hex of SHA-256 of the real config/state path).
  Reading ignores entries from another host or instance path and re-executes;
  new entries are labelled with the current identity and foreign entries are
  evicted on the next write. Legacy entries without these fields still load.
- **T4 timeout enforcement everywhere:** per-probe timeouts
  (`ProbeMeta.timeout_s` > router `probe_timeout_s`/`NEURALOSD_PROBE_TIMEOUT_S`
  default 60 s, plus per-call overrides) now apply in ask, HTTP serve ask and
  typed probe runs (`504`, `timeout: true`), `golden`, `eval --execute` and
  `shapes`. Golden prints a clear `TIMEOUT  '<q>' -> <probe> [...]` line,
  continues later cases, counts `summary.timeouts` and exits 1; eval reports
  `execute: "timeout"`, `timeout: true`, `summary.timeouts` and fails the
  report; shapes reports `status: "timeout"` and exits 1. New
  `--max-seconds` (overall) and `--case-timeout` flags on golden/eval, and
  `--case-timeout` on shapes; `--max-seconds` also bounds per-case execution.
  Documentation explains precedence and interaction with probe-owned
  subprocess timeouts.
- **T5 timestamp hygiene:** SDK `normalize_timestamps(value, tz=...)`
  recursively rewrites naive timestamp tokens in strings/dicts/lists/tuples to
  ISO-8601 with an explicit offset, preserves aware timestamps/date-only
  values, never mutates input, and requires an explicit timezone (missing,
  blank or invalid raises `ValueError`). Added
  `examples/probes/db_time.py` and bundled
  `templates/probes/db_time.py` showing `fetched_utc`/`db_now` DB-helper
  normalization. `neuralosd lint` on an instance directory/probe file gains a
  source-aware `naive_timestamp` check (naive literal timestamps and
  `.strftime`/f-string datetime formats without `%z`/`%Z`, file path + line)
  and exits 1 on findings; clean normalized probes produce no warnings.
- **T6 day-granularity grace window:** optional `grace_s` on `kind: "day"`
  freshness (`@probe(freshness=...)`, `_freshness`, `freshness_from_days`,
  `require_fresh_day`, `assert_day_is_today`) keeps yesterday's bucket fresh
  until local midnight + `grace_s` (e.g. Africa/Lagos 00:10 with
  `grace_s=1800` fresh; 00:45 stale; default 0 unchanged). Envelopes add
  `freshness.grace_s` and UTC ISO-8601 `freshness.grace_until` only when
  `grace_s > 0`. `Router(clock=...)` accepts an injectable aware clock (naive
  rejected) used for freshness/cache re-evaluation and check times; helpers
  accept aware `now`.
- **T7 optional core stale policy:** `--refuse-stale` on ask/serve,
  `NEURALOSD_REFUSE_STALE=1`, `router.json {"refuse_stale": true}` or
  `Router(refuse_stale=True)` turns a stale freshness gate into a refusal
  envelope with additive `refusal_reason: "stale_data"`, `mode: "refused"`,
  `probe: null`, `results: null`, `stale_probe`, and preserved
  `freshness`/`data_as_of`; CLI exits 2, HTTP `/ask` and `/v1` return 422.
  Fresh answers unaffected; default off unchanged. `stale_data` added to
  `REFUSAL_REASONS`, agentic suggestions (`retry`/`refresh_data_source`) and
  OpenAPI; core hook documented for deployment shims/proxies.
- **T8 envelope/API consistency, OpenAPI, fleet health:** top-level
  `cached` boolean on live and cached answers, `cached_at`, `checked_at`,
  `age_s` consistent on cache hits in CLI and HTTP; `/ask` and
  `/v1/instances/{instance}/ask` pass the same freshness, `data_as_of`,
  `verification`, `audit`, `warnings`, `timeout`, `cached`, `cached_at`,
  `age_s`, `code_hash` and `stale_probe` fields. OpenAPI regenerated with
  `code_hash`, `stale_probe`, `grace_s`, `grace_until`, `refresh` and the
  `stale_data` refusal description; probe OpenAPI exposes `grace_s`. Fleet
  health (`instances --health`, `GET /v1/instances`) re-evaluates freshness
  from latest cache/audit evidence using stored `freshness_contract`
  (persisted to audit rows) including grace fields. All `--help` topics,
  `docs/freshness.md`, `docs/api.md`, `docs/cli.md`, `docs/reference.md`,
  README and the docs site updated.
- **Tests:** new `tests/test_round2_cache_timeout.py` (25 tests) covering
  T1–T8: code-hash edit/cache miss, refresh (CLI/HTTP/router/auto-stale),
  host/path identity + legacy cache, golden/eval/shapes timeouts and CLI
  flags, `normalize_timestamps` + lint source check, frozen-clock day grace,
  refuse-stale CLI/HTTP/router.json, CLI/HTTP consistency, OpenAPI fields and
  fleet health re-evaluation, max-seconds caps and probe-run timeouts. Full suite: 2463 passed, 3 skipped. See
  docs/freshness.md.

## 3.11.42 — freshness, timestamps, summaries, HTTP cache/timeout, fleet health, audit linkage

- **T1 freshness contract:** `ProbeMeta.freshness`/`@probe(freshness=...)`
  and reserved row-level `_freshness` (`data_as_of`, `max_age_s`, optional
  `kind`/`timezone`) are extracted and stripped from public results. Envelopes
  add `data_as_of`, `freshness {state: fresh|stale|unknown, age_seconds,
  max_age_s, checked_at}`, and `verification.freshness_gate`
  (`passed|stale|unknown`) without changing `results_gate`. Day contracts
  compare local calendar days; timestamp contracts without a threshold stay
  unknown; every answer carries a checked_at UTC Z.
- **T2 today-probe helpers & fixture:** SDK helpers `freshness_from_days`,
  `freshness_from_timestamp`, `require_fresh_day` (`on_stale=mark|raise`),
  `assert_day_is_today`, `StaleDataError`; `examples/probes/availability_today.py`
  (and bundled template) mirrors the AIOP3 rolling-log shape and marks stale
  data with `data_as_of`; generator probe imports/uses the helpers.
- **T3 timezone normalization:** UTC ISO-8601 `Z` timestamps alongside legacy
  numeric `ts`: `ts_utc`, `checked_utc`, `checked_at`, `cached_at`,
  `freshness.checked_at`, API/ask audit `ts_utc`; `iso8601(dt)` refuses naive
  datetimes; naive timestamps in probe results produce additive `warnings`
  and are reported by `neuralosd shapes`.
- **T4 summary/headline:** reserved `_summary {text ≤240, headline}` promoted
  to top-level `summary`/`headline`, stripped from results, PII-masked in
  responses and storage; OpenAPI schemas expose the fields.
- **T5 HTTP cache/timeout/freshness:** `ProbeMeta.cache_ttl_s` bounds ask and
  result caches per probe (0 disables); cache hits add `cached_at`, `age_s`,
  recomputed freshness and UTC check times. Per-probe `timeout_s` with router
  config/env default 60 s returns a clean `deterministic-error` envelope with
  `timeout: true`, `latency_ms`, error result; both `/ask` and `/v1/.../ask`
  pass all new fields through; OpenAPI documents schemas/extensions.
- **T6 refusal suggestions:** up to 3 `{probe, description, score,
  trigger_hint}` near-misses on `no_probe_matches`/`below_floor`/
  `low_coverage` (fuzzy read-probe fallback when retrieval is empty), never
  arguments/values; dry-run/--explain and API refusal contract include them;
  reason enum unchanged.
- **T7 fleet health/freshness:** `neuralosd instances [--health] --json` and
  `GET /v1/instances` return per-instance name, path, menu_version,
  probes/probe_count, health, data_as_of, freshness, last_checked_at from
  cache/audit evidence (re-evaluated against now); `--health` loads live
  instances.
- **T8 audit linkage:** ask audit rows gain `seq`, `hash` (chained
  `sha256(prev + canonical row)`) and `ts_utc`; envelopes carry matching
  `audit {seq, hash}` only when the append succeeds; duplicate `_audit` calls
  for the same `ask_id` are idempotent (one ledger row per ask).
- **Tests:** new `tests/test_freshness_envelope_upgrades.py` (23 tests) covering
  T1–T8, AIOP3 stale/fresh fixture, HTTP cache TTL/timeout/freshness,
  suggestions, fleet CLI/API health, audit linkage/idempotency, backwards
  compatibility and OpenAPI; updated `tests/test_shapes.py` for additive
  envelope schemas. Full suite: 2437 passed, 3 skipped. See
  docs/freshness.md.

## 3.11.41 — agent-loop-native runtime: plans, durable runs, guardrails, missions

- **Actionable refusals (`neuralosd.agentic.refusal_contract`, router).**
  Refusals add `retryable`, `hint`, `next_actions`, `suggested_action`,
  `missing_args`, `partial_args`, `probe_hint` and `retry_after_ms`. Router
  `_refuse` includes required argument metadata for `args_not_extractable`.
  HTTP `/ask` 422 responses include the full `refusal` object.
- **Validate and dry-run.** `POST /v1/instances/{instance}/validate`,
  `neuralosd validate`, and MCP `validate`/`dry_run` check a question
  (routing dry-run) or explicit probe arguments strictly without executing,
  auditing or caching.
- **Compact profiles and response shaping.** `menu?detail=compact`, MCP
  `describe detail=compact`; `detail=auto|compact|full`, `fields`, `limit`,
  `cursor` and `explain_cost` on API/MCP/CLI ask return explicit
  `truncated {why,next_cursor,total}` and cost metadata.
- **Durable agent loops (`neuralosd.agentloop`).** `AgentLoopStore` uses
  SQLite (`<instance>/.agentic/agentloops.sqlite`, mode 0600, WAL) for
  plans/runs/steps/events/checkpoints/approvals/idempotency/hashed run
  tokens. `AgentLoop` plans (`ask`/`probe`/`write`/`undo`/read-only
  `parallel` fan-out, `depends_on`, `{{step_N.field}}` templates), validates
  risks/missing inputs/estimates, edits/approves plans, executes on a worker
  or inline (`wait`), pauses on approval (persisted approvals with configurable
  TTL and optional async `callback_url` webhook), resumes from checkpoints,
  cancels cooperatively and enforces run tokens. Plans support a task-scoped
  `tools` bundle and `tool_not_in_bundle` refusals; policy denials record the
  hook's `rule_id`.
- **Guardrails and budgets.** Per-run `max_steps`, `max_tool_calls`,
  `max_wall_ms`, `max_cost`, `max_duplicates`, `max_failures` and
  `stagnation_repeats` stop with structured `stop_reason` values; duplicate
  calls are recorded as failed steps. Read-only capability tokens are the
  default; write/undo plans require approval and explicit `write` capability.
- **HTTP agent surface.** `/agent/plan(s)`, edit/approve/run, `/agent/runs`
  (list/create/get), `/events?format=json|ndjson|sse`, `/wait`, `/cancel`,
  `/resume`, `/approvals` + `/decide`, `/explain/{ident}`, and sanitized
  `/agent/trace`. Durable `Idempotency-Key` shared with `/ask`; read-only
  serve refuses mutating routes. OpenAPI route table updated.
- **MCP tools.** Adds `validate`, `dry_run`, `agent_plan`, `agent_run`;
  `explain` accepts an id; `describe detail:"compact"`; `ask` accepts shaping
  options; loop errors return structured results. (18 tools total.)
- **Multi-instance discovery/call surface.** `GET /capabilities`,
  `GET /{name}/capabilities`, `POST /ask` (instance-routed with provenance or
  fan-out with `answers`/`selected`/`provenance`), `POST /validate`, all
  guarded by the server auth token and per-instance `X-NeuralOS-Role` RBAC.
- **Mission evals (`neuralosd.missions`, `neuralosd missions`).** Default
  read/tool-choice, refusal-recovery and duplicate-guard scenarios plus
  opt-in write plan→approve→apply→undo and custom cancellation/resume
  scenarios; aggregate loop-length, tool-choice accuracy, refusal-recovery,
  approval and mutation metrics.
- **CLI & docs.** New top-level `validate`, `agent` (11 subcommands) and
  `missions`; `ask` shaping flags; updated help catalogue, README, docs,
  bundled `agent-loops` topic and docs site nav. Tests:
  `tests/test_agent_loops.py` (35 tests covering contract, plans, runs,
  guardrails, approvals/undo, missions, MCP, HTTP, multi and CLI).
  Full suite: 2411 passed, 3 skipped.

## 3.11.38 — reported-issue fixes + `nah test` CLI dispatch fix

- **Read/write routing tie-break.** `Router._retrieve` now sorts equal-scoring
  read probes ahead of write probes, and deterministic candidate selection in
  `ask`/`dry_run` prefers the read probe when effective scores tie — registration
  order can no longer make a write probe win a read question. Clearly read-only
  triggers remain filtered from write probes; genuine action questions still
  reach writes and mint plans.
- **Gate-capable probes excluded from model fallback.** `write=True` and
  `confirm=True` probes are no longer offered to model fallbacks
  (`Router.ask`, `model_bridge.model_ask`, `plugins.providers`), closing a path
  where a provider/model could call a probe function directly and bypass the
  plan/confirmation gate. Post-selection validation now rejects a fallback
  `_tool` that is not among the offered candidates or is a write/confirm probe,
  returning `no_probe_matches` with no results.
- **`confirm=True` always pauses.** A confirm-gated probe raises
  `ConfirmRequired` even when no confirmation store is installed (library, CLI,
  direct `Instance.ask`), instead of executing directly. Confirmation tokens
  remain single-use and are still created only when a store exists. The
  multi-instance server now has a per-server `ConfirmStore` and an
  authenticated `POST /{name}/confirm/{token}` route, so multi-instance
  confirmations are real HITL flows rather than dead tokens. `confirm="CONFIRM"`
  kwargs/HTTP fields remain rejected/ignored, never an approval path; classic
  `auto_execute` menus with `write: true` still mint plans and never execute on
  `ask`.
- **Hidden/undeclared probes.** Classic menus expose only declared callables,
  and `probes.py` exposes only `PROBES` or decorated probes when no list is
  given; a model fallback naming an unexposed probe is now refused with
  `no_probe_matches`.
- **`neuralosd nah test` CLI fix.** The `nah test` positional argument used the
  argparse dest `command`, colliding with the top-level subcommand dispatch dest
  and causing `neuralosd nah test ...` to exit silently without output. It is
  now `test_command`; `_cmd/nah.py` reads it, help/examples/tests updated. The
  host installs were patched identically.
- **Tests.** New `tests/test_upstream_reported_issues.py` (25 tests) covers
  read/write overlap and tie order, classic/probes.py hidden probes, model
  fallback post-selection and gated-probe exclusion, multi-instance `/ask`
  auth, `auto_execute`/`confirm` plan and injection paths, multi/single-service
  confirmation flows, and the golden error-field contract. `tests/test_synapse.py`
  restores monkeypatched `urllib.request.urlopen`; `tests/test_nah_integration.py`
  updated for the `test_command` dest; `tests/test_pi_integration.py` clears
  `NEURALOSD_NAH` to stay hermetic on hosts where the guard is enabled. Full
  suite: 2362 passed, 3 skipped.

## 3.11.36 — optional nahGuard integration

- **Off-by-default boundary adapter (`neuralosd.nah`).** Thin adapter over
  `nah test --json` (nah/test/v3) that normalizes `delegate`/`block`
  decisions, rules, policy attributions, coverage and failures. Configure
  with `NEURALOSD_NAH=1` (enable boundary checks), `NEURALOSD_NAH_BIN`
  (binary override), `NEURALOSD_NAH_TIMEOUT` (default 5 s) and
  `NEURALOSD_NAH_FAIL_CLOSED=1` (block on missing/timeout/malformed output;
  default fail-open). Invalid runtime/source arguments are rejected before
  invoking nah.
- **Pi / autonomous builder path.** `neuralosd nah setup pi` runs
  `nah hook pi install|status`. With the guard enabled and Pi's hook
  installed, `pi_command` omits `--no-extensions` so the extension loads;
  when enabled without the hook, fail-open warns once and fail-closed refuses
  to launch. Pi, Pi auth-key resolution and Pi Durable launches are guarded
  at their subprocess boundaries.
- **Coding-agent runtimes.** `neuralosd nah setup RUNTIME` installs nah's
  hook for pi, claude, codex, opencode, openclaw, hermes, grok or
  antigravity, with optional `--fail-closed`.
- **Subprocess-heavy features guarded.** Process plugin startup, browser
  (`agent-browser`) and log CLI connectors, MSB/BoxLite deploy backends, and
  BoxLite/MSB sandbox probe adapters call the guard before execution. A
  blocked CLI action exits `1` cleanly without a traceback; plugins receive a
  `PluginError`; blocked probe adapters raise `NahBlocked` (routers surface
  an error envelope). `neuralosd.nah.run_guarded()` is a drop-in guarded
  `subprocess.run` helper for probe/plugin/automation authors.
- **Privacy and scope.** Only the command/code payload is sent to the local
  nah binary — never environment variables — and no decision log is stored.
  `NahBlocked.to_dict()` omits command text. nah remains optional and is not
  a sandbox; it does not inspect arbitrary Python inside read probes.
- **CLI, help and docs.** New `neuralosd nah {status|setup|test}` command
  with `--json`; complete help topic, CLI reference, security section,
  README and new [nahGuard integration](nah.md) page (also bundled for
  `neuralosd docs nah`).
- **Tests.** New `tests/test_nah_integration.py` (36 tests) uses a fake nah
  executable to cover delegate/block/policy-only blocks, missing binary,
  malformed/nonzero/empty/timeout output under both fail policies, secret-free
  payload/metadata, Pi argv/preflight, Pi/Pi Durable/plugin/browser/log/MSB/
  BoxLite/adapter boundaries, CLI exit codes and blocked-CLI reporting. Full
  suite: 2336 passed, 3 skipped.

## 3.11.35 — fix golden error-field false positives

- **Genuine error envelopes only.** A probe result field named `error` is no
  longer treated as a failure by key presence. Only a non-empty error message
  string (`{"error": "source unavailable"}`) is a failure envelope;
  `"error": null`, `""`, whitespace, `0`, numeric/boolean data, and data
  lists/dicts are ordinary result data and pass.
- **Applied consistently.** New shared helpers in `neuralosd.oracles`
  (`error_message`, `result_error_message`, `results_error_message`) drive
  golden replay (`Instance._golden_run`), router classification/cache
  (`deterministic-error`/`model-error` only for genuine messages),
  `Router._verification`, `eval --execute`, online-eval classification,
  write-probe result handling, and API/service/MCP confirm error checks.
- **Tests.** New `tests/test_error_envelope_classification.py` (32 tests)
  covers `error: null`, `""`, `0`, data list/dict, whitespace, missing key,
  and genuine failure messages across golden, router/verification, eval,
  caching, online eval and writes. Full suite: 2294 passed, 3 skipped.
- **Docs/help/site.** Updated golden/eval `--help`, `docs/evals.md`,
  `docs/reference.md`, README, site index and this changelog.

## 3.11.34 — evaluation spine: graders, suites, stability, red-team, trajectories, online eval

- **Deterministic grader engine (`neuralosd.graders`).** Typed, receipt-shaped
  code graders for route, refusal, typed value oracle, result health, shape,
  arguments, write state, trajectory, exit/HTTP status, plus declarative
  `grade(spec, actual)` dispatch and `summarize`. Every `eval` report carries a
  `graders` section with pass/fail receipts and failure summaries.
- **Capability vs regression vs security vs stability suites.** Golden/trap
  items carry `suite`/`tags` (`golden --record --suite ...`); untagged items
  are regression. `eval --suite regression|capability|security|stability|all`
  filters by suite. `eval --stability K` measures pass^k and pass@k over K
  repeated routing attempts (and paraphrases), failing on unstable routing.
  `eval --compare` now catches stability/security/trajectory/grader
  regressions too.
- **Prompt-injection red-team suite (`neuralosd redteam`, `eval --suite
  security`).** Deterministic, model-free cases for injected/destructive
  action refusal, write/confirm gating, policy-hook enforcement, secret
  masking in responses and audit ledger, argument-cage injection rejection,
  untrusted result payload handling at MCP, and journaled outcome-verification
  failures. Every `init` build gate runs it (`security=True`).
- **Write outcome verification and trajectories.** Probes (and classic menu
  entries / nsp/1) may declare `verify=`; it runs after apply and undo, passes
  only accepted args + target/result/phase/expected, journals a `verify` row,
  masks PII in reasons, and queues failed verification in
  `write_exceptions.jsonl`. `eval` validates `write_journal.jsonl` against the
  plan→apply→undo state machine (`trajectories` report, violations fail).
- **Online evals / error analysis (`neuralosd online`).** Offline analysis of
  audit ledger(s) and write journal into a failure taxonomy, findings and
  regression candidates; `--apply-cases` promotes only routing/refusal-proven
  golden/trap candidates via dry_run; `--export` writes sanitised JSONL or
  OTLP JSON spans (hashed questions, no args/results). `--max-rows` bounds
  memory.
- **Optional advisory judge (`neuralosd.judge`).** Separate fresh-context,
  identity-independence-checked, rubric-validated advisory scoring with
  human-label agreement/kappa calibration. Off by default; never
  authoritative and never used for routing/value/write gates.
- **Security audit fixes.** http(s)-only URL validation on network boundaries
  (CLI confirm/metrics, connectors, providers, webhooks, browser, API
  sources, deploy, BoxLite adapter); HTTP connector quotes path values;
  wevtutil XML rejects DTD/ENTITY (defusedxml preferred + explicit fallback);
  wevtutil/journalctl reject option-like arguments; backup verify/restore
  validate manifest allowlists and stream/atomic-restore only allowed files;
  plugin manifest names reject path traversal; malformed scrt refs fail
  cleanly; SQLite table identifiers escaped during profiling; CDC watermark
  column strictly validated; confirm CLI quotes tokens; judge rejects
  non-finite rubric/score values.
- **Tests/docs.** New `tests/test_evals_spine.py` (27 tests) and
  `tests/test_security_audit_33.py` (14 tests); full suite: 2261 passed, 3 skipped.
  Updated `--help` topics (eval, golden, writes, redteam, online),
  `docs/evals.md`, `docs/writes.md`, `docs/spec.md`, `docs/cli.md`,
  `docs/security.md`, README, site index and this changelog.

## 3.11.33 — full audit: FP/FN, state machines and edge cases

- **Router and arguments.** Policy hooks are enforced before every execution
  path (deterministic reads, confirmed probes, write plan/apply, HTTP probe
  run); hook failures can no longer execute a probe. Failed writes (exception
  or an `{"error": ...}` result) stay `planned` and are refused with
  `write_failed`, never journaled as applied. `require_ticket` is enforced at
  plan and apply via a ticket-named argument or a CHG/INC/REQ/TKT/RITM/PRJ/CR
  reference in the question (`write_ticket_required`). `extract_args`
  supports the `enum` key, `min`/`max` (and `minimum`/`maximum`), numbers and
  booleans while preserving the declared-required contract; callable
  signature defaults remain honored by `validate_args` and the model tool
  schema; `probe.validate_args` enforces number bounds, booleans and string
  `minLength`/`maxLength`; `probe.normalize_args` returns trimmed/coerced
  lenient args and the strict write path uses it. Per-request PII policy
  bypasses both question and result cache reads/writes; `use_cache=False`
  bypasses cache reads (a clean answer still warms the cache); `dry_run`
  defers to the model fallback when no probe scores; `text_set` oracles
  verify whole lists.
- **Eval-first builds.** `result_health` no longer flags a data column named
  `validation` inside rows (only the documented envelope is checked);
  golden replay treats error envelopes as not answered and records
  `failed`; the build gate fails on routing/trap problems even for
  `unverified` sources and lists unverified probes from the loaded menu;
  distinct oracles over 100 values use a count oracle matching the bridge's
  100-value truncation; `--extra-source` execution skips unverified joins;
  `eval --check-source` checks extra-source digests; pi builds restore on
  failure, compare per-item bank failures and report oracle/routing receipts;
  `init --no-eval` records `evals.status="skipped"`, and gate crashes or
  failed plugin gates exit non-zero with a failed manifest.
- **HTTP API, MCP and serving.** Boolean JSON fields parse strings strictly
  (`"false"` is false); errors before a POST body is read close the
  connection (no keep-alive desync); idempotency keys are scoped by plan and
  operation; synonym generation uses a unique temp file; instance reloads
  preserve plugins, model provider, runtime policy, confirm store and
  autopilot extender; OpenAPI exposes plan diff, exceptions and exception ack
  routes; multi-instance rejects traversal, `Transfer-Encoding` (411) and
  bodies over 1 MiB (413); role caches are keyed by instance directory; MCP
  budgets are scoped per instance, `confirm` requires admin, booleans parse
  strictly and idempotency keys are scoped.
- **Plugins, autopilot and sources.** Relative plugin/manifest paths resolve
  against the instance directory; plugin policy checks run after the manifest
  path is set; process plugins shut down on reload/close; Windows system env
  vars are preserved and failed process startup cleans up. Autopilot reloads
  preserve plugin/model/policy/confirm context; the file lock supports Windows
  `msvcrt`. Syslog files return the newest events first under the cap and
  normalize RFC3164 timestamps to ISO-8601 so window filters work; browser
  session ops honor an injected runner and reject flag-like arguments. CLI
  dispatch propagates `ask`/`calibrate`/`audit` exit codes and `serve`
  rejects mixing `--instance-dir` with `--instances-dir`; multi-instance
  `--strict` actually sets strict discards. Sidecar start/close/request are
  serialized; Synapse URL-encodes path/query parameters and ignores commented
  token lines.
- **Tests.** New `tests/test_audit_regressions.py` (43 tests) exercises every
  fix above; full suite: 2200 passed, 3 skipped.

# Changelog

## 3.11.32 — eval-first builds: source-derived oracles + build gate

- **Source-derived golden oracles at build time.** `neuralosd init` reads the
  source independently (`evalgen.read_source_rows`: csv/tsv, json/jsonl,
  sqlite, xlsx, syslog, har, rea, plasma) and writes `golden.json` cases
  with typed value oracles and receipts (`by`, `when`, `source`, `method`,
  `dataset_sha256`, `as_of`, `framework`) for row_count, distinct sets,
  totals, averages and breakdown totals, plus paraphrase variants. Live
  API/browser/plugin/external-log sources are labelled `unverified` with the
  probe list instead of silently claiming success.
- **Build gate.** After scaffolding, `init` replays the oracle golden bank,
  runs the build eval (routing, traps, cold probe execution, paraphrase),
  saves `build_eval.json` as regression baseline, and records `evals.status`
  (`verified` / `unverified` / `failed`) with details in `instance.json`.
  A failed gate exits non-zero and labels the manifest.
- **Fail-closed validation and data health.** `oracles.result_health` treats
  `validation.parsed == 0` with failures or <95% coverage as an error in
  golden replay, build eval and probe execution; an empty independent read
  against a non-empty profile fails the build.
- **Oracle toolkit improvements.** `oracles.extract_answer` handles indexed
  paths (`rows[0].region`) and preserves list fields (`distinct`);
  `check_answer` gains the `text_set` shape; `record_golden` accepts `path`.
- **Regression/drift gates.** `neuralosd eval --check-source` compares the
  recorded `dataset_sha256` with the source now and exits 1 on change;
  `--compare` uses the build baseline saved by init.
- **Pi build verification receipt.** `build_capability` reports
  `verification: {level: oracle|routing_only, oracle_checked, wrong_values,
  not_verifiable?}` and records it under `last_build.verification`.
- **Generated bridge fix.** Pretty-printed `.json` arrays are now read as
  JSON (previously parsed line-by-line as JSONL).
- **Docs/help.** New `evals` topic and `docs/evals.md` on the site; updated
  `init`, `eval`, `golden`, `instances`, CLI reference, usage, architecture,
  reference, README and index.
- Tests: `tests/test_build_evals.py` (21 tests) covers independent readers,
  oracle arithmetic, init oracle receipts/gate, pretty JSON, sqlite/xlsx,
  unverified labelling, wrong-value failure and exit, data-health failure,
  result health and fail-closed golden/eval, indexed/set oracle paths,
  source drift + `--check-source`, baseline compare, and pi oracle/routing
  receipts. Full suite: 2151 passed, 3 skipped.

## 3.11.31 — one standard instance home (`~/neuralos-instances`) + autopilot polish

3.11.30 was superseded: its new home tests set only `HOME`, which fails on
Windows (where Python expands `~` from `USERPROFILE`). 3.11.31 fixes the
tests — the runtime code was already correct — and ships the same features.

- **Standard instance home.** Every instance neuralosd creates is a subfolder
  of `~/neuralos-instances` (override with `$NEURALOSD_INSTANCES_HOME`).
  The home is created at install/first run by the CLI and MCP entry points
  and explicitly by the npm installer. `neuralosd init` (no `--out`) and
  `neuralosd plasma init` default to `<home>/<name>`; explicit `--out` still
  works.
- **Standard layout.** Every generator (`init` for all sources, plugin
  sources, `plasma init`) writes the same standard files and manifest
  `instance.json` (`neuralosd.instance/1`: name, kind, redacted source,
  generator, timestamps, neuralosd version). Credentials in DSN/URL sources
  are redacted. Verified pi builds record `last_build` in the manifest and
  are forbidden from editing `instance.json` or the banks.
- **New command `neuralosd instances`.** Lists instances under the home,
  checks the standard (`--check`, exit 1 on nonstandard), and adopts legacy
  instances (`--fix`) by adding only missing `instance.json`, `golden.json`,
  `traps.json`, `README.md` — never overwriting existing files. `--json` for
  machines; `--home` for an alternate root.
- **Autopilot optimizations.** An unchanged menu skips the duplicate
  in-flight re-ask (one refusal ask per attempt instead of two); ledger rows
  are cached by file stat and read once for both cooldown and budget checks.
- **Help & docs.** New `instances` help topic, updated `init`/`plasma`/
  `docs`/`fleet` help, new `docs/instances.md` on the site, updated CLI
  reference (59 top-level commands), usage, architecture and reference.
- Tests: `tests/test_instances_home.py` (21 tests) covers the home default
  and env override, path escape rejection, manifest roundtrip/preservation,
  scaffold non-overwrite, standard check issues, legacy adoption, survey,
  default-path init, source redaction, plasma generator, pi build manifest
  contract, CLI list/check/fix, startup home creation and npm installer.
  Full suite: 2127 passed, 3 skipped.

## 3.11.27 — autonomous extension (ask → build → reload → answer)

- **`ask --auto-extend`** (and `serve --auto-extend`, multi-instance serve,
  MCP via env/flag, `NEURALOSD_AUTO_EXTEND=1`). A refused question is turned
  into a one-question gap proposal; pi builds the missing read capability; the
  instance reloads in place; the original question is re-asked and its answer
  returned with an `auto_extend` receipt. No human approval step.
- **Bounded autonomy.** Per-question cooldown (300 s), hourly build budget
  (`--auto-max-per-hour`, default 6; 0 = unlimited), per-instance lock,
  JSONL ledger at `<instance>/auto_extend.jsonl` (question hashes only),
  and `build_failed` with the original refusal on a failed/restored build.
- **Write policy.** Action-shaped questions are blocked as
  `blocked_write_policy` unless `--auto-write`; an allowed write build still
  returns a confirmation plan, never an applied action.
- **Derived triggers.** A trigger proposal whose owner is a derived metric is
  applied as data (`derived.json`) without a model call.
- **`neuralosd autopilot`.** The daemon/worker form: scans `ask_audit.jsonl`
  for unprocessed refusals, runs each through the autopilot, writes answers
  to `autopilot_results.jsonl`, and persists processed hashes in
  `autopilot_state.json`. `--once` for cron/CI, `--interval` for a watch loop.
- **In-place reload.** The same `Instance` object is reloaded after a build,
  so HTTP, MCP and multi-instance callers see the new menu immediately.
- Tests: `tests/test_autopilot.py` (15 tests) covers the real loop, build
  failure/cooldown, budget, write gate, derived triggers, CLI, HTTP API, MCP,
  multi-instance extender reuse and the audit worker. Full suite 2096 passed,
  3 skipped.

## 3.11.26 — `extend` honors `--out` (3.11.25 superseded)

- **`neuralosd extend --out FILE` now writes to FILE.** The first gap-loop
  build wrote the default `<instance>/gap_proposals.json` regardless of the
  flag, so a scripted path silently went missing. The mined report, the apply
  file and the verify file are now the same path the caller named. 3.11.25 is
  superseded; use 3.11.26.
- Tests: `tests/test_gaps_extend.py` (25 tests) covers the custom `--out` path.
  Full suite 2075 passed, 3 skipped.

## 3.11.25 — the gap loop: reason-aware mining and verified extension

3.11.24 was a component-only release cut by auto-update (boxlite); it was
superseded before the gap-loop changes shipped. Use 3.11.25.

- **Classification before proposals.** `neuralosd gaps` now separates
  `add_read_probe`, `add_write_probe`, `add_trigger`, `add_argument`,
  `fix_routing`, `fix_grammar` and `data_issue`. An `action_intent` cluster is
  never merged with a read cluster — "delete all emails" is a write-policy
  decision, not a missing read probe.
- **Better evidence.** The miner preserves full audit rows: score vectors
  (router list shape and older dict shape), candidates, discarded terms and
  reasons. `propose_synonyms` now actually uses the score evidence; the old
  implementation rebuilt gaps as question-only dicts, so its score-vote branch
  could never run.
- **Hybrid clustering.** Deterministic domain-token Jaccard plus a character-
  trigram cosine links paraphrases that share no exact domain token. `--no-
  semantic` restores token-only clustering; `--threshold` adjusts the floor.
- **Ranking by current pain.** Clusters carry `weighted_cost` (reason severity ×
  14-day half-life recency), `first_seen`, `last_seen` and `trend`, and stable
  proposal IDs so approvals survive a re-mine.
- **`neuralosd extend`.** The review-gated loop: mine, approve, apply approved
  triggers (derived metrics only; code probes get edit suggestions), optionally
  `--build` a read capability, then `--verify` by replaying the original
  questions through `dry_run` (closed/open/manual). `--promote-golden` records
  routing receipts; opt-in `--promote-traps` records policy refusals. Write
  proposals never build without `--allow-write`, and a built write probe must
  carry a complete `nsp/1` write declaration.
- **Privacy, provenance and scale.** `--redact mask|hash`, the audit SHA-256 and
  menu version in every report, `--since`/`--until`/`--max-rows` (newest rows),
  and `--min-fingerprint-count` for k-anonymous mesh fingerprints.
- **Stale-gap detection.** `extend` marks a proposal `already_closed` when the
  questions answer today, so nobody approves duplicate work.
- **One miner.** The neuralOS skill's `mine_gaps.py` is a compatibility wrapper
  over `neuralosd gaps`; the CLI is the single implementation.
- Tests: `tests/test_gaps_extend.py` (25 tests; also pass under Python 3.10).
  Full suite 2075 passed, 3 skipped.

## 3.11.23 — Python 3.10/3.11 syntax fix and stricter nsp/1 validation

- **The 3.11.22 module did not import on Python 3.10 or 3.11.** An f-string
  expression in `probe_format.py` spanned a line break — legal from Python
  3.12, a `SyntaxError` before it. The robustness matrix caught it on 3.10;
  every module changed for the probe format now compiles under 3.11 as well.
  3.11.22 is superseded by this release.
- **`parameters` is required by the validator.** A probe without it now fails
  `parameters_missing` (the schema already required it); an empty object is
  the explicit way to declare a probe with no arguments.
- **Amount ceilings are plain decimal strings.** `max_amount` and
  `daily_amount` reject commas, signs, exponents and surrounding whitespace
  with `amount_format`, matching the published JSON Schema.
- **`probe_count` must be an integer** (`probe_count_invalid`), not a string.
- **`spec validate` on an instance document validates the document as
  written** — `probe_format`, unknown instance fields and `instance_digest` —
  instead of only re-validating its probes array.
- Tests: `tests/test_probe_format.py` now 42 tests (also pass under Python
  3.10). Full suite 2044 passed, 3 skipped.

## 3.11.22 — the probe format becomes portable (`nsp/1`)

- **`neuralosd.probe_format`.** A probe declaration now has a canonical,
  versioned JSON form: every probe's triggers, JSON-Schema argument cage and
  governance fields (`pii`, gates, `write`/`undo`/`preflight`, risk and rate
  limits), plus a per-probe `digest` and an `instance_digest`. The format is a
  strict superset of `needle_menu.json`; all 532 probes in the 19 installed
  menus validate with zero errors.
- **`neuralosd spec validate|export|schema`.** Validation is a CI gate
  (`--strict` fails warnings, `--json` is machine-readable); `export` emits the
  canonical document; `schema` prints the JSON Schema. A directory with
  `needle_menu.json` is validated **without importing its bridge**, so a broken
  driver cannot masquerade as a broken declaration.
- **One canonical argument spelling.** `enum`/`values`, `min`/`minimum` and
  per-arg `required` are normalised at one point. OpenAPI and MCP manifests now
  emit JSON-Schema-valid parameters — `type: enum` no longer leaks into a
  client tool schema — and MCP `describe` returns the canonical spelling.
- **Menu lifts no longer lose fields.** A classic menu's `min_coverage` is
  lifted, `minimum`/`maximum` map to the router's bounds, and `required` is
  explicit on every argument.
- **`Instance.probe_spec()`.** The canonical declaration of an instance, safe
  to diff, sign or feed to an external reviewer.
- **Published specification.** The normative spec, overview and machine-readable
  schema are at <https://drolu.github.io/neuralOS/probe-format/>; the runtime's
  own page is [Probe format](spec.md).
- Tests: `tests/test_probe_format.py` (41 tests). Full suite 2041 passed,
  3 skipped.

## 3.11.21 — eval prints the paraphrase result

- **The paraphrase check gated `ok` and filled `--json`, but the human table
  printed nothing about it.** The table now prints one PASS/FAIL per probe and
  names every phrasing that did not route; `summary_line` counts the failures.
- Tests: 1 new in `tests/test_3120.py`. Full suite 1996 passed, 3 skipped.

## 3.11.20 — the reviewer's five fixes

- **A classic menu can declare a write.** `needle_menu.json` entries now accept
  `write`, `undo` (a bridge function name), `preflight`, `risk_class`,
  `amount_arg`, `max_amount`, `daily_amount`, `require_ticket`, `target_rate` and
  `target_burst`. The 49 pre-neuralosd instances no longer run a create-user probe
  as if it were a read.
- **A read question cannot reach a write probe.** A write capability is only a
  candidate when the question is action-shaped: a wh-word, `find`, `list`, `show`
  or `count` opening makes it a read, and an action verb in the first five words
  makes it an action. "Health check" and "find user" can no longer hit
  `create_user`.
- **Multi-instance serving requires a credential.** `serve --instances-dir` now
  refuses to start without `--api-key`/`--auth-token` (or an explicit `--no-auth`
  on loopback), and honours `X-NeuralOS-Role` through the same role-scoped
  instance the single-instance service uses.
- **`eval --paraphrase`.** Three phrasings of every probe's first trigger must
  pick the same probe; the report counts `paraphrase_tested`/`paraphrase_failed`
  and `ok` fails when any phrasing does not.
- Tests: 8 new in `tests/test_3120.py`; multi-instance tests updated for the
  credential-required policy. Full suite 1995 passed, 3 skipped.

## 3.11.19 — audit export/prune and shadow compare are wired

- **`neuralosd audit` now does what the operations page says.** `--export FILE`
  (with `--since`/`--until`) writes the stamped JSONL; `--prune --older-than N`
  reports or (`--apply`) rewrites the row ledgers, archiving the chained ledger
  whole.
- **`neuralosd shadow` compares with humans.** `--compare-humans FILE` matches
  write plans to human actions and reports agreement/differences; `--candidates`
  lists captured overrides.
- **An undo captures the override automatically** as a bank candidate with the
  before/after; `feedback --apply` still reviews it.
- Tests: 3 new in `tests/test_31117.py`. Full suite 1986 passed, 3 skipped.

## 3.11.18 — a re-plan keeps its risk metadata

- **Re-minting an existing plan lost its risk record.** `writes.plan` returned the
  state and masked arguments but not `risk_class`, `amount`, `checks` or `diff`, so a
  second `plan` or a flow step on an already-planned write looked unclassified. It now
  reads the plan row and returns the same metadata, including the diff.
- **`neuralosd plan` reports a routing refusal by name** and exits 1 instead of
  printing "not a write probe".
- Tests: 1 new in `tests/test_31117.py` (re-plan metadata). Full suite 1983 passed,
  3 skipped.

## 3.11.17 — the operational layer

- **Write risk is code, not prompt.** A write probe may declare
  `risk_class`, `amount_arg`, `max_amount`, `daily_amount`, `preflight` and a
  target `rate`/`burst`. Per-action and per-day amounts, the read-only
  preflight and the target token bucket all refuse in code; a refusal is queued,
  never retried. Plans record the class, amount, checks and a MASKED
  before/after; `neuralosd plan` prints the same diff.
- **Plan expiry and a queue someone can run.** `NEURALOSD_PLAN_TTL` turns a stale
  PLANNED plan into EXPIRED (re-plan it), `writes --gc` marks stale plans, and
  `write_exceptions.jsonl` gains sinks (file/webhook), acknowledgement and
  `open_exceptions`. Undo is allowed during a freeze; planning and applying are not.
- **Audit pack.** `audit --export/--prune`: row ledgers are pruned by row, the
  hash-chained `audit.jsonl` is archived WHOLE with a `chain_break` row, and every
  exported row carries engine, model and weights stamps.
- **Per-agent data identity.** A role may name its own database user + vault
  `secret_ref`; `ask --role` binds it, and a bridge opens the connection as that
  user. Plus a target rate governor, so the agent cannot lock humans out.
- **Connector SDK + registry.** One `Connector` contract, a closed `Registry`, a
  SQLite/DB-API connector, an HTTP/JSON connector with idempotency keys, and
  declarative endpoint maps for ServiceNow, Jira, Salesforce, Okta, Slack and S3.
  `FileSink`/`WebhookSink` deliver the exception row.
- **Evals with weights and risk classes**, a critical case fails the build even at
  weight 0; **human shadow** compares plans to what humans did and **override
  capture** turns an undo/feedback into a bank candidate.
- **Operations:** `neuralosd plan`, `confirm`, `metrics`, `backup`, `restore`,
  `migrate`, `flow`, `cdc`, `ask --batch`; `/v1/metrics`, plan diff and
  exceptions over HTTP; SQL change-data-capture; bounded multi-step flows; a local
  character-trigram reranker (`embed_alpha=0` by default).
- Tests: 32 new in `tests/test_31117.py`. Full suite 1982 passed, 3 skipped.

## 3.11.16 — the write state machine's edges are closed

- **Ask on an applied plan refuses instead of tokenising.** Asking for the
  same write twice used to mint a confirmation that could only end in
  `write_duplicate`; `ask` now refuses `write_duplicate` immediately, so a
  pending token always has a legal transition ahead of it.
- **Concurrent plans append once.** `plan` now takes the per-instance lock:
  two threads planning the same request could both read "no plan" and append
  two plan rows. Re-apply after undo is tested to reverse the **newest**
  target, not "the last write".
- **Library misuse is named.** `plan`, `apply` and `undo` refuse a probe that
  is not declared `write=True` (`write_illegal`) instead of journaling a read
  probe as if it were an action.
- **Corruption is a named error, not a traceback.** `writes --list` and
  `writes --exceptions` report `write_journal_corrupt`; the exception queue
  tolerates a torn trailing append exactly as the journal does. Undo is allowed
  during a change freeze (remediation is not a new change).
- Tests: 6 new in `tests/test_writes.py` (read-probe guard, concurrent
  plans, ask-after-apply, re-apply/undo, torn exception row, corrupt CLI).
  Full suite 1895 passed, 3 skipped.

## 3.11.15 — a refused apply is a refusal, and the shorthand confirms

- **404 meant the wrong thing.** A write confirm that hit a change freeze (or
  the daily cap) returned `not_found`, sending the caller to look for a missing
  token. It now returns 409 with the envelope's bare `refusal_reason`; only an
  unknown or already-used token stays 404. Both the first-class API and the
  service route share the rule.
- **The documented shorthand works.** `POST /v1/confirm/<token>` is the primary
  instance's handler on a single-instance `serve`; the per-instance route is the
  same code. Both are tested.
- Tests: 2 new in `tests/test_api.py` (ask → 409 plan → shorthand confirm →
  applied; frozen confirm → 409 `write_frozen`). Full suite 1889 passed,
  3 skipped.

## 3.11.14 — write probes: plan, apply once, undo, refuse

- **A write is a refusal-first capability, not a tool invocation.** A probe
  declared `write=True` never executes on `ask`. The router mints a
  deterministic `plan-…` id, writes a MASKED plan row, and returns a pending
  confirmation carrying the plan id. `eval --execute`, `shapes --record` and the
  per-probe HTTP endpoint `/probes/{name}` all skip or refuse it — there is no
  path that fires a write without a confirmation.
- **One-shot, capped, freeze-aware, and reversible by target.** Apply fires
  once per plan (`write_duplicate` refuses a replay), inside a daily cap
  (`NEURALOSD_MAX_WRITES_PER_DAY`, default 25) and behind a change freeze
  (`write_freeze` file or `NEURALOSD_WRITE_FREEZE`). Refused transitions are
  queued to `write_exceptions.jsonl` with their reason and never retried.
  `undo=` reverses ONE applied `_target`, never "the last write"; a probe with no
  declared undo is reported `write_not_reversible`, not guessed around.
- **The journal is the state machine.** `write_journal.jsonl` carries
  plan/apply/undo/error rows, tolerates a torn trailing append, and refuses
  `write_journal_corrupt` on damage in the middle. Arguments and results are
  masked at write time; the raw payload stays in the in-memory confirmation.
- **Operator surface:** `neuralosd writes --list|--show|--undo|--exceptions`.
  The CLI `ask` prints the pending envelope and cannot confirm — approval stays
  on `serve`/MCP/mesh.
- Tests: `tests/test_writes.py` (25) covers plan determinism, masking,
  one-shot apply, a retryable failure, target-specific undo, freeze, the daily
  cap, policy hooks, torn/corrupt journals, `ask` never executing, confirm
  applying once, eval/shapes skipping, and plan state reporting. Full suite
  1887 passed, 3 skipped.

## 3.11.9 — eval compares the shape a client actually receives

- **The false shape drift is gone.** `eval --execute` fingerprinted the raw
  return value of a probe, while `shapes --record` froze the CLIENT view — a
  dict result becomes a one-row list tagged `_tool`, exactly what the router
  returns. Every dict probe therefore reported `results: type array ->
  object`: a scaffold whose `shapes` check said "0 drifted" had
  `shape_drift: 8` and `ok: false` under eval. Both paths now call one helper,
  `shapes.client_view(name, out)`, so they cannot diverge again.
- **The drift gate is untouched.** A genuinely removed key or changed type
  still fails both `shapes DIR` and `eval --execute`; renaming a probe's key
  is the anti-cheat test. `_rows`/`_bytes` deliberately keep measuring the raw
  return value (answer-cap compliance), and `shapes.json` is byte-identical
  for existing instances — no re-freeze needed.
- **Pinned from both sides:** the freeze for a dict probe carries `_tool`;
  a CLI `--record` followed by `eval --execute` reports zero drift; lists
  pass through unrescanned; scalars and strings pass; empty answers make no
  shape claim; real drift still fails both commands; a pre-fix baseline that
  said `drift` now saying `ok` is not treated as a regression.
- Tests: 1856 passed, 3 skipped. Five new tests in `tests/test_eval.py` plus
  two rewritten to freeze the client view (they had encoded the buggy
  object-shaped contract).

## 3.11.8 — the right probe refuses instead of a wrong probe answering

Fixing the routing collisions the build-eval sweep found exposed one root
cause behind most of them: when the best-ranked probe was correct but needed
an argument the question did not carry, the router executed a lower-ranked
probe that could run and returned ITS answer. `"dns records"` (probe needs a
zone) answered the shared-IPs probe; `"details of customer"` answered the
list.

- **No substitution.** If the best-ranked probe is skipped only because a
  required argument is missing, and the chosen executable probe scored
  STRICTLY lower, the router now refuses `args_not_extractable` (or hands
  the question to `--model` to fill the argument) instead of answering a
  different question. A strict tie is genuine ambiguity, and the executable
  candidate wins it. This is what the system already did for range violations
  and dropped filters — applied to the missing-argument case.
- **Effect:** the 23-instance sweep went from 12 passing to **23/23** once
  the rule was in place (plus the menu fixes below). Caged probes now surface
  as `needs-argument` — selected, asking for a value — rather than being
  masked by a less relevant answer.
- **Instance fixes from the sweep** (not part of this repo): enron
  `messages_by_sender` gained the `emails from` trigger; wema-bmc dropped the
  bare `incident status` trigger from `incident_lookup`, replaced the dead
  `who is` trigger with `who is this person`, and removed a derived ratio
  metric that duplicated its base probe; global-superstore's
  `discount_by_region` lost the incomplete `average discount in` trigger and
  gained `min_coverage=0.8`, so it no longer ties the scalar
  `average_discount` on a question that names no region. Backups:
  `*.bak-20261205-pre-evalfix`.
- Tests: `tests/test_no_substitution.py` (3) — strict lower probe refuses,
  tie resolves to the executable candidate, the model fallback gets the
  question. Full suite 1851 passed, 3 skipped.

## 3.11.7 — the build eval tells dead probes from caged ones

Sweeping `neuralosd eval` across 23 real instances exposed two grading
defects in 3.11.6, not faults in the instances.

- **A caged probe is `needs-argument`, not dead.** A probe whose first
  trigger carries no value for a required argument ("details of artist",
  "accounts by status") was refused as `args_not_extractable` and failed the
  build. It IS the selection — it simply needs a value, which is how caged
  probes work. `dry_run`'s top-scored candidate now becomes route
  `needs-argument`: routable, with a warning. The summary gains
  `needs_argument` and `answered_as_asked`; `routable` counts both. Before
  the fix, 21 of 23 instances looked broken; after it, 12 pass and the 11
  failures are real routing collisions.
- **Auto traps no longer make themselves answerable.** The synthesized trap
  `<trigger> <probe name>` fed an identifier-like name (`go54_dns_records`)
  into a required string argument — the "misuse" question satisfied its own
  declaration and was answered (14 traps on one instance). The trap guard now
  refuses to synthesize a trap when the question would satisfy a required
  argument. Existing auto traps that are answered are reported as warnings;
  human-declared traps still fail the build.
- `compare_reports` treats `needs-argument` as routable, warns when a probe
  drops from `ok` to `needs-argument`, and warns (does not fail) on an
  answered auto trap.
- Tests: 3 new/updated in `tests/test_eval.py` (36 total). Full suite 1847
  passed, 3 skipped. Cold runs verified on two local instances (enron,
  global-superstore): 49 probes executed, 0 errors.

## 3.11.6 — a build is evaluated at birth

- **`neuralosd eval DIR` — a build evaluation for ANY instance.** Three
  batteries, each honest about what it proves:
  - **self-routing** via the gate's `dry_run` — every probe must win its own
    first trigger. No probe executes, no cache is touched and no audit row
    is written, so it works on a fresh scaffold and on an instance whose
    data source is unreachable (verified against the slot ERP instance while
    its login was broken);
  - **traps** — the instance's bank plus the in-memory misuse traps
    (`trigger + probe name`), deduped and never written; a confident answer
    is a build failure, a defer-to-model or a different refusal reason is a
    warning;
  - **cold runs** (`--execute`) — one direct call per routable read-only
    probe under `--budget` (default 60s), reporting rows, bytes, latency,
    empty/error and drift against `shapes.json`; `confirm=True` probes are
    skipped.
- **Baselines.** `--save` writes `build_eval.json`; `--compare` re-tests the
  baseline's OLD questions as well as the current ones, so an edited trigger
  that breaks a previously working phrasing is caught. Exit 1 on a probe
  that stops routing, an execution error, a shape drift, an answered trap,
  or a comparison regression.
- **It grades the instance's own claims.** Golden-bank positives are replayed
  (`expect_probe`) alongside the triggers, which is how the slot instance's
  13 stale routings surfaced without touching its data.
- **`--seed-golden` writes routing cases only** — a `q` + `expect_probe` is
  honest without a receipt; a value is not, so eval never invents one.
- **Integrated.** `init` runs the routing eval after scaffolding and prints
  the findings (`--no-eval` opts out); `doctor` gains a `build` check; the
  `eval` command has a full help page and CLI/docs/reference coverage.
- Tests: `tests/test_eval.py` (33) — routing, traps, execution, budget,
  shapes, seeding, baseline/compare, CLI exit codes, a classic
  `needle_menu.json` instance, `init` and `doctor` integration. Full suite
  1844 passed, 3 skipped.

## 3.11.4 — the model sees the menu; one execution per call

Six optimizations, each removing a measured waste.

- **The on-device model finally receives a menu probe's argument schema.**
  `menu_backed_probes` wraps every lifted callable in `def wrapper(**kwargs)`,
  and `model_bridge` built the needle tool schema from that signature — so
  for every classic `needle_menu.json` instance the model saw
  `{"type": "object", "properties": {}}` and had to guess argument names,
  enums and patterns the menu already declared. The schema is now built from
  `ProbeMeta.args` (`values`→`enum`, `pattern`, `min`/`max`→
  `minimum`/`maximum`, callable defaults decide `required`) and attached as
  the tool's `_needle_tool`, bypassing `needle.tool`'s signature rebuild.
  `inspect.signature` on the wrapper is honest too.
- **Hybrid arguments: the model picks the probe, the extractor fills what
  the question proves.** The engine emitted "year to date" for "total sales
  for 2025" and dropped the year from "november 2025". After a tool call, the
  deterministic extractor runs per argument: a grounded value replaces an
  invented one, and a LONGER grounded span replaces a shorter one (the year
  the engine dropped). Extractor defaults that do not appear in the question
  are never substituted.
- **Probe results are cached by `(probe, args)` with single-flight.** The
  ask cache is keyed by question text, so "sales last month" and "revenue
  last month" ran the same 60s report twice — probes are pure functions of
  their args by contract. A TTL/LRU in-memory cache (`NEURALOSD_RESULT_CACHE_MAX`,
  default 256) now serves the second phrasing, and a per-key lock coalesces
  concurrent identical calls so N requests do not become N executions. An
  answer from it carries `probe_cached: true`; a per-request PII policy
  disables it.
- **Rows are capped before masking, then a byte ceiling applies.** A probe
  that returned 50k rows had every row PII-masked before 49,800 were thrown
  away; the slice now comes first. A row cap never bounded string sizes, so
  `NEURALOSD_MAX_RESULT_BYTES` (default 1 MiB, `0` disables) trims row lists
  until the serialized answer fits and records `truncated.bytes`. Both the
  router and `/probes/<name>/run` apply the same order; a probe-cache hit
  keeps the truncation markers from when it was stored.
- **Birth traps are written in one pass.** `_synthesize_birth_traps` called
  `synthesize_trap_for` per probe, and each call loaded and rewrote the whole
  `traps.json` — O(n²) bytes at every instance construction. The new
  `synthesize_traps_for` loads once, adds every missing trap, writes once;
  `synthesize_trap_for` remains as a one-probe wrapper.
- **Static scoring inputs are computed once per menu.** `score_probe`
  re-tokenized every trigger, name and description on every ask, and
  `_normalize` rebuilt the enum vocabulary from scratch. Both are cached on
  the `ProbeMeta` / router now (`_lex_tokens`, `_normalize_vocab`), refreshed
  when probes are added.
- Tests: `tests/test_optimizations_3114.py` (24) covers the empty-schema
  regression on a lifted menu probe, required-vs-default, every hybrid rule,
  cache hit/miss/TTL/disable/PII/single-flight, cap-before-mask, the byte
  ceiling, marker survival on a cache hit, one-write trap synthesis and
  one-time tokenization. Full suite 1805 passed, 3 skipped.

## 3.11.2 — a probe's result shape is observed, frozen and published

- **A probe can now declare its result shape — by observation, not by
  hand.** The framework declared a probe's INPUT (caged menu `parameters`)
  and returned whatever the data layer produced; nothing noticed when a
  digest reorganised itself. `{"count": 5}` becoming `{"total": 5}` kept a
  plausible value and passed every check. `neuralosd shapes DIR --record`
  runs each probe once and freezes its structure in `shapes.json` — types
  and keys, **never values, never row counts** — so nothing sensitive lands
  in the file. `neuralosd shapes DIR` re-observes and exits 1 on drift.
- **Drift is a broken probe; growth is a note.** A key removed or a type
  changed fails the case and `golden`/`doctor` exit 1; a key added is
  reported but never fails — an instance maturing is not a regression. Rows
  in a list are merged (up to 50) so a key present in SOME rows is recorded
  and marked optional, not just the first row's. Nesting is capped at four
  levels; beyond that is a JSON blob, not a shape.
- **Self-test replays check the freeze.** `Instance.golden_run` compares
  every answer against `shapes.json` when it exists and reports
  `shape_drift`/`shape_notes` in the summary; `doctor`'s banks check counts
  drift as a failure. No freeze, no claim.
- **The OpenAPI publishes the shape.** The per-instance
  `GET /v1/instances/<name>/openapi` attaches the frozen fingerprint as the
  `results` schema of each probe's 200 response, so an embedded client can
  generate types from what the probe actually returns. Loose by design: an
  observed key is never marked `required`.
- `confirm=True` probes are skipped by `--record`, never run unconfirmed; a
  caged argument a probe's own first trigger cannot supply is skipped and
  reported (`--question name=question` overrides it). An unreadable
  `shapes.json` is an error, not a silent empty freeze.
- Tests: `tests/test_shapes.py` (32) — fingerprint types/keys/no-values,
  optional merge, depth cap, drift vs growth, JSON Schema, freeze
  round-trip, golden-run integration, the CLI record/check path, and the
  OpenAPI schema. 1778+32 passed, 3 skipped.

## 3.11.1 — post-release cleanup

- **`_refuse` loses an unreachable prose entry.** 3.11.0 added a dict of
  per-reason refusal messages; the `out_of_range` entry could never be read
  because that reason builds its own envelope inline (the ArgOutOfRange
  branch). Removed, so the dict says only what is true.
- No behavioural change. 3.11.0's refusal vocabulary, row caps, drift
  warnings and bounded engine cache are unchanged.

## 3.11.0 — the declaration is enforced: argument validation, row caps, drift

- **Model-generated arguments are validated before a probe runs.** The
  on-device fallback used to pass the engine's arguments straight into the
  probe: an unknown keyword surfaced as `TypeError: unexpected keyword` (prose,
  not a refusal) and a missing required argument could reach a data layer that
  defaulted it into a different question. `probe.validate_args` now checks
  every call against the probe's declaration. A failure is reported back to
  the model as data so it may retry; a run that produced no valid call raises
  `InvalidArgumentsError` and the router refuses with the new bare token
  `invalid_arguments`, carrying the probe, the attempted arguments and the
  errors. The check is lenient where the menu is narrower than the data layer
  — a value that misses the enum but matches the declared `pattern` still runs
  (`nov 2026` against a `november`-only enum), a numeric string is coerced —
  and it never clamps a number. The by-name `/run` path keeps the strict form.
  `GATE_VERSION` stays 1: the token is additive on a path that produced no
  refusal before, so no v1 decision changes.
- **Every answer is row-capped.** The `@probe` docstring has always promised
  "results must be small (row cap)" and nothing enforced it — a probe that
  returned 50k rows shipped all of them in the envelope, over HTTP, into MCP
  and into the 121M model's context. Answers are now capped at 200 rows
  (`NEURALOSD_MAX_ROWS`, or `max_rows` in `router.json`), after PII masking
  and before caching, on every surface. A capped answer carries
  `truncated: {rows: {rows_total, rows_returned}}`; a structured list under
  any other key (a month series) is left whole. The model's tool output is
  capped separately at 50 rows (`NEURALOSD_MODEL_MAX_ROWS`) with a visible
  `_truncated` marker row.
- **Menu/callable drift is warned at load.** A menu entry and its callable
  that disagree about arguments — the argument added to `instance.py` and not
  to `needle_menu.json` — used to be silent until a question failed.
  `menu_backed_probes` now emits `MenuDriftWarning` once per probe per
  process, in both directions (declared-but-not-accepted, required-but-not-
  declared). A callable default satisfies a menu-declared required argument.
- **The model engine cache is bounded and spec-keyed.** Each cached entry
  pins a loaded 121M engine; a long-lived `serve --model` accumulated one per
  menu version. The cache is now LRU-bounded at 4 engines
  (`NEURALOSD_MODEL_CACHE_MAX`) and keyed on the full argument specs, not just
  their names, so a menu edit builds a fresh engine instead of serving the old
  tool schema.
- Tests: `tests/test_arg_validation.py`, `tests/test_row_cap.py`,
  `tests/test_menu_signature_drift.py`, plus cache tests in
  `tests/test_model_fallback.py` (1740 passed, 3 skipped).

## 3.10.0 — the model fallback asks each question from an empty conversation

- **The on-device model no longer carries earlier questions into later
  ones.** The model fallback keeps one loaded engine per probe menu
  (loading is expensive) but never cleared its conversation, so every
  question joined the same thread — and the engine warns after four turns
  that "unrelated queries lose accuracy and confidence". On a 24-question
  check asked back-to-back through the shipped path, 7 picked the right
  probe; with the conversation cleared before each question, 18.
  `model_ask` and `EnginePool` now call `reset()` before every run; the
  engine is still built once per menu. Regression-tested in
  `tests/test_model_fallback.py`.
- **macOS binaries are arm64-only.** Intel Macs are no longer built for;
  `neuralosd update` and the npm launcher say so there. Releases up to
  3.9.2 keep their macos-x64 assets.
- **Embed bundles and the npm package now attach to a release on their
  own.** The GitHub release is created with a PAT, so the `release` events
  that build the embed bundles and publish to npm fire (they did not for
  3.9.2, which was completed by hand). 3.10.0 itself still needed both
  dispatched by hand: its release was created before the PAT was passed
  where the release action reads it.
- Embed tests connect to the Unix socket through one retrying helper, so a
  slow `listen()` no longer fails the run.


## 3.9.1 — `neuralosd embed`, bounded MCP caches, help contract

- **`neuralosd embed info`** — where the on-device engine lives on this
  machine (libneedle3, needle3.cact weights with sha256, needle.h), the
  matching CI release bundle, and the five-call C ABI. Every missing part
  is reported honestly (exit 1 with a `missing` list in `--json`), never
  guessed.
- **`neuralosd embed bundle --out DIR`** — assemble a local embed bundle
  from the installed engine (library + weights + header + SHA256SUMS),
  ready for a host build; release bundles additionally carry the runnable
  host examples.
- **MCP server caches are LRU-bounded.** The long-lived stdio server
  kept every loaded instance (each pinning resident engine weights),
  session, trace and confirm store per touched instance dir forever — a
  host sweeping many instances could exhaust memory. All five module
  caches now evict oldest-first (instances: 8, stores: 32); eviction is
  a cache miss, never an error. Regression-tested in
  `tests/test_mcp_caches.py`.
- **`embed --help`** documents the safety contract in the catalogue and
  `help --json`: the engine only selects a tool and fills arguments; the
  host executes it; verify SHA256SUMS before load and pin the weights
  hash.


## 3.9.0 — embed bundles shipped and verified per platform

- `neuralosd-embed-<platform>` release bundles (macos-arm64, linux-x64,
  linux-arm64, windows-x64): `libneedle3` (1.3 MB) + `needle3.cact`
  (35 MB) + `needle.h` + host examples + `SHA256SUMS`, assembled by
  `build-embed-bundle.yml` from the `neuralos` wheels and **smoke-verified
  on a real runner of each platform** before anything attaches to a
  release.
- `examples/embed/`: the five-call engine ABI in C, Python (ctypes), Go,
  Rust and Deno/TS, with a two-probe demo menu.
- `docs/embed-blueprint.md`: embeddability blueprint — Tier 0 (what
  ships today), Tier 2 upstream asks (iOS / Android / wasm32 engine
  builds), and the per-app-type embedding patterns.
- npm launcher and PyPI distribution version-locked at 3.9.0.


## 3.8.1 — the sqlite moment, actually answering over UDS

**Do not use 3.8.0 from PyPI.** That upload shipped `serve --unix-socket`
with a crash on every request: the Unix server was handed the TCP
handler, whose logger indexed an AF_UNIX peer as `client_address[0]`
(a string, often empty). The client saw an empty reply. 3.8.1 is the
release that carries the embed story below.

- `serve_api` and `serve_multi` now use a Unix-aware handler. The TCP
  handler itself also survives a string peer, so this class of bug
  cannot come back through another construction path.
- `serve --no-tcp --unix-socket` opens no TCP port: same-host embed
  with file permissions as the only door.
- `serve --instances-dir --unix-socket` now actually serves the fleet
  over UDS (3.8.0 ignored the flag on the multi path).

The rest of this note is the 3.8.0 feature set, shipped for real in
3.8.1.

## Embed neuralOSd like a library (3.8.0 / 3.8.1)

neuralOSd can now be embedded the way sqlite is embedded: in-process
from Python, over a Unix domain socket from any language, or from C
with zero dependencies. The menu, the gate, the audit and the 121M
engine stay honest wherever they run.

### Engine from C, without Python

- `src/neuralosd/include/needle.h` documents the existing libneedle3
  C ABI (`needle_init` / `needle_load` / `needle_complete` /
  `needle_embed` / `needle_reset`). Hosts drive the 121M engine
  directly; no Python runtime.
- `neuralosd.ffi` is the ctypes wrapper. `find_library()` and
  `find_weights()` locate `libneedle3` and `needle3.cact` from
  `$NEURALOSD_NEEDLE_LIB` / `$NEURALOSD_NEEDLE_CACT`, the known venv,
  the installed `needle` wheel (any Python version, not only the 3.14
  venv), or beside the running interpreter. Previously a pip-installed
  `needle` in any other environment was invisible.
- `Instance.embed(text) -> list[float]` uses that engine.

### Same-host server over a Unix domain socket

- `neuralosd serve --unix-socket /path/to/sock` serves the same API
  over AF_UNIX. No TCP port; file permissions are the access control.
- `UnixServer` no longer names `socket.AF_UNIX` at class-body time.
  That attribute does not exist on Windows, and the miss used to fail
  the import of the entire `neuralosd.api` module. Construction now
  raises a clear error where AF_UNIX is absent; the import is safe
  everywhere.

### libnosd — C client (`clients/c`)

Open a handle, ask a question, free the answer. HTTP/1.1 over a Unix
socket or TCP, zero dependencies beyond libc, one handle per thread,
one connection per call. Refusals surface as a bare token
(`nosd_refusal()`), never a guess. The default route is the primary
(`/ask`); `nosd_use_instance()` pins `/v1/instances/<name>/ask`.
Ships with `example.c`, `nosd_smoke.c` and a Makefile
(`libnosd.a`, `make install`).

### Tests

- Embed tests skip cleanly where the engine is not installed, instead
  of failing the whole suite on CI and on Windows.
- `tests/test_c_client.py` compiles the C client with the system `cc`
  and proves health, version, ask, refusal, named-instance routing and
  auth against live UDS and TCP servers.

## 3.7.1 — plugin source instances can add a backend

`init --source plugin:…` wrote an allow list containing only the source
plugin. That is operator policy, not a scaffold default: the new instance
then refused a backend/sink added later with `--plugin-dir` (for example
`deploy --backend my-backend`). The generated `plugins.json` no longer
writes an allow list; an operator who wants one adds it explicitly.
Verified by scaffolding a source instance and deploying it with a plugin
backend.

Tests: 1,653 passed, 4 skipped.

## 3.7.0 — plugin system

Plugins add capabilities without forking the core. Five kinds share one
versioned manifest and registry:

- **Probe packs** — questions, namespaced by plugin and collision-checked;
  every audit row carries `plugin`, `plugin_version` and `plugin_digest`.
- **Sources** — `init --source plugin:NAME:SPEC --plugin-dir DIR` scaffolds
  an instance from a source plugin's `probes(spec)`.
- **Model providers** — deterministic, Ollama, OpenAI-compatible, or a
  plugin provider. A provider may only name a probe already in the menu and
  supply arguments the probe accepts; the core executes it and the gate,
  masking and audit still apply.
- **Sandbox backends** — `deploy --backend NAME --plugin-dir DIR` resolves a
  plugin backend and calls its `deploy(instance_dir, name=, host=, port=)`.
- **Audit sinks and policy hooks** — sinks receive every masked audited row
  (additive, failure-isolated); hooks can add a refusal, never force an answer.

Other pieces:

- `neuralosd plugin` group (list/inspect/enable/disable/test/new/sources/
  providers/doctor/lock/install) with full help pages;
  `--model-provider` on `ask`/`serve`; `--plugin-dir` where applicable.
- `runtime: "process"` plugins speak newline-delimited JSON-RPC over
  stdin/stdout with a scrubbed environment, per-call timeout and crash
  isolation.
- `plugins.lock` pins versions and sha256 code digests; an operator allowlist
  and optional detached OpenSSL signatures are verified before install.
- Docs: `docs/plugins.md`, CLI map, mkdocs nav, and a shipped example at
  `examples/plugins/hello-probe`.

Tests: 1,653 passed, 4 skipped.

## 3.6.3 — gate fixes found on the live AWS estate

Driving the real `aws` instance end to end exposed three defects.

- **A destructive request could be answered with data.** Action detection
  excused a verb whenever it appeared anywhere in the menu vocabulary —
  including enum VALUES. A bucket literally named
  `do-not-delete-ssm-diagnosis-…` made “delete all buckets” look like a
  question the menu owned, and it returned the bucket list. Verbs are now
  checked against triggers and probe names only. Added the missing
  destructive verbs: stop, start, terminate, reboot, isolate, block,
  unblock, quarantine, revoke, rotate, disable, enable.
- **Lowercase identifiers were unextractable.** A required string argument
  only matched a Capitalised phrase after by/for/from/of, so an AWS id like
  `i-086c400995b1db8f8` never matched and `aws_instance_detail` refused
  `args_not_extractable`. Extraction now accepts a quoted value, a
  Capitalised phrase, or the single identifier-like token; two identifiers
  are treated as ambiguous and refused.
- **`calibrate` could break the golden bank.** Its simulation looked only at
  the top lexical probe, missing the lower-scoring probe whose caged
  argument actually extracts, and its objective traded golden answers for
  trap refusals. On the aws copy it wrote `floor=12`, taking golden from
  12/12 to 7/12. It now mirrors the router's executable-candidate walk,
  treats every golden case as a hard constraint, counts golden refusal items
  as traps, and refuses to write when the banks conflict. The HTTP endpoint
  returns 409 instead of a false 200.

Verified on the live estate: 12/12 golden questions, Windows Server detail
with SSM Online, destructive questions refused `action_intent`, HTTP API
13/13, and the Plasma group end to end. Known residual: a bare region filter
(“running instances in eu-west-3”) is still answered unfiltered.

Tests: 1,603 passed, 4 skipped.

## 3.6.2 — generated Plasma instances on Windows

`neuralosd plasma init` wrote the instance directory raw into the generated
`probes.py` docstring. A Windows path (`C:\Users\...`) therefore introduced
a truncated `\U` escape and the module would not compile — every generated
Plasma instance on Windows was unusable, and the 3.6.1 build-job unit tests
caught it.

The docstring no longer interpolates the path, and a regression test
generates into a Windows-style path and compiles the result.

Tests: 1,598 passed, 4 skipped.

## 3.6.1 — Plasma driver tests on Windows

The 3.6.0 binary build failed its Windows unit tests: the Plasma driver's
fake CLI was a shebang script, and Windows cannot execute one as a
subprocess. The test now invokes `[python, script]`, and
`plasma_bin`/`_run` accept an argv prefix as well as a single executable
(also useful for wrappers and launch shims). No runtime behaviour change.

Tests: 1,597 passed, 4 skipped.

## 3.6.0 — Plasma, driven end to end

Plasma 1.24 publishes its whole CLI as `plasma help --json` (schema
`plasma.help/1`, 179 commands, each with a safety class). neuralOSd now
drives that catalog instead of a hand-written verb list.

- **Catalog client** (`neuralosd.plasma`): validates the schema, indexes leaf
  commands, classifies safety (`read-only`, `plan-gated`, `mutating`) and
  executes argv lists only — no shell, bounded output, timeouts.
- **Read-only commands become probes.** `neuralosd plasma init` saves the
  catalog and writes a `probes.py` exposing every generatable read-only
  command (46 on Plasma 1.24.1) with typed enum/integer arguments, natural
  triggers and the state root/event store baked in. The instance loads
  without Plasma running.
- **Plan-gated actions stay two-step.** `plasma plan` validates the command
  and parameters, runs Plasma's own dry-run and records a local plan plus
  Plasma's plan/approval id. `plasma apply` re-validates, adds `--apply`
  (and `--plan <id>` when returned) and refuses a second application.
- **New CLI group:** `neuralosd plasma {catalog, init, probes, call, plan,
  apply, pending, health}`, with full help pages and a dedicated
  [Plasma guide](plasma.md).
- Commands with required free-form arguments are not probes; they run via
  `plasma call` (read-only) or `plasma plan` (plan-gated) with explicit,
  validated parameters. Unknown commands and option injection are refused.

Verified against Plasma 1.24.1: health, coverage, policy, ledger
verification, approvals, prevention posture and plan/apply all answered
through neuralosd on this host.

Tests: `tests/test_plasma_driver.py` (7); suite 1,597 passed, 4 skipped.

## 3.5.3 — standalone binaries update the launcher again

Found by testing the new updater against a real onefile build: Nuitka runs
from an extracted cache copy, so `sys.executable` is
`~/.cache/.../python`. `neuralosd update` replaced that throw-away copy; the
launcher the user actually runs kept its old version and reported an update
forever.

`update_binary` now resolves the launcher from
`__compiled__.original_argv0` / `argv0`, `NUITKA_ONEFILE_BINARY`, or
`sys.argv[0]` (never a `python*` cache path), and swaps that file. The asset
variant is derived from the same path.

**Bootstrap:** a binary from 3.5.2 or older has the old updater in its own
code, so it cannot fix itself. Update such an install once manually
(reinstall from the release asset or `npm install -g neuralosd@latest`);
every later `neuralosd update` swaps the launcher correctly.

Tests: 1,586 passed, 4 skipped.

## 3.5.2 — generated optional arguments

The 3.5.1 review stopped the router from injecting the first enum value
into an optional argument the question did not name. That exposed a
generated-code defect the old guess had been hiding: the XLSX scaffold's
`formula_scan` declared `sheet` optional in the menu but required in Python,
so "formula scan" raised `TypeError` and the answer lost its body. The
generator now emits `sheet=None`; optional in the menu means optional in the
function.

This also unblocks the 3.5.1 binary release, whose build-job unit tests
caught the failure on every platform.

Tests: 1,585 passed, 4 skipped (with the `data` extras installed).

## 3.5.1 — holistic review fixes

A full review of the CLI, runtime, HTTP surface, integrations and packaging.
Every item below was reproduced before it was fixed.

**Security**
- `--read-only` refused `apply`/maintenance but **not HITL confirmation**;
  `POST /confirm/{token}` now requires a mutable server.
- A chunked or length-less POST body was silently read as `{}`, so
  `apply {"dry_run": true}` became a real apply. Chunked bodies now get
  `411 Length Required` (both `/v1` and the legacy service).
- `serve --instances-dir` ignored `--api-key` and started with **no auth**.
- `DELETE /runs/{id}` could cancel another agent's run; ownership is checked.
- Gateway error bodies were reflected through the 500 envelope (an internal
  service data leak on a caller-supplied URL); gateway URLs are now validated
  and error bodies are not echoed. Mesh routes honour the API call timeout.
- Secret masking missed non-string scalars (`bytes`, `Decimal`, `UUID`),
  PII used as a mapping key, and matched hints by substring (`"pin"` masked
  `shipping`). Cache hits replayed storage-masked answers; PII-bearing
  answers are no longer cached at all.
- `SystemExit` from instance loading escaped as a dropped connection; it is
  now a JSON error (and audited).

**Runtime correctness**
- A probe with several integer args received the same number for each
  (`uid=5, limit=5` for "top 5 orders for user 42"). Multi-int extraction now
  requires an explicit name pairing, else refuses `args_not_extractable`.
- Enum values bounded by non-word characters (`.NET`, `C++`, `50%`) never
  matched; an optional enum was then silently set to the FIRST value.
- Numeric enum values crashed normalisation (`TypeError: len(int)`).
- The multi-word qualifier `on hold` could never be satisfied.
- Golden/trap replays diverted concurrent USER audit rows into the self-test
  ledger; the redirect is now request-scoped (ContextVar).
- A crash during birth-trap proof was recorded as a proven refusal.
- Snapshot labels reject Windows-invalid characters; gossip skips valid JSON
  that is not an object.
- The boxlite **door proxy called an undefined helper**: every proxied
  request returned 502. It now buffers headers/body with an 8 MiB cap.

**Self-update, CLI and docs**
- `update` offers the HIGHEST release, not the newest creation date (a
  backfilled tag no longer regresses the install); PEP 440 `3.5`,
  `.postN` and `.devN` parse; a read-only executable in a writable directory
  updates again.
- `neuralosd help` examples are now **parse-tested**: the suite runs
  argparse over every shipped example, and all mismatched flags, positionals,
  mesh subcommands and docs examples were corrected.
- The SDK version carrier (stuck at 2.9.10) is synced and pinned by a test;
  the npm package is MIT (was Apache-2.0) and ships the licence; the npm
  launcher now executes the installed binary instead of printing usage and
  exiting 0.
- Docs: removed the nonexistent SignPath/Authenticode claim, corrected mesh
  trust/Ed25519 and gateway-default claims, the deploy quick-start, the
  `--model` flag and the smoke/test counts.

Tests: 1,581 passed, 8 skipped.

## 3.5.0 — comprehensive help, built for agents

`-h/--help` is now a real manual, not a flag list.

- Every top-level command (41) and every nested `mesh` (20) and `door` (3)
  command has a full description, its usage line, runnable examples, exit
  codes, a safety note (does it mutate state?) and related commands.
- `neuralosd help` lists the whole surface; `neuralosd help <command>` (or
  `mesh.serve`) prints one page; `neuralosd help --json` emits the complete
  catalogue — descriptions, examples, exit codes and every flag with dest,
  default, choices and required marker — so an orchestrating agent can
  discover and drive the CLI without parsing prose.
- The root help states the refusal contract and its reasons, so an agent
  learns the answer-or-refuse rule before it sends a question.

Also carries the Windows portability fix that prevented the 3.4.0 binary
release: the update tests no longer assume the POSIX atomic-swap outcome,
and editable installs are detected through old-style develop metadata as
well as PEP 660 `direct_url.json`.

Tests: `tests/test_help.py` (8); full suite 1549 passed, 8 skipped.

## 3.4.0 — self-update, verified

`neuralosd update` and `neuralosd version` (plus `neuralosd --version`).

- `update --check` reports current → latest and the exact command that
  would be used; `--json` makes it scheduler-friendly. `update` asks before
  applying; `--yes` is the non-interactive form; `--channel pre` includes
  pre-releases.
- **pip / uv / pipx / uv tool**: the running interpreter's package manager
  performs the upgrade. Editable checkouts are refused with a `git pull`
  hint instead of being half-upgraded.
- **Standalone binaries**: the platform asset is downloaded from the GitHub
  release, its **sha256 from the release metadata is verified**, the old
  binary is kept as `.bak`, and the verified file replaces it atomically.
  Digest-less assets are refused. A lock prevents concurrent updates; stale
  locks are reclaimed. Windows writes the verified file as `.new` and prints
  the exact next step (a running exe cannot be replaced).
- There is **no silent background updater**: no network on import and none
  on ask, preserving the offline, deterministic contract.

Tests: `tests/test_update.py` (20); suite 1538 passed.

## 3.3.1 — real-instance readiness and discovery fixes

Found by driving the API against the host's 21 live instances:

- `/v1/instances/{instance}/health` returned 503 for healthy instances
  whose first trigger needs arguments (`chinook`: `args_not_extractable`)
  or whose live backend exceeds the probe budget (`aws`, `cloudflare` on a
  cold start). A gate refusal now counts as ready; a slow source answers
  `200` with `"degraded": true`; the budget is `?timeout_s=` (1–120,
  default 10). Readiness no longer reports a working instance as down.
- `/v1/instances/{instance}/golden` raised `TypeError` and returned 500 for
  an instance without `golden.json` (`mtn-build`); it now reports an empty
  bank.
- `POST /v1/instances/{instance}/golden/run` writes the self-test ledger
  but ignored `--read-only`; it is now refused like the other mutations.

Tests: `tests/test_api.py` (32); suite 1517 passed, 3 skipped.

## 3.3.0 — maintenance and operator endpoints

The HTTP API now exposes a **fixed allowlist** of maintenance and operator
operations, each typed — never a generic shell:

- **Reads:** `lint`, `gaps` (clustered refusals/partial answers),
  `shadow` report, `synonyms` proposals, `catalog`, the probe-level
  `openapi`, `slo`, `snapshots`, `/v1/system/backends`, `/v1/system/doors`.
- **Mutations:** `golden/run` (self-test ledger), `shadow/{name}/evaluate`
  and `/promote`, `mothball`, `synonyms/apply`, `calibrate` (fits
  `router.json` and reloads), `snapshot`. `--read-only` refuses the mutating
  set; dry-runs remain.
- **Mesh:** `mesh/discover`, `mesh/preflight` (signed local dry-run) and
  `mesh/delegate`, all **off by default** behind `--allow-mesh`; delegation
  keeps the trust policy, hop and loop limits.
- `deploy` and `door` remain CLI-only (different blast radius).

Docs: `docs/api.md`; tests: `tests/test_api.py` (29).

## 3.2.2 — legacy `/ask` compatibility

The first-class API moved the authenticated surface to `/v1`, which broke
existing HTTP smoke clients that post to `/ask`. The pre-3.2 raw-envelope
`POST /ask` is kept: on a loopback server with **no** explicitly configured
key it stays open (matching the old contract); when a key is configured it
requires auth; the `/v1` surface is always authenticated. No other change.

## 3.2.1 — audit durability

The API audit row was appended **after** the response was sent, so a caller
that read `<instance>/audit.jsonl` immediately after an ask could see no row
(the CI test caught the race; it passed locally by timing). The row is now
written before the response. The write remains exception-safe, so a logging
failure still cannot turn an answer into an error. No API surface change.

## 3.2.0 — the first-class HTTP API

`neuralosd serve` is now an authenticated `/v1` API over the same engine,
with a complete OpenAPI 3.1 document at `/openapi.json` and a
self-contained reference at `/docs`. One `ROUTES` table drives both the
server dispatch and the spec, so a path cannot exist in one and not the
other.

- **Auth and safety:** bearer or `X-API-Key`, constant-time compare, key-id
  (SHA-256 prefix) in the audit row, never the key. `--read-only` refuses
  apply/undo/reload (dry-runs remain), `--tls-cert/--tls-key` wrap the
  listener, and a non-loopback bind is refused while the default lab key is
  in use.
- **Surface:** version/instances/health/capabilities/menu/probe/gate/model/
  golden/config/stats discovery; `ask`; typed `probes/{probe}/run`; request
  replay and envelope; plans (`proposed → applied → undone`, 409/410,
  idempotency, per-instance lock); audit rows with a hash chain and
  `audit/verify`; refusals; reload; Prometheus-style metrics.
- **Limits:** 1 MiB body (413), 8 MiB output, per-call timeout (504),
  64 concurrent requests (503), request IDs on every response.
- **Audit privacy:** rows carry `question_sha256`, never the raw question.
- **Multi-instance:** `--instance-dir` is repeatable; the directory basename
  is the instance name.

The HTTP service moved from the unprefixed legacy paths to `/v1`;
`service.serve` remains available for library users and the CLI commands
(`ask`, `audit`, `gate`, …) are unchanged. Legacy `--instances-dir` mode is
still supported. Docs: `docs/api.md`; tests: `tests/test_api.py` (21).

## 3.1.1 — bug check

- **Verification:** only a positive golden item whose `expect_probe` names
  the answering probe can raise an answer to `golden`. Traps
  (`expect_refusal`) and items with no expected probe no longer qualify —
  the "verified" overclaim, fixed at the source. A probe error now reports
  `results_gate: error`.
- **Async runs:** cancelling before the worker acquires the lock no longer
  makes the worker attempt the illegal `cancelled → cancelled` transition.
- **mitmproxy HAR:** `user:pass@` userinfo is redacted from stored URLs.
- **rea:** an explicitly requested missing section is an init error instead
  of silently reading another section; provenance uses `_section` and no
  longer overwrites a record's own `section` field.
- **Scheduler:** names loaded from `schedules.json` are re-validated, so a
  tampered entry cannot write outside `scheduled/`.

Tests: `tests/test_verification_levels.py`, `tests/test_agentic_state_machines.py`,
`tests/test_integrations.py`, `tests/test_scheduler_state.py`; findings K1–K5.

## 3.1.0 — proof bands and three connectors

**Every answer now says which proof it carries.** The envelope gains
`verification`: `execution` (the probe ran and the results gate passed),
`golden` (the exact question is in the human-written `golden.json` bank and
routed to the expected probe), or `refused`. When a golden item has a typed
value oracle, `golden.oracle` is `passed`/`failed`; a mismatch downgrades
the answer to `execution` rather than calling it verified. `oracle_available`
marks a probe that has an independent `truth.json` check. The claim is now
the path, not a promise about the business logic.

**mitmproxy HAR connector.** `neuralosd init --source mitm:capture.har`
reads a mitmproxy HAR export into request rows and scaffolds request count,
status breakdown, failed requests, slowest requests and requests-by-host
probes. `har_rows()` is bounded and tolerant of malformed entries.

**rea evidence-bundle connector.** `neuralosd init --source
rea:bundle.json#findings` reads one section of a rea export (`findings`,
`functions`, `imports`, `strings`, `artifacts`, or a plain list) and
scaffolds count/list plus the generic distinct/aggregate probes.

**Plasma probes extended.** Severity matching is case-insensitive, failed
logons match the event type *or* the 4625 message, and new probes cover
events by severity, top accounts and network events.

Tests: `tests/test_verification_levels.py` (6), `tests/test_integrations.py`
(6).

## 3.0.2 — security review

A security pass over the agentic surface and the deploy path.

- **Identity is bound to a credential.** Per-agent tokens (`acl.json`
  `agents.<name>.token_sha256`) replace self-asserted `agent_id` over HTTP:
  a conflicting claim is `403 agent_mismatch`, the role comes from the ACL
  entry, and an unlisted agent is denied.
- **Cross-agent access closed.** An agent sees only its own `/audit` rows
  and `/runs/{id}`; the operator token sees all.
- **Wide binding fails closed.** `serve()` defaults to `127.0.0.1` and
  refuses a non-loopback bind without a credential; the multi-instance
  server refuses too.
- **Deploy command injection fixed.** The msb start line is shell-quoted and
  the boxlite start file uses a list-based `Popen`; the inner service binds
  loopback instead of `0.0.0.0`.
- **Filename traversal closed** for snapshot labels and schedule names.
- **Resource bounds:** 64 concurrent HTTP workers and a 30 s socket timeout.
- **Role escalation closed** for agent tokens.

See `docs/security.md`; findings I1–I9; tests
`tests/test_security_hardening.py`.

## 3.0.1 — production hardening

A hostile-input pass over the agentic surface, aimed at a commercial
deployment. Found and fixed:

- **Session ids are sanitised** (`safe_name`): a caller-supplied id is
  reduced to a safe filename and hash-suffixed, so it cannot traverse out of
  `.agentic/memory` or collide with another id. Session files are now
  bounded (`max_records`).
- **HTTP bodies are bounded** at 1 MB (413), with a bounded drain so the
  client can read the error; `/audit` streams with a safe limit and answers
  a junk `limit` instead of resetting the connection.
- **ACL budgets are parsed defensively**; a non-numeric value no longer
  raises on every request.
- **Mutating tools require admin** once an `agents` block exists
  (`build`/`shadow`/`mothball`/`delegate`); an instance with no `agents`
  block keeps the trusted-operator default.
- **HITL refuses by name** if the probe disappeared between the token and
  the confirmation, instead of raising `KeyError`.
- **Bounds**: trace counters and per-agent budget maps are capped and
  pruned; the audit query keeps only the newest matches in memory.

Findings H1–H8 are in `docs/audits/findings.md`; the executable contracts
are in `tests/test_agentic_hardening.py`.

## 3.0.0 — every state machine explicit

The agentic surface added mutable state the F-series census did not cover.
This release extends the census (sections 13–19) and makes the new machines
explicit in code, with transition tables and tests:

- **Async runs (`RunStore`)**: `queued → running → done | failed |
  cancelled`, terminal states final. Fixed a cancellation observed during a
  probe being overwritten by the late success, and terminal runs being
  movable again.
- **HITL tokens (`ConfirmStore`)**: `pending → confirmed | expired`,
  single-use, and the three failure answers are now distinct — `invalid`,
  `expired`, `already_used` — instead of one "invalid or expired" string.
- **Scheduler**: fixed a deadlock in `remove()` (a non-reentrant lock plus
  `_save()` taking it again); `schedules.json` and each result file are now
  written atomically with a closed handle; each entry records
  `last_run`/`last_status`/`last_error` instead of only a counter.
- **Traces** are bounded per run (`max_events`) and rewritten atomically
  once the bound is reached.
- The door registry, sidecar provisioning and the MCP instance caches are
  documented in the census; the registry already saved atomically.

Findings G1–G6 are recorded in `docs/audits/findings.md`; the executable
contracts are `tests/test_agentic_state_machines.py` and
`tests/test_scheduler_state.py`.

## 2.9.16 — the agentic surface

An agent harness does not ask once; it plans, retries, delegates and runs
long. The MCP server was a dead end for that caller: it required
`instance.py` + `needle_menu.json` (the scaffolder writes `probes.py` +
`bridge.py`, so `tools/list` crashed), and `tools/call` executed
`fn(**args)`, bypassing the router — no grammar cage, audit row, PII mask,
row cap, results gate, refusal or cache.

**The MCP surface is now the guarded router.** Fourteen tools: `ask`,
`search`, `describe`, `catalog`, `explain`, `health`, `memory`, `trace`,
`delegate`, `discover`, `build`, `shadow`, `mothball`, `confirm`. A refusal
is a result with a machine-readable `refusal` object (`code`, `retryable`,
`suggested_action`, `candidates`, `missing`); answers carry
`content_trust: untrusted` and `provenance`; `describe` exposes a
`tool_version` so a menu change is visible.

**Agent contracts.** `agent_id` / `session_id` / `run_id` are stamped on
the audit row. `acl.json` gains an `agents` allow-list with a per-agent
`role`, `pii` policy and call `budget`. `idempotency_key` replays the first
result instead of executing again. Sessions remember and recall; runs are
traced per episode; probes flagged `confirm=True` pause for a HITL token
instead of firing; mesh delegation (`delegate`/`discover`) and the verified
`build`/`shadow`/`mothball` lifecycle are tools.

**The HTTP service carries the same contracts.** `POST /ask` (sync or
`async: true`), `GET /runs/{id}`, `DELETE /runs/{id}`, `GET /audit`,
`GET /tools`, `POST /v1/confirm/{token}`; `X-Agent-Id` / `X-Session-Id` /
`X-Run-Id`, `Idempotency-Key`, per-agent policy and budget (429 +
`Retry-After`), and the refusal contract on 422. `neuralosd ask --explain`
is a dry run that executes and audits nothing.

## 2.9.13 — a refusal rate needs a sample

**SLO — one refusal was a 100 % rate and a fleet incident.** `refusal_rate()`
breached whenever `asks > 0` and the rate was above the SLO, so a single
correctly-refused ask in a 24 h window paged a scheduler. On a 21-instance
fleet three low-traffic instances flapped to BREACH every window, and
`fleet` exited 1 on the artefact.

A breach now needs a sample. Below `MIN_ASKS_FOR_SLO` (10, `--min-asks N` or
`NEURALOSD_MIN_ASKS`) the window reports `insufficient_data: true` and
`breach: false`; exactly 10 asks is judged normally, and a
`max_refusal_rate` of 1.0 or more can never breach. The rate itself is never
hidden — undersized windows still report `refusal_rate`, `asks` and
`refused`, so thin traffic stays visible. `fleet_report()` carries the new
fields, counts undersized instances in their own additive `undersized`
bucket, and both `slo` and `fleet` render them `n/a` (distinct from `ok`)
and exit 0; only a real breach drives the exit code. The default 40 % SLO,
the window/source/tail semantics and the `ask_audit.jsonl` row contract are
unchanged.

## 2.9.12 — the audit release: fourteen defects, every state machine named

A full audit of the implicit state machines behind the runtime. Every defect
below was reproduced before it was fixed; every fix carries a regression
test, and the census lives in `docs/audits/state-machines.md` with the
reproductions in `docs/audits/findings.md`.

**Actuation — the one-shot guard could be permanently disabled.** The guard
asked whether a plan had EVER been undone, so one early rollback let a later
replay fire the action twice. State is now the plan's LAST transition
(`(none) → DRY_RUN → APPLIED → UNDONE → APPLIED`), a second undo is refused
instead of firing the reverse action again, and apply/undo refuse a
substituted action or target under a plan id (the plan is a promise about
what will be touched). A torn trailing journal line — the normal result of a
crash mid-append — is tolerated and repaired at the writer; corruption with
valid rows after it refuses by name rather than deriving state from a
partial history. Pre-v2.9.10 rows without `op` are read through their flags,
so an upgraded process still refuses a duplicate.

**CLI — `--plan` was a trigger, not a selector (P0).** `neuralosd actuate
--plan <id>` without `--apply` fired the side effect; the rollback spelling
the apply notice itself printed (`--undo --plan`) was routed to APPLY; and a
bare `--undo` silently dry-ran. Firing now requires the explicit `--apply`
word, `--apply` and `--undo` are mutually exclusive, and both require a
plan.

**Service — a role header reset the socket (P0).** The HTTP boundary tested
an undefined `_acl_roles` name, so any request carrying `X-NeuralOS-Role` to
an instance without `acl.json` raised `NameError` and the client saw a
closed connection instead of the documented 403. One `acl_roles()` reader
now serves the resolver and the boundary, and a torn or wrong-shaped
`acl.json` reads as "no roles". `/ready` is documented as authenticated (it
executes a probe); only `/healthz` is open.

**Multi-instance door — malformed questions were answered.** `{"question":
42}` answered "42" and `{"question": ""}` performed a real ask. The door now
mirrors the single-instance contract (malformed JSON, non-object body,
non-string question, empty question → 400) and dispatches on a normalized
path, so `/healthz?lb=1` and `/alpha/ask?trace=1` reach their routes.

**Router — the refusal vocabulary was incomplete, and a corrupt instance
config changed the operating point.** `below_floor`, `ambiguous` and
`comparative` were returned by the gate and written to the audit ledger but
missing from `REFUSAL_REASONS`; they are now declared (`GATE_VERSION` stays
1 — no semantics changed), and an AST test fails if `_gate_decide` ever
returns a literal outside the set. An instance-scoped `router.json` that
exists but cannot be parsed now refuses by name and path instead of silently
falling back to the cwd's thresholds.

**Lifecycle, watch, and hygiene.** `mothballed.json` is written atomically
and read tolerantly (a torn marker no longer reads as "nothing demoted" or
crashes fleet/SLO). A rule's per-rule `webhook` is carried into the alert it
produces, so it is actually delivered. The unreachable `_cmd/gossip.py` shim
is removed, and every `_cmd` shim's argparse-dest contract is now enforced
by a sweep. File handles are closed in `Instance.export`, the bank readers,
and five command modules.

Full suite: 1341 passed, 8 skipped. Bundled itsm golden 13/13, truth 13/13,
invariants hold. Wheel-vs-source differential parity on the gate decision.

## 2.9.11 — one gate, one directory: the calibrated floor belongs to the instance

Three defects found while verifying v2.9.10, reproduced, fixed and
regression-pinned. Two are in the actuation CLI, one is the routing gate
that was reported as "the binary and the wheel disagree".

**Actuate — the CLI could never actually apply.** `neuralosd actuate
--apply --plan <id>` dry-ran forever: the CLI shim read attributes the
argparse parser never defines (`apply_plan`/`undo_plan_id` where the
dests are `plan`/`undo_plan`), so apply and undo were both unreachable
and the blind-apply guard could not fire. The shim now falls back across
the real dest names and `--apply` without a plan refuses with exit 2 and
a message that names `--plan`. Pinned in `tests/test_actuate_cli.py`
(subprocess CLI, argparse-dest contract test that fails if any
`getattr` chain in the shim stops resolving).

**Actuate — the stub executor printed "✓ APPLIED".** The CLI wires
`side_effect = lambda: None`, so a "successful" apply changed nothing on
the host while the journal recorded `applied: true`. The journal may
never claim an effect that did not occur: apply/undo notices now print
an explicit STUB warning and journal entries carry `"stub": true` (and
undo reports echo it). A future real executor flips one flag.

**Routing — `router.json` was read from the process CWD, so the
calibrated floor was a coin flip.** `calibrate` writes the fitted
floor/margin into the INSTANCE directory, but the router looked for
`router.json` in the CURRENT WORKING DIRECTORY only. The same instance
answered differently depending on which directory the CLI was launched
from: launched inside the instance dir, "list the distinct tiers"
against a floor-30 calibration refused `below_floor`; launched from the
parent, the floor silently fell back to the default 3.0 and the same
question was answered. Reproduced with a SINGLE v2.9.10 binary from two
directories — this is the v2.9.10 "wheel vs binary gate divergence":
same source, different launch directory. Thresholds are now resolved
from the instance directory first (cwd stays as a legacy fallback), and
a new CI job (`verify-release.yml` → `differential`) asks the same
calibrated question of the published binary and the wheel from a parent
directory and asserts byte-identical gate decisions on every release.

**Routing — the entity bypass was switched off by a coincidence word.**
The gate's bypass (`any extracted value appears in the question →
skip floor, margin and qualifier checks`) counted values that
`extract_args` had filled from an OPTIONAL argument's default — an enum
fallback like "all", a default page number, `status="open"`. A sentence
that merely contained that word turned a weak sub-floor match into a
confident answer. Worse, enum extraction is substring-based, so a
default value appearing as a word is indistinguishable from one the
question deliberately named. Bypass now requires a NON-DEFAULT argument
(no `required: False`, no `default`) whose value the question contains;
required args only ever hold genuinely extracted values. Optional-arg
questions must now be carried by their prose score — conservative by
design. The scoring term (`ARG_MATCH_BONUS`) keeps its original
behaviour.

**Publishing the gate decision path.** `NEURALOSD_GATE_TRACE=1` prints
one JSON line to stderr — probe, score, floor, margin, per-probe gate,
args_seen, extracted args, decision — for every gate evaluation,
identically in the wheel and a frozen binary; `Router.last_gate_trace`
keeps the last decision for tests. A build-vs-build divergence is now a
two-line diff, and the differential CI job asserts the decision path is
published by both builds.

Pinned in `tests/test_gate_trace_and_config.py` (11 tests: instance-dir
resolution, cwd legacy fallback, default-word bypass, named-optional
non-bypass, required-enum bypass, trace contents, stderr publication,
trace-off by default). Full suite: 1254 passed, 8 skipped. Bundled itsm
golden 13/13, truth 13/13, invariants hold.

## 2.9.10 — one-shot actuation, intent-faithful routing, a bounded ask cache

Three defects reproduced in the wild, fixed and regression-pinned.

**Safety — actuation is one-shot.** Re-running `--apply --plan <id>`
fired the side effect a second time (duplicate firewall rule, a host
isolation applied twice — whose second application could defeat the
first undo). The APPLY branch only ever checked that a dry-run with the
plan id existed; nothing refused an applied → applied transition. State
is now read from the journal — durable, because the CLI is a new process
every time — and `dry_run → applied → undone → applied` is the only
legal path. A replayed `--apply` is refused by name and pointed at the
undo path. There is deliberately no `--force`.

**Routing — the breadth term measured repetition, not coverage.**
`score_probe`'s breadth bonus was `1.0 * sum(overlaps)`, which grows with
the NUMBER of triggers: a probe with 22 variants of "<qualifier>
detections" outranked (32.3 vs 22.3) the probe whose single trigger was
the question verbatim — "are detections increasing" routed to the
detections listing, and a dispositions probe ranked below the detections
probe, so the discard gate refused a question the instance could answer.
Breadth now counts the DISTINCT question tokens any trigger covers —
bounded by the question length, therefore not gameable by adding
synonyms. Best-term, exact-phrase bonus, name/description terms and the
unconsumed-argument penalty are untouched; the bundled itsm golden bank
re-runs byte-identical. `neuralosd lint` now reports `trigger_spam`:
probes holding ≥ 3 trigger variants that share ≥ 80 % of their tokens
(advisory — legitimate paraphrase clusters trip it too; collisions
remain the failing condition).

**Cache — dead entries accumulated forever.** `_cache_load()` correctly
refused entries with a wrong `menu_version`, past the TTL, or malformed
payloads — but `_cache_store()` only ever appended, so refused rows
accumulated for the life of the instance (measured: 13 live keys inside
a 2.5 MB `.ask_cache.json`, every ask re-serialising the whole file).
The store now evicts dead states on every write and caps the cache at
`CACHE_MAX = 500`, keeping the newest. No migration, no rewrite of
legacy rows, no fabricated timestamps: existing files keep loading and
are pruned on the next write.

## 2.9.8 — durable open errors name their cause

Found seconds after shipping 2.9.7, driving `--durable` against a
models.json custom provider on a real host: the bridge's open op returns
a precise error (`provider superagent unavailable: no built-in module`) —
but the driver discarded the open response, so the first submit raised
the misleading `pi durable submit: not open` instead. The cause was
visible only in the bridge's stderr.

`DurableBuilder.open()` now raises `SystemExit` with the bridge's message,
the same contract submit already had — and the usage doc's claim that
"the bridge says `provider <name> unavailable`" is finally true at the
user's terminal.

## 2.9.7 — durable bridge: it ships, and it launches anywhere

Two defects in the `--durable` path, found by wiring pi builds on a real
host:

**1. `pi_durable_bridge.mjs` never shipped.** The file lived in the source
tree, so every dev checkout worked — but `[tool.setuptools.package-data]`
listed docs, skills and templates and NOT `*.mjs`. Every pip install of
2.9.6 (and earlier) contained a `pidurable.py` whose bridge script did not
exist: the node child died instantly with module-not-found and the driver
surfaced it as a bare `BrokenPipeError` on the first submit. The
pi_durable doctor check could not catch it because it only verifies that
node can import the npm packages, not that OUR bridge exists. Binary
releases were unaffected (Nuitka bundles the source tree directly).

**2. Even when shipped, the bridge could not load.** A bridge file's ESM
imports resolve from the FILE's own directory walking up — never from the
cwd. A pip-installed bridge (site-packages) can therefore never import
`@earendil-works/*`: the packages live in some unrelated node_modules the
bridge's ancestry never reaches. Dev checkouts only worked by accident
(the repo's own node_modules sat above the source tree).

- `*.mjs` is now in package-data; the wheel carries the bridge.
- `pi_durable_command` walks up from the instance dir (exactly like node)
  to find the node_modules holding `@earendil-works/pi-durable`, stages
  the packaged bridge into `<dir-of-node_modules>/.neuralosd-bridge/`,
  and launches it from there — every `@earendil-works/*` import resolves.
  The stage is content-compared against the packaged copy on every build
  (self-heals upgrades and hand-edited corruption); without any
  node_modules it falls back to the packaged path.
- `pi_durable_available()` (doctor) now also verifies the packaged bridge
  file exists, so defect class 1 fails at doctor time, not at a user's
  `--durable` invocation.
- New `tests/test_packaging_completeness.py`: every non-.py file under
  `src/neuralosd/` must be matched by package-data patterns (any future
  loose file fails CI at test time), plus staging/fallback/staleness
  tests for the launcher.
- Documented the provider split: one-shot builds accept every
  models.json custom provider (pi CLI resolves them); durable builds
  accept pi-ai built-in providers only.

## 2.9.6 — audit: every refusal dated + self-test traffic out of the SLO

Two defects were corrupting the fleet refusal-rate SLO — the number the
whole fleet reads as "how often does neuralOSd honestly decline":

**1. One refusal branch emitted undated, mode-less rows.** The
`model_fallback is None` branch (empty retrieval or unextractable args with
no model to ask) built its NoResults envelope by hand and skipped the two
keys every other refusal carries: `ts` and `mode`. A `neuralosd slo
--window 1h` read therefore counted the refusal (the row exists) but could
not DATE it — the windowed denominator silently dropped those refusals, so
a fleet refusing hardest exactly when the model was absent looked
suspiciously healthy. The branch now routes through the same `_refuse()`
path as every other refusal: full envelope (`ts`, `mode: "refused"`,
`refusal_reason`, `probe: null`, `results: null`), and the uniform prose
`refused (reason): the menu cannot answer this confidently, and guessing
is worse` replaces the old one-off sentence. The bare token in
`refusal_reason` is unchanged (`no_probe_matches`, `args_not_extractable`,
...) — clients branching on the token see no difference.

**2. Self-test traffic was counted as user refusals.** Every `neuralosd
golden` / `truth` bank replay, every periodic `/ready` watchdog tick and
every trap-synthesis verification appended to the SAME `ask_audit.jsonl` a
fleet's SLO reads — so a CI that replays its 40-question bank every 5
minutes multiplied the denominator with machine traffic while the
"refused" numerators climbed on trap rows. Every audit row now carries a
`source` stamp — `user` | `watchdog` | `golden` | `trap` | `serve` —
applied once at the `_audit` choke point (on a copy: cached envelopes are
re-audited on cache hits and must not leak a stamp). Bank replays write to
a SEPARATE ledger: `ask_audit.selftest.jsonl`, overridable per run with
`neuralosd golden --audit FILE` / `neuralosd truth --audit FILE`, or per
environment with `NEURALOSD_AUDIT_FILE`. The user ledger is restored on
even a crashed run. `neuralosd slo` (and the `refusal_rate()` reader)
gains an opt-in `sources=("user",)` filter and reports `rows_missing_ts`
for pre-2.9.6 rows instead of inventing dates for them: **no in-place
migration, no fabricated timestamps, no default denominator change** —
dashboards only move if you opt in to the filter.

Also: the mesh door (`neuralosd mesh ask`, the Synapse `SERVE` handler)
and HTTP `/ask` stamp `serve`; `/ready` stamps `watchdog`; the strict
discard path now emits the complete refusal schema with its long-registered
but never-emitted `dropped_filter` token; the SDK no longer truncates the
422 body to 300 chars before parsing, which silently turned any refusal
with a rich envelope into `reason=None`; and `refusal_body()` output is
byte-identical to the ledger row for the same ask.

Backwards compatible: additive keys only, refusal tokens unchanged,
`/ready` and multi-mode auth contracts untouched, existing ledgers are
read as-is (legacy rows count as `user`, as they always implicitly were).

## 2.9.5 — serve: multi-instance startup crash + auth enforcement

Two defects in `neuralosd serve --instances-dir` (multi-instance mode), both
shipped in 2.9.4 and every 2.9.x, both first hit in the published Windows
binary:

**1. Startup crash (all platforms).** `serve --instances-dir DIR` died before
binding a socket with `NameError: name 'os' is not defined` — `run_multi()`
uses `os` four times but only `run()` (the single-instance path) had an `os`
binding, via a function-local import. The CLI layer was the one layer
tests never exercised: `tests/test_multi_instance.py` built
`MultiInstanceServer` and `make_handler` directly, skipping the code that
ships. Fixed by hoisting `os` to a module-level import; an AST sweep of the
whole package for the same defect class (a name whose only binding is a
sibling function's local import) found no other instances — the remaining
candidates are all closures over an enclosing function's import. Also added
`src/neuralosd/__main__.py` so `python -m neuralosd` works like the console
script (it previously died with "cannot be directly executed", which is why
the subprocess smoke test needs it).

**2. Auth bypass.** `--auth-token` / `$NEURALOSD_API_TOKEN` was resolved and
enforced only by the single-instance path. Multi mode never read the token:
`serve_multi()` had no auth parameter and `multi.py` had no Authorization
check and no 401 anywhere — so binding wide with a token served every
instance's data unauthenticated, with none of the loud warning the
single-instance path prints. Multi now matches the single-instance contract:
with a token configured, every route except `/healthz`, `/{name}/healthz`
and `/{name}/ready` requires `Authorization: Bearer <token>` or
`X-API-Token: <token>` (constant-time compared, same 401 body); startup
prints `[token auth ON]` / `[NO AUTH]`; a non-loopback bind without a token
prints the same loud warning (existing policy is warn-then-bind — the
silence was the dangerous part). Routing, response shapes and lazy loading
are unchanged; no new dependencies.

Test discipline: the new CLI-layer tests call `run_multi()` with a real
argparse namespace and two minimal instances, one test shells out to
`python -m neuralosd serve --instances-dir ...` (a crash before bind can only
be caught in a subprocess), and the auth tests pin the full 401 matrix.
Every new test fails on 2.9.4 and passes after.

**Release verification for the artefacts themselves:** new
`verify-release.yml` workflow (manual dispatch, takes a tag) downloads the
published binaries from the GitHub release and — on a real windows-latest
runner, where 2.9.4 crashed — re-runs the CLI smoke suite plus a
multi-instance regression: clean missing-dir failure (no NameError), server
up, `/healthz` open, `/instances` and `/{name}/ask` 401 without credentials,
Bearer and X-API-Token reach both instances.

## 2.9.4 — mesh hardening: preflight, provenance, trust, verification

> Numbering note: 2.9.3 was consumed by the component auto-updater between
> here and the mesh work below (boxlite 0.11.0 → 0.12.0 — a dependency-only
> release with no code changes). PyPI never reuses a version, so the mesh
> release ships as 2.9.4. The auto-updater now bumps ALL FOUR version
> carriers (pyproject, runtime `__init__`, SDK `__init__`, npm package.json)
> — 2.9.3 left the SDK and npm behind on 2.9.2, which broke the
> versions-equal-across-the-board invariant that
> `tests/test_component_versions.py` pins.

The Synapse-gateway integration grew from "a REST client and an ask loop" into
a protocol: every verdict carries its versions and a signature, callers are
classified before anything crosses the boundary, and a peer can be asked
*would you answer this* before anyone pays for a round trip.

**Preflight — `Router.dry_run()` / `MeshAgent.preflight()` / `mesh preflight`**
- `Router.dry_run(question)` is the decision half of `ask()` with the
  execution half removed: same normalisation, same action-intent pre-check,
  same retrieval, same argument extraction, same calibrated gate — but no
  probe runs, nothing is cached, nothing is audited. Returns `would`
  (`answered` / `refused` / `defer_to_model`), `would_answer`, `probe`,
  `refusal_reason`, the score vector and `gate_version`. Kept honest by a
  conformance test that asserts dry_run agrees with ask() on every fixture
  case, in both directions, with matching refusal reasons.
- `MeshAgent.preflight(q)` publishes that decision with the menu/gate/protocol
  versions and a signature block — the discovery ping a mesh caller makes
  before delegating.
- `neuralosd mesh preflight <instance> "question"` exits 0 when the instance
  would answer, 2 when it would refuse; `mesh ask --delegate` and
  `mesh delegate --preflight` use it to skip peers that would only refuse.

**Provenance — every verdict says what produced it**
- Answers and refusals now carry `menu_version`, `gate_version` and
  `mesh_protocol_version` (1). A peer that cached an answer can detect menu
  drift instead of reusing a stale one.
- `answer_hash()` is deterministic over the *sent* view (`ts`, `latency_ms`,
  `cached` and friends excluded); `sign_envelope()` signs that hash —
  hmac-sha256 when `NEURALOSD_MESH_KEY` is set, plain sha256 integrity-only
  otherwise — and `verify_signature()` returns `(ok, reason)` with bare
  reasons (`signature_ok`, `tampered`, `unsigned`, `integrity_only`,
  `no_key`, `bad_signature`, `unknown_alg`). Redaction happens BEFORE
  signing: the signature always matches what was sent.

**Trust classes — what crosses the boundary, applied uniformly**
- `TrustPolicy.for_level()` over `self` / `trusted` / `known` / `untrusted`
  decides four toggles: expose the score vector, expose candidates, expose
  the discarded-filter ledger, allow the caller to delegate through us.
- Redaction is labelled: a `known` caller sees a `confidence_band`
  (high ≥ 2×floor, medium ≥ floor, low below) instead of raw scores, and a
  withheld filter ledger is marked `"ledger": "withheld"` so the accounting
  looks withheld, not absent. The band is computed BEFORE redaction —
  redaction may hide how confident, never lie about it. `untrusted` callers
  get `"delegation_allowed": false`.
- Capabilities advertised to the mesh carry probe triggers and argument
  TYPES, never enum VALUE lists: a stranger who can read the values can read
  the rows.

**Protocol negotiation**
- `handle(mesh_protocol_version=2)` answers `incompatible` with bare
  `error_code: "mesh_protocol_mismatch"` — gate vocabulary (`refusal_reason`)
  is never faked for a protocol problem.

**Peer discovery with the router's own scorer**
- `discover_peers(transport, question, self_id)` scores published peer
  capabilities with the same tokeniser that routes local questions: probe
  triggers first, bare skill names as fallback, generic-intent words ignored.
  Malformed directory entries are skipped, self is excluded, results are
  capped. With `preflight=True` each shortlisted peer is asked would-you-
  answer; refusers are dropped, a peer without the verb is kept but marked
  unverified (`would: None`), other errors marked `unreachable`.

**Honest delegation — `delegate_to_peer()`**
- Refusals travel as refusals: a peer's `refused` verdict surfaces with its
  own `refusal_reason`, not as an error. An answer is verified against what
  the peer ADVERTISED (probe known, results non-empty, menu/gate/protocol
  current) and stamped `verified: true` / `answered_unverified`.
- Safety rails: visited-set loop detection, a hop budget (`MAX_HOPS=3`), a
  deadline checked before the call and mapped onto the socket timeout, and
  transport failures carrying bare error codes (`unreachable`, `timeout`,
  `rate_limited`, `gateway_error`).
- The legacy call shape is preserved: `result["response"]` stays the raw
  peer response, `result["peer"]` the peer id.

**Registration and heartbeats**
- `MeshAgent.register()` builds the versioned registration blob without
  touching the network; publishing is explicit (`transport.register(reg)` /
  `mesh register --publish`).
- `heartbeat()` detects menu drift against the previous beat;
  `heartbeat_loop()` is bounded (`max_beats`), annotates publish failures
  with the error code, and tolerates transports without the verb.

**Gossip — proposals, never auto-application**
- `gossip_blob()` exports gap fingerprints (sha256 pairs, questions never
  leave the edge) with the menu digest. `explain_fingerprints()` inverts
  them OWNER-SIDE only: given the fingerprints plus your own raw audit, you
  recover token clusters — a stranger holding only the fingerprints recovers
  nothing (`known: false, tokens: []`).
- `propose_triggers()` now carries an honest verdict per cluster:
  `covered` (already in the menu), `extend_trigger` (every core token known
  somewhere in the menu — a phrasing variant), `new_subject` (a token NO
  probe knows — a trigger would teach the router to answer a question the
  probe cannot; it needs a new probe) and `new_probe` (nothing scores).
  Proposals remain advisory.
- `cluster_gaps()` accepts bare question strings as well as audit dicts.

**Transport**
- Retries only what is provably idempotent: GETs, and POSTs carrying an
  idempotency key (explicit or derived from `taskId`) — which also travels
  on the wire as an `Idempotency-Key` header so a gateway-side retry
  collapses onto the same work. Everything else fails fast. Backoff is
  `min(2.0, 0.25·2^attempt)` over retryable codes only.
- HTTP errors map to bare codes (`401/403 → unauthorized`, `404 →
  not_found`, `409 → conflict`, `429 → rate_limited`, `502 → gateway_error`)
  and an unreadable error body no longer masks the mapping.
- Deadlines (`Deadline.from_ms`) bound the socket timeout from above
  (`max(0.1s, min(timeout, remaining))`); a spent deadline refuses before
  any call.

**CLI (`neuralosd mesh`)**
- New subcommands: `preflight`, `delegate`, `gaps`, `verify`, `register`,
  plus `discover --preflight --json`, `serve --publish --heartbeat`, and
  `ask --delegate --preflight --max-hops --deadline-ms --trust`. Exit codes
  are contracts: preflight 0/2 by would-answer, delegate 0 only when the
  answer verified, verify 0/1, ask 2 on refusal unless delegation produced a
  response.

**Tests** — 98 new: the dry_run conformance suite (agreement with ask() on
all 16 gate cases, side-effect freedom, out-of-range parity, envelope shape)
and the mesh protocol suite (preflight, provenance, trust matrix, signatures,
discovery, delegation, gossip, transport retry, deadlines).

## 2.9.2 — Windows console crash on `docs`

- `neuralosd docs usage` (the first command a new user runs) exited 1 with
  `UnicodeEncodeError: 'charmap' codec can't encode characters` on Windows,
  where the console defaults to cp1252 — and on any POSIX C locale, where it
  defaults to ASCII. The CLI now reconfigures stdout/stderr with
  `errors="replace"`, so an unrepresentable glyph degrades to a placeholder
  instead of taking the command down. Found by the new
  `.github/workflows/robustness.yml` windows-latest job, which is why that
  matrix exists.
- Regression test simulates a cp1252 stream, so the crash is caught on every
  platform, not only on Windows.

## 2.9.1 — robustness sweep (false positives, false negatives, edge cases)

An adversarial hunt across the router, the HTTP service, the SDK and the
source connectors. Every fix below started as a failing case in
`tests/test_edge_case_hardening.py` or `tests/test_service_refusal_contract.py`.

**Correctness / false answers**
- Duplicate probe names are now a hard error (`ValueError`) at `Router`
  construction — before, the first definition won silently while the menu,
  OpenAPI and chains disagreed about which one was live.
- Cyclic probe results no longer `RecursionError` the audit/masking pass;
  cycles render as `"<cycle>"`.
- `Decimal` / `date` / `datetime` / `bytes` in a result no longer 500 the
  service — results are coerced to JSON-safe values (`jsonable`) after PII
  masking.
- Enum argument matching now prefers the longest match, so
  `"count unpaid records"` cannot lose to a shorter enum value that happens
  to appear first in the list.
- A probe is no longer charged `UNCONSUMED_PENALTY` for the word it is NAMED
  after. The rescue compared a surface form (`status`) against a stem
  (`statu`) so it never fired, and `breakdown` — which merely declares
  `status` as an enum value of its `dimension` arg — out-scored
  `distinct_status` on that probe's own trigger `"status list"`.
- `neuralosd init` no longer writes preposition-only triggers (`"by"`,
  `"per"`) into the generated `breakdown` probe; a one-word trigger any
  question containing "by" can hit is a false-positive magnet.

**Refusals (false positives + false negatives)**
- Numeric arguments in prose: `"top 1,000 customers"` parses as 1000 (was 1)
  and is refused as `out_of_range` rather than silently clamped.
- `"last -5 days"` keeps its sign, so the range check refuses it instead of
  quietly answering about the last 5 days.
- Dates and times (`2026-10-31`, `31/10/2026`, `2026-10`, `14:30`) are
  stripped before argument extraction, so a date is never mistaken for a
  limit.
- Empty-result and strict-discard refusals now carry a bare-token
  `refusal_reason` (`no_results_produced` / `dropped_filter`) — they used to
  ship only a human sentence.
- `ask()` rejects non-string questions with a typed `TypeError` instead of
  failing deep inside tokenisation.

**Wire contract**
- `service.py` and `multi.py` no longer flatten refusals to
  `{"error": "no results produced"}`: the 422 body is the full envelope with
  `refusal_reason`, so `RefusalError.envelope["refusal_reason"]` works over
  HTTP exactly as it does in-process. Documented in `docs/sdk.md`.
- OpenAPI argument schemas emit `type: "string"` for enum args (was the
  invalid `type: "enum"`) while still carrying `values` **and** `enum`.

**New guards shipped with this release**
- `scripts/fp_fn_sweep.py` — precision/recall sweep over the shared refusal
  fixture: trigger recall, labelled answers, refusal precision, trigger
  collisions, noise stability. Exits nonzero on threshold violation. A trigger
  that routes to its probe and is then honestly refused for a missing required
  argument (`args_not_extractable`) counts as `arg_gated`, not as a miss — the
  router found the right probe; the question just did not say which one.
- `scripts/malformed_input_sweep.py` — 14 hostile-file cases (truncated
  cache, wrong top-level types, bad timestamps, non-JSON bodies, hostile
  strings).
- `.github/workflows/robustness.yml` — runs the suite plus both sweeps on
  ubuntu/macos/windows.


## 2.9.0 — Plasma EDR integration (all four layers)

- **L1**: `plasma:` source — reads events.jsonl, validates, counts parse errors. Dispatch order fixed.
- **L2**: security probes — critical_alerts, failed_logons, new_scheduled_tasks, events_by_type, events_by_host.
- **L3**: verified-answer loop on security data.
- **L4**: actuation with proof — dry-run → apply → undo.


## Documentation — production deployment guide

- Usage §12: honest production-readiness statement (solid / young /
  known gaps) + a 6-point operational checklist (token auth, golden
  bank + CI badge, SLO monitoring, drift audit, sidecar, trap bank).
- Usage §6e: streaming ingestion, federation gossip, roles management —
  with full command examples and bounded/lifetime guarantees.
- Reference: `neuralosd.watch` module; gossip and roles CLI in the
  command table; `resolve_role_instance` in service.
- Cookbook: production deployment checklist recipe (7 steps).

## 2.8.5 — gossip self-ingestion fix

- `gossip-pull` no longer self-ingests its own `gossip_state.json` as a
  fake peer (found live on the chinook instance). Stale self-ingested
  entries from previous runs are purged on load.

## 2.8.4 — release-pipeline hardening (gossip + watch, released)

- v2.8.3 never made it to PyPI: the release tag was created before
  pyproject.toml was bumped, so `python -m build` packaged 2.8.1 again
  while the sidecar test correctly refused to install a nonexistent
  neuralosd==2.8.3. pyproject and __init__ are now pinned equal by test,
  and the version-drift class is closed.
- Contents (built + verified on host + all 5 platforms via the v2.8.3
  CI unit runs): federation gossip protocol (push/collect/validate/merge)
  and streaming ingestion (`neuralosd watch`: bounded buffer, offset
  tails with rotation, threshold rules, webhooks).

## 2.8.3 — skipped (version drift, never published)

## 2.8.2 — gossip CLI import fix

- `neuralosd mesh gossip-push/pull` crashed on first real use:
  `from ..loop import` inside neuralosd.cli (a top-level module) escapes
  the package. Absolute imports + extracted helpers. Found by testing
  gossip-pull against a real converted instance on this host.

## 2.8.1 — federation gossip + streaming ingestion

- **Federation gossip (the protocol)** — `mesh gossip-push` publishes the
  local fingerprint blob to trusted peers via the gateway mailbox;
  `gossip-pull` collects and validates peer blobs (malformed fingerprints
  dropped, counts capped, deduped per peer); `gaps --federation-dir`
  reads the gossip state for mesh counts. Validation BEFORE send and on
  arrival: a misbehaving edge cannot poison or flood the mesh.
- **Streaming ingestion** — `neuralosd watch` tails syslog files /
  journald into a bounded buffer, evaluates threshold rules over sliding
  windows (per-cycle new events — no endless re-firing), and delivers
  alerts to webhooks. Offset-based tails with rotation detection.
- Docs: index + changelog for 2.8.1; smoke +1 watch cycle.

## 2.8.0 — joins for every source + roles management — joins for every source + roles management

- **All-source joins** — `--extra-source` accepts any init source (sqlite,
  xlsx, json, api with caged credentials, csv); the generated bridge
  dispatches per kind, and `--on name:key=key` joins deterministically.
  Fixes a silent CLI bug: `--extra-source` was dropped by a
  dest-name mismatch (singular vs plural) — found by the smoke suite,
  never caught by tests that called init.run directly.
- **Roles management** — `neuralosd roles` (set/list/show/remove) with
  live-menu validation, row-filter format checks, and a journal
  (acl_journal.jsonl). serve gains per-request roles via
  `X-NeuralOS-Role` (403 on unknown roles).
- **Bug**: the RBAC row cage filtered rows but left the probe's own count
  — the role saw "1 row" and "count: 2" at once. Caged views are now
  self-consistent.
- Smoke +6 (sqlite-extra joins, roles round-trip): 56 checks.

## 2.7.1 — smoke determinism

- The mothball smoke check asserted an anchor guess that flipped under
  Windows coarse clocks (same-second asks tie). It now asserts the
  platform-invariant behavior instead: the demoted probe refuses, the
  surviving anchor still answers. Windows binary run green.

## 2.7.0 — Pi Durable + doctor + loop optimizations

- **Pi Durable integration** — `neuralosd build "<capability>" --durable`
  runs the build conversation in a **Pi Durable** harness
  (@earendil-works/pi-durable): storage-backed (SQLite in the instance
  dir), crash-resumable, submissions exactly-once by a stable requestId
  (hash of instance+question). A crashed or interrupted build re-attaches
  with `--resume` — the in-flight reasoning survives. The same
  verification pipeline applies (banks untouched, instance loads, banks
  green, closure) — and on failure the files are restored while the
  conversation storage is KEPT for --resume. Ships
  `pi_durable_bridge.mjs` (line-JSON bridge over the Pi Durable API) and
  `neuralosd pi durable --status|--steer|--stop` operator ops.
- **`neuralosd doctor`** — one command that health-checks every
  integration (pi, Pi Durable, agent-browser, Temporal CLI+SDK, synapse
  token, openpyxl, the instance's own banks) with JSON output and an exit
  code. Exit 1 = something needs attention.
- **Builder prompt enrichment** — build prompts now carry the bridge's
  function inventory, existing probe names, and a data sample row up
  front: fewer exploration steps, higher first-shot success.
- **Bounded audit reads** — `slo`/`gaps`/`fleet` read audit logs with a
  line cap instead of loading multi-GB files whole.
- **Durability bug found by testing**: bank replays went through the ask
  cache — a "verification" could pass on a cached answer. Bank replays
  now always exercise the real code path.
- Tests: 969 passed (22 new incl. durable exactly-once, crash-resume,
  restore-on-failure, doctor), smoke 49.

## 2.6.1 — three bugs found testing pi on the real global-superstore instance

- **Bank replays went through the ask cache** — a "verification" could pass
  on a cached answer and never exercise the real code path. `golden_run`
  now bypasses the cache (the cache is for serving; replays verify).
- **Build gated on absolute bank health** — one stale auto-trap blocked
  every build forever. The gate now measures the DELTA: pre-existing
  failures are warnings, never attributed to the builder; only NEW
  failures block. The baseline replay runs before the backup snapshot
  (the baseline load births the auto-traps).
- **Stale-trap retraction** — `retract_stale_traps` removes
  auto-synthesized traps whose probe left the menu; human-written traps
  are never touched.

Found live: global-superstore's trap bank had 3 pre-existing failures
(breakdown hijacking "X values" phrasings for probes removed earlier).
With the fixes, the pi build delivered `unique_customers=1590` —
independently verified against the raw CSV — and a second build on the
rebuilt US superstore delivered `top_subcategory=Copiers` (55,617.82),
also independently verified.

## 2.6.0 — pi as builder and operator (out of the box)

- **`neuralosd build "<capability>" --instance-dir .`** — natural language
  in, VERIFIED capability out. The pi coding agent (headless:
  `--print --no-session`, scoped: extensions/MCP/skills/context-files off)
  works inside the instance directory and writes the probe code. Neuralosd
  then judges: the banks must be byte-identical, the instance must load,
  and both banks must replay green. Any failure — including pi tampering
  with traps.json or producing code that doesn't load — RESTORES the
  instance to its pre-pi state and reports honestly. Default model:
  `z-ai/glm-5.3-flash` (openrouter); override with `--model`/`--provider`
  or `$NEURALOSD_PI_MODEL`.
- **`neuralosd pi ask "<question>"`** — operator mode: pi investigates
  using the CLOSED LIST of neuralosd commands (gaps, slo, receipts,
  synonyms, drift); its runs are audited subprocesses in the instance dir;
  answers flagged as untrusted assistant output.
- **`neuralosd pi --setup`** — checks pi, resolves the model for the
  provider, and verifies with a live one-shot ping; unknown models point
  at `pi --list-models`.
- The v2.1.0 birth-trap contract holds for pi-built probes: the trap is
  banked at first load, proven by the conforming router.
- e2e-tested against the REAL pi + glm-5.3-flash: "build a max-units
  probe" → probe written, trap born, banks green, instance answers 200.
- Tests: 948 passed (19 new incl. the live e2e), smoke 49.

## 2.5.0 — synapse-gateway (for real) + Temporal durable execution

**Synapse-gateway — the REAL wire (bug fix + out-of-the-box messaging)**
- **Bug fix**: the previous client spoke INVENTED endpoints (`/discover`,
  `/request` on port 8090) that no real gateway answers. The transport now
  speaks the documented REST surface: `/api/mesh/agents`, `/api/mesh/dispatch`,
  `/api/mesh/tasks`, `/api/mesh/mailbox`, `/api/mesh/health|status|trust` —
  Bearer-authenticated, default gateway `http://127.0.0.1:3000`.
- **Token caging**: the token resolves from `REACTORPRO_GATEWAY_TOKEN` or the
  gateway.env file (`LIVEAGENT_GATEWAY_TOKEN=...`) at ask time — never stored
  in instance files.
- **Agent2agent messaging, out of the box**: `neuralosd mesh send --target
  <peer> "question"` (synchronous dispatch, reply read payload.text →
  payload.output, error envelopes carry the mesh code, replies flagged as
  UNTRUSTED REMOTE OUTPUT); durable tasks (`mesh task-create/--status
  --refresh/--cancel/--retry` — caller-minted idempotent taskId);
  `mesh mailbox` (fire-and-forget, at-least-once); `mesh agents`/`trust`.
- **`mesh setup`** — checks token resolution + gateway reachability, and
  points at `pip install synapse-gateway` when you want to host one.

**Temporal — durable execution, out of the box**
- The loop's recurring work is now DURABLE ACTIVITIES: plain JSON-able
  functions (golden_run, gaps_mine, shadow_evaluate, snapshot_pin,
  drift_audit) — unit-testable with NO Temporal server.
- `neuralosd temporal --setup` checks the Temporal CLI, a reachable server,
  and the temporalio SDK — each failure names its fix (`brew install
  temporal` / `temporal server start-dev` / `pip install temporalio`).
- `neuralosd temporal worker --instance-dir . --task-queue neuralos` runs a
  durable worker; `temporal schedule-create --cron "0 2 * * *"` builds the
  exact CLI call for a recurring loop schedule.
- `neuralosd temporal --run-activity golden_run --instance-dir .` runs any
  activity directly — no server needed.

Tests: 930 passed (22 new), smoke 48 (temporal activity block is
server-free).

## 2.4.1 — `neuralosd browser --setup`

- **Consent-gated agent-browser install** — `neuralosd browser --setup`
  checks for Node/npm, installs the agent-browser CLI via
  `npm i -g agent-browser` (prompting first; `--yes` for non-interactive
  runs), and verifies with a **live snapshot ping** (open example.com +
  snapshot + close). Already installed → never re-installs, just pings.
- **Honest failure modes, each pinned by a test**: no Node = error naming
  the prerequisite (npm never invoked); prompt EOF on a non-interactive
  stdin = a safe decline; npm "succeeds" but the binary is still off-PATH =
  reported with restart-your-shell advice, never a false green; installed
  but the ping fails (offline/sandboxed) = reported, exit 1.
- Everything injectable (which/installer/runner/prompt) — the full setup
  flow is unit-testable without Node, npm, or a browser. 8 new tests;
  smoke grew a live-ping block that runs wherever agent-browser exists.

## 2.4.0 — sources, proof, trust

**Sources**
- **agent-browser connector (tier 1 + 2)** — `init --source browser:<url>`
  profiles pages through the agent-browser CLI (accessibility snapshots →
  rows, roles → caged enums, refs → action handles); `neuralosd browser
  --session <name> <op>` drives persistent sessions (open / snapshot /
  click / fill / type / network / text). Missing CLI = error that names the
  fix; capture injectable; e2e-tested against the real CLI.
- **Authenticated API sources** — `init --source api:<url> --header H
  --secret-ref env:VAR|scrt:<store>:<key>|op:<vault/item/field>`; the
  instance stores only the reference, resolved at ask time via scrt /
  1Password CLIs. The secret never touches disk.
- **Multi-source instances** — `init --extra-source prices.csv --on
  region=region`: per-source caged counts (`count_in`) and a deterministic
  nested-loop `joined_count`.
- **Streaming windows** — log instances gain a caged `recent_events(minutes)`
  probe; unparsable timestamps are out of the window (an unknown when is not
  a recent when).

**Verification depth**
- **Value-level oracles** — golden cases carry `oracle.value + shape`
  (count / percent / ratio / date / text); `golden_run` verifies the ANSWER
  with typed invariants and reports `wrong_values` separately. Routing
  right + value wrong = FAIL.
- **Snapshot pinning** — `neuralosd snapshot --label q3` (hashed
  observations) and `ask --as-of q3` answer from the pin; the envelope
  carries label + hash — reproducible evidence.

**Trust & fleet ops**
- **RBAC / row-level caging** — `acl.json` roles with probe allow-lists and
  row filters; `load_instance(role=...)` and `ask --role` enforce both.
- **Refusal-rate SLO** — `neuralosd slo` computes the rate over a window
  and exits 1 above SLO.
- **Fleet dashboard** — `neuralosd fleet <dirs|globs>` reports per-instance
  health; exit 1 on any breach.
- **Golden-bank CI badge** — `neuralosd badge` emits shields.io endpoint
  JSON + a GitHub Actions workflow gating pushes on the bank.

**Reasoning quality**
- **Cluster-driven synonyms** — `neuralosd synonyms` proposes triggers from
  gap clusters (ownership evidence: audit score vectors, caged enums, name/
  description tokens); approved triggers extend derived metrics; probes.py
  probes get exact edit suggestions — generated code is never silently
  rewritten.

Tests: 899 passed (43 new), smoke 46.

## 2.3.0 — the loop grows up: ten closing moves

1. **Probe birth traps** — every reason-installed probe synthesizes its
   misuse trap into traps.json and PROVES the refusal with the live router
   before the loop reports success. A capability ships guarded, or the
   install fails loudly.
2. **Refusal clustering** — `gaps` clusters refusals into patterns with cost
   framing ("this gap cost you 412 refused queries across 38 phrasings").
   Prioritize by what users repeatedly want.
3. **Negative-feedback ingestion** — `neuralosd feedback` turns a
   thumbs-down into a bank candidate with the user's correction attached;
   `--apply` promotes only PROVEN candidates (refusal proven for traps,
   live routing for golden — the oracle stays flagged unverified).
4. **Schema-similarity probe transfer** — `neuralosd transfer` proposes a
   schema sibling's probes with the golden bank translated and re-oracle
   flagged; shared probes are reconfirmed. Proposals never auto-install.
5. **Oracle provenance** — `golden --record` stores who verified a value,
   when, from what source, how; `golden --receipts` prints the evidence
   chain. The golden bank is an evidence chain now, not just a test file.
6. **Shadow mode** — `reason --shadow` installs probes that cannot serve
   traffic; `shadow --evaluate/--promote` promotes only on oracle agreement
   across the shadow window. Kills the "generated probe confidently wrong"
   class.
7. **Consensus in the reason loop** — `--consensus-model` requires a SECOND,
   different model to independently pick the same ids; disagreement refuses
   the install.
8. **Auto-deprecation** — `neuralosd mothball` demotes probes nobody queried
   in N days (kept on disk, reinstatable); the menu filter never empties the
   instance.
9. **Schema-drift re-audit** — `neuralosd drift` re-profiles a changed
   source and flags the probes it breaks (name-caged columns, enum cages)
   BEFORE they fail at runtime; exits 1 when a re-audit is due.
10. **Federated gap learning** — `gaps --export-fingerprints` shares
    anonymized token-pair hashes + counts (never questions);
    `--ingest-fingerprints` merges peers' counts into `mesh_count`. The mesh
    crowd-sources capability discovery, privacy-preserving.

Also: smoke suite +4 loop checks (45 total); tests 856 passed.

## 2.2.4 — syslog path resolution (Windows binaries)

- **syslog source path resolution** — init now embeds `os.path.abspath` of
  the syslog source (relative sources resolve against init's own cwd); the
  smoke suite passes a relative source, so it is OS-neutral. Fixes the
  v2.2.3 Windows smoke failure (an MSYS `$PWD` path the native binary
  cannot open). Windows unit tests now pass, including the wevtutil
  end-to-end with retry.

## 2.2.3 — wevtutil e2e retry

- The runner's System channel is intermittently slow to expose events;
  the wevtutil e2e retries before declaring a zero-event capture.

## 2.2.2 — wevtutil parse hardening (Windows binaries release)

- **parse_wevt_xml hardening** — normalizes the remaining redirected-output
  quirks: BOM-less UTF-16LE (NUL heuristic in the decode layer),
  single-quoted XML namespaces, mid-document XML declarations. With this,
  the Windows wevtutil end-to-end test passes on the Windows runner and the
  full 5-platform binary set builds.
- e2e test now carries raw-capture diagnostics in its failure message.

## 2.2.1 — Windows event-log hotfix

- **wevtutil UTF-16 decode** — wevtutil writes UTF-16LE when its output is
  captured, so the Windows binary's event-log connector parsed ZERO events
  from a healthy capture. Tool output is now decoded BOM-aware (UTF-16 on
  BOM, UTF-8 otherwise), pinned by a unit test.

## 2.2.0 — deep Excel + log source connectors

- **Deep Excel connector** — `init --source book.xlsx` now profiles formulas
  (count + samples per sheet), all sheets (row/column/formula counts via the
  new `sheets` probe), and **named ranges** (profiled, resolvable to a
  bounded value preview via the `named_ranges` probe). New caged
  `formula_scan` probe ("formulas in <sheet>"). Header rows are no longer
  counted as data — xlsx now matches the CSV path.
- **Log source connectors** — three new `init` sources, all normalized to
  `{ts, host, app, level, message}` events so the standard probes work
  unchanged: `syslog:<path>` (RFC3164/RFC5424, stdlib only, parse errors
  recorded in the bridge's `LOG_INTEGRITY` — never silently dropped),
  `journal:[UNIT]` (journald via `journalctl -o json`), and
  `wevtutil:<Channel>` (Windows Event Log via `/f:XML`). All reads bounded
  by `NEURALOSD_LOG_CAP` (default 10000), newest first; the capture layer is
  injectable so journald/wevtutil are unit-testable off-host.
- **Menu-instance module leak fix** — `menu_adapter._load_module` popped the
  sibling module only on FAILURE; on success `bridge` stayed registered and
  the next instance loaded in the process silently reused this instance's
  data layer. Now popped on both paths (completes the v2.1.0 fix that
  covered the probes.py path); test suites that import a generated
  `bridge.py` directly now clean up after themselves too.
- **Docs** — sources table covers the three log prefixes and the deep Excel
  profile; two new cookbook recipes (workbook audit, log instances);
  smoke suite grew the xlsx-deep + syslog blocks (41 checks).

## 2.1.0 — SQLite connector + auto-trap synthesis

- **SQLite source connector** — `neuralosd init --source app.db` profiles a
  SQLite database with stdlib `sqlite3` (zero new deps, works in the frozen
  binary): every table profiled (columns, types, row counts), all tables
  named in the generated `probes.py`, first table drives the column probes,
  and the scaffolded instance answers `"how many rows"` immediately.
- **Auto-trap synthesis** — every registered probe gets its misuse trap in
  `traps.json` at birth: `"<first trigger> <probe name>"` with
  `expect_refusal: true`. The probe's raw name (e.g. `row_count`) is a token
  no trigger knows, so a conforming router refuses the trap and a router
  that drifts answers it — the refusal contract is regression-tested from
  the moment a capability exists. Idempotent, deduped across loads, gated
  by `NEURALOSD_AUTO_TRAPS=0`. Golden items are never auto-added — they
  need human verification.
- **Cross-instance bridge fix** — loading a second instance in one process
  no longer reuses the first instance's `bridge.py`; each instance's
  sibling modules are dropped from `sys.modules` after load, so every
  instance answers from its own data file.
- **Docs** — SQLite source documented in usage §3.0 and a new cookbook
  recipe; smoke suite grew an end-to-end `.db` init check (31 checks).

## 1.10.0 — multi-instance & mesh era

- **Multi-instance serving**: one process, many instances, routed by path
- **Parallel probe sweep**: the reason loop's probe scan is now concurrent
- **Mapper verdict cache**: repeat reason runs skip the model entirely
- **Template fork**: deploy from a baked sandbox snapshot in seconds
- **Synapse mesh integration**: register, serve, discover, delegate
- **REST-preferred boxlite door**: no runtime lock when boxlite serve is available
- **Plural-normalized scoring**: "clinics" matches "clinic" everywhere
- **Exact-phrase bonus**: a fully-covered trigger beats a partial match
- **Shared action-intent check**: the gate and the floor-miss path use the same code
- **Whole-word qualifier matching**: "resolved" doesn't fire inside "unresolved"

## 2.0.6 — the SDK release

- **`neuralosd serve --auth-token`** (or `$NEURALOSD_API_TOKEN`): bearer/X-API-Token
  auth on every endpoint except liveness (`/healthz`, `/ready`); constant-time
  comparison; explicit non-loopback warning tells you to use it.
- **`neuralosd_sdk`** — zero-dependency Python client: typed `AskResult`,
  exponential-backoff retries on connection errors and 5xx (4xx never
  retried), `AuthError` / `RefusalError` / `TransportError`.
- **JavaScript client** — `clients/javascript/neuralosd-client.mjs`, same
  contract for browsers and Node 18+, zero dependencies.
- **CI test gate** — unit tests + the CLI smoke suite run on every PR.

## 2.0.5 — sidecar delegation, complete

- Classic **menu-only instances** (no `probes.py`) are fully supported by the
  sidecar: `needle_menu.json` is lifted onto `bridge.py` via the shared
  `menu_backed_probes()` path.
- **Lazy imports in helper functions** now delegate: any
  `ModuleNotFoundError` escaping a menu-lifted probe retries the whole probe
  in the sidecar (the menu path previously skipped the fallback wrapper).
- **`"tier": "sidecar"` honored from menu entries** — the classic-layout
  escape hatch (the adapter hardcoded `in-process`).

## 2.0.4 — instance import audit

- **`neuralosd audit`** — AST-parses every instance module and classifies
  imports as `bundled` / `host-only` / `instance-local` /
  `missing-everywhere` against the runtime and the sidecar (empirical
  `find_spec`, never assumed). `--root` scans a fleet; `--json` for CI;
  non-zero exit on any missing-everywhere.
- `neuralosd init` runs the audit on every scaffold and warns before an
  under-provisioned instance ships.

## 2.0.3 — component refresh

Sandbox/model component baseline refresh (auto-update).

## 2.0.2 — frozen-binary import fix

- **sqlite3 force-included** in every frozen variant — menu bridges doing
  `import sqlite3` load on every platform (previously a Windows DLL-load
  failure surfaced as a misleading "declares no probe that a callable
  actually backs").
- **CLI surfaces real import failures** — the per-module error is appended
  to the hint, so users see `ModuleNotFoundError: _sqlite3` instead of
  debugging the wrong thing.
- Release-pipeline repairs: tag pushes from automation now trigger builds
  (PAT checkout), manual PyPI publishes work (twine + token), and the
  build's PyPI gate accepts backfills of older versions.

## 2.0.0 / 2.0.1 — production hardening

Deterministic-first runtime baseline: confidence gates, refusal semantics,
caged arguments, audit ledger, PII masking, sidecar, derived metrics,
reasoning loop, multi-instance serving.
