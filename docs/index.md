<div class="raft-hero" markdown="0">
<p class="raft-eyebrow">Verified agent runtime &middot; v3.12.1</p>
<h1>The model picks.<br>The runtime verifies.<br>The code answers.</h1>
<p class="raft-lede">neuralOSd is an offline, on-device data-answering runtime that refuses
what it cannot verify, accounts for what it excludes, and ships with its own tests.
Built for regulated environments where a wrong answer is worse than no answer.</p>
<div class="raft-actions">
<a class="raft-btn primary" href="usage/">Quick start</a>
<a class="raft-btn" href="cli/">CLI reference</a>
<a class="raft-btn" href="https://github.com/DrOlu/neuralosd">GitHub</a>
</div>
<div class="raft-badges">
<span class="raft-badge">Refuse-if-unknown</span>
<span class="raft-badge">Discard accounting</span>
<span class="raft-badge">Offline by default</span>
<span class="raft-badge">Ships with tests</span>
</div>
</div>

<div class="raft-grid">
<div class="raft-card"><div class="swatch coral">REFUSE</div><div class="body">
<h3>Weak match, no answer</h3>
<p>If the evidence does not clear the bar, the runtime refuses and names the reason instead of guessing.</p>
</div></div>
<div class="raft-card"><div class="swatch cyan">ACCOUNT</div><div class="body">
<h3>Nothing disappears quietly</h3>
<p>Every excluded row is counted and surfaced, so the answer's boundary is visible to the operator.</p>
</div></div>
<div class="raft-card"><div class="swatch lime">PROVE</div><div class="body">
<h3>Verified end to end</h3>
<p>Invariants, oracle checks and a packaged self-test suite run against the instance you deployed.</p>
</div></div>
</div>

<div class="raft-strip">An answer you can audit beats an answer that sounds confident.</div>

## Quick Start

```bash
pip install 'neuralosd[all]'
neuralosd init --source your_data.csv --name mydata --out ./mydata
neuralosd ask --instance-dir ./mydata "how many rows"
```

On Windows, install the standalone binary via package managers:

```powershell
# Scoop
scoop bucket add neuralosd https://github.com/DrOlu/scoop-neuralosd
scoop install neuralosd

# Winget (manifest PR under review: microsoft/winget-pkgs#525310)
winget install --id DrOlu.neuralosd -e

# Chocolatey (community package pending moderation)
choco install neuralosd -y
```

See the [Install guide](usage.md#1-install) for binaries, pip, sandboxes and
package-manager details.

## Why it's different

Every other AI data tool optimises for *answering*. neuralOSd optimises for
*not answering when it can't verify*. That's the opposite design goal, and
it's what makes it safe for regulated environments.

| Every other tool | neuralOSd |
|---|---|
| The model generates an answer | The model **selects from a closed list** |
| If the answer looks wrong, add a prompt | If the match is weak, **refuse** |
| Verification = ask the model if it's sure | Verification = **accounting, invariants, oracle** |
| Errors are silent | Discards are **visible** |
| Deployment = "it should work" | Deployment = **verified end to end** |

## Build evaluation — `neuralosd eval`

A generated instance used to be born unmeasured: `init` wrote a two-case
template bank and printed a sample question. `neuralosd eval` answers what a
new build actually does, for **any** instance:

```bash
neuralosd eval ./instance                 # routing + traps — executes nothing
neuralosd eval ./instance --execute       # one cold run per probe, measured
neuralosd eval ./instance --seed-golden --save
neuralosd eval ./instance --compare       # exit 1 on a regression
```

- **Self-routing.** Every probe must win its own first trigger; a probe
  whose trigger was stolen, or that its own gate refuses, is dead on arrival.
  Uses `dry_run`, so it needs no working data source.
- **Traps.** Bank traps plus the in-memory misuse traps (`trigger + probe
  name`) must refuse. An answered trap fails the build.
- **Cold runs** (`--execute`). Rows, bytes, latency, empty/error and shape
  drift per probe, under a time budget; `confirm=True` probes are skipped.
- **Baseline.** `--save` writes `build_eval.json`; `--compare` re-tests the
  baseline's questions too, so an edited trigger that breaks an old phrasing
  is caught — not just the new one.

`--seed-golden` writes routing cases only: a `q` + `expect_probe` is honest
without a receipt; a value is not, so eval never invents one. `init` runs the
routing half automatically and `doctor` shows it as the `build` check.

## What's new in 3.11 — the declaration is enforced

Five releases (3.11.0–3.11.4; 3.11.5 syncs a component snapshot) turned
things a probe *promised* into things the runtime *checks*. Each is designed
for a specific moment in an instance's life.

### Bad tool calls are refused, not crashed

The model fallback's arguments are validated against the probe's declaration
before the probe runs. An unknown keyword or a missing required argument is a
typed `invalid_arguments` refusal carrying the probe, the attempted arguments
and the errors — not a `TypeError` dressed up as data. The check is lenient
where the menu is narrower than the data layer (an enum miss that matches the
declared pattern still runs) and never clamps a number.

**Use it when** you run `--model` over a menu with caged arguments: the
refusal tells you whether the question or the declaration needs fixing.

### Answers cannot flood a client or the model

Every answer is capped at 200 rows (`NEURALOSD_MAX_ROWS`) and 1 MiB
(`NEURALOSD_MAX_RESULT_BYTES`), applied after the PII mask and before the
cache; a trimmed answer says so in `truncated`. The on-device model's copy is
capped at 50 rows with a visible marker. Rows are sliced *before* masking, so
a 50k-row probe no longer walks the masker to keep 200.

**Use it when** an instance is exposed over HTTP/MCP or to an agent: one
runaway probe can no longer turn every response into megabytes.

### Result shapes are observed, frozen and published

`neuralosd shapes <dir> --record` runs each read-only probe once and freezes
its structure in `shapes.json` — types and keys, never values. Self-test
replays report a removed key or changed type as drift (a broken probe) and an
added key as a note, and the per-instance OpenAPI publishes the shape as the
`results` schema for generated clients.

**Use it when** a bridge changes, before a release, or in CI — and to give an
embedded client real types instead of free-form JSON.

### The model finally sees the menu it is choosing from

The on-device selector's tool schemas are built from the probe declaration
(enums, patterns, ranges, defaults) instead of the wrapper's blind signature,
and after a tool call the deterministic extractor fills what the question
proves better: "total sales for 2025" no longer answers year-to-date, and
"november 2025" keeps its year.

**Use it when** routing matters more than latency — a fresh menu with caged
arguments is now legible to a 121M selector.

### One execution per call

Probe results are cached by `(probe, args)`, not by question text, with
single-flight. "Sales last month" and "revenue last month" cost one 60-second
report job, not two; concurrent identical asks coalesce. Answers from this
cache carry `probe_cached: true`.

**Use it when** probes are expensive (ERP reports, large joins) or `serve`
fields bursty traffic.

### Operational hygiene you can feel

- **Menu/callable drift warns at load.** If `needle_menu.json` and the
  callable disagree about arguments, `MenuDriftWarning` says so before a
  question fails.
- **The model engine cache is LRU-bounded** (4 engines) and keyed on the full
  argument specs, so a menu edit builds a fresh engine instead of serving a
  stale schema.
- **Birth traps are written in one pass**, not one rewrite per probe, and
  scoring inputs are tokenized once per menu.

## What's new in 3.10 — clean conversations

The model fallback keeps one loaded engine per menu but now clears its
conversation before every question. Before this, all questions joined one
thread: on a 24-question check the shipped path picked the right probe 7
times; with a reset it picked 18. macOS binaries are Arm-only from this
release.

## What's new in 3.12.1 — docs map, lint quality gate and cleanup

- **Start Here documentation map:** role-based reading paths, a 60-second
  model of probes/router/envelope, and install verification commands.
- **CI quality gate:** `ruff check --select F,E9 src/neuralosd` now runs in CI.
- **Source cleanup:** all outstanding unused imports, placeholder-less
  f-strings, dead variables and duplicate imports are resolved.

## What's new in 3.12.0 — security and state-machine hardening

- **Fail-closed plugin enforcement:** exceptions in veto middleware,
  validators, policy hooks/engines now refuse the request with explicit
  reasons (`plugin_error`, `plugin_validator_error`, `policy_error`,
  `policy_engine_error`); failing result transformers refuse with
  `plugin_transform_failed` rather than returning unredacted data.
- **Plugin fingerprint in cache keys:** manifest, tree digest and effective
  config changes invalidate cached answers; symlinks in plugin trees are
  rejected and plugin code is compiled from source (no stale bytecode).
- **Atomic plugin lifecycle:** transactional registry registration, rollback
  and old-config restore when a REST plugin PATCH/DELETE fails to reload;
  started process plugins are cleaned up on failure.
- **Write and agent-loop state machines:** undo receives stored apply args
  and journals undo errors; TTL expiry and exception acks track the latest
  plan/timestamp correctly; approvals cannot resurrect cancelled runs or
  double-spawn, unknown step fields are rejected, malformed `depends_on` is a
  validation error.
- **API hardening:** generic 500 bodies (details logged), unread-body drain
  for keep-alive, broken-pipe tolerance, validated tenant/legal-hold input,
  bounded rate-limit state, and URL validation across remaining fetchers.

## What's new in 3.11.45 — plugin API v2, enterprise capabilities and REST overhaul

- **Plugin API v2 — malleable extension points:** 21 capability kinds
  (transformer, validator, retriever, auth_provider, secret_provider,
  cache_store, state_store, notifier, approval_channel, exporter,
  tenant_resolver, widget, adapter, policy_engine, sandbox_runtime plus the
  original six), ordered observe/transform/veto middleware, permission-checked
  context (`secrets`, `state`), layered config with schema validation,
  dependency ordering, bundles/profiles, quarantine kill switch, hot reload
  and protocol v2 (health, reload_config, event, env_read grants).
- **Plugin supply chain & lifecycle:** lockfile v2 with per-file hashes,
  CycloneDX-style SBOM, `plugin verify`, `plugin conformance`, reload and
  quarantine CLI/API/REST routes; `plugin new` scaffolds every kind.
- **Enterprise building blocks:** auth providers (static/hashed/SSO trusted
  headers), tenant resolver + tenant-scoped cache/audit attribution, JSON
  policy-as-code engines applied to reads and writes, shared cache/state store
  plugins, notifiers/approval channels, JSONL/WORM/HTTP audit exporters,
  legal-hold retention lock, compliance evidence pack (`compliance` CLI/API),
  rate limits (`--rate-limit`/`--rate-window`), lineage and `plugin_effects`
  on answers.
- **REST API overhaul:** PATCH/PUT/DELETE/HEAD/OPTIONS, `405` with `Allow`,
  strong `ETag`/`If-None-Match` 304, RFC 7807-style error fields,
  `WWW-Authenticate`/`Retry-After`/security headers, plugin management
  endpoints, SBOM/compliance/legal-hold endpoints, OpenAPI updated.
- **Docs & help:** all `--help` topics, `docs/plugins.md`, `docs/api.md`,
  `docs/cli.md`, `docs/reference.md`, security/architecture docs and README
  updated.

See [Plugins](plugins.md), [API](api.md) and the [changelog](changelog.md).

## What's new in 3.11.43 — cache correctness, refresh, timeouts, timestamp hygiene, day grace, stale policy

- **Cache correctness (T1/T3):** probe-source `code_hash` (SHA-256 over the
  instance's sorted `.py` sources) is in the ask cache key, cache entries and
  every envelope; editing a probe file re-executes instead of serving the old
  answer even when `menu_version` is unchanged. Cache entries carry `host`
  and `instance_path_hash`; a cache copied from another host or instance path
  is ignored and re-executed. Legacy entries still load.
- **Forced and automatic refresh (T2):** `neuralosd ask --refresh/--no-cache`
  and HTTP `{"refresh": true}` / `options.refresh` / `?refresh=1` bypass the
  cache and update it. Cached answers are re-evaluated; if stale they are
  automatically re-executed (`cache_when_stale=refresh`, default), or served
  marked stale under `cache_when_stale=serve`.
- **Timeouts everywhere (T4):** per-probe timeouts now apply in `ask`,
  `serve` (including typed probe runs), `golden`, `eval --execute` and
  `shapes`. Golden prints a clear `TIMEOUT` case line, continues later cases
  and exits non-zero; eval reports `execute: "timeout"` and
  `summary.timeouts`; `golden`/`eval` gain `--max-seconds` and
  `--case-timeout`, `shapes` gains `--case-timeout`.
- **Timestamp hygiene (T5):** SDK `normalize_timestamps(value, tz=...)`
  converts naive `YYYY-MM-DD HH:MM:SS` DB-helper values (e.g. `fetched_utc`,
  `db_now`) recursively to ISO-8601 with an explicit offset and refuses to
  guess when `tz` is missing/invalid; `examples/probes/db_time.py` shows the
  pattern. `neuralosd lint` adds a source-aware `naive_timestamp` check
  (literal naive timestamps, `.strftime`/f-strings without `%z`/`%Z`) with
  file path and line.
- **Day grace window (T6):** optional `grace_s` for `kind: "day"` freshness
  keeps yesterday's bucket fresh until local midnight + `grace_s` (e.g.
  Africa/Lagos 00:10 with `grace_s=1800` is fresh, 00:45 is stale). Default 0
  is unchanged; envelopes expose `freshness.grace_s`/`grace_until`; injectable
  `Router(clock=...)` and `now` teach the helpers to test with frozen time.
- **Optional stale policy (T7):** `--refuse-stale`,
  `NEURALOSD_REFUSE_STALE=1` or `router.json` returns a refusal envelope with
  additive `refusal_reason: "stale_data"`, exit `2` (HTTP `422`), still
  carrying `freshness`/`data_as_of`; default off unchanged.
- **Consistency & docs (T8):** top-level `cached` (bool), `cached_at`,
  `checked_at` and `age_s` align across CLI and both HTTP ask routes; `/ask`
  and `/v1` return the same freshness/audit/warnings/timeout/cached fields;
  OpenAPI documents `code_hash`, `grace_s`, `grace_until`, `stale_data`,
  `stale_probe` and `refresh`; `instances --health` / `GET /v1/instances`
  re-evaluate freshness from the latest cache/audit evidence.

See [Freshness & Envelope](freshness.md), [API](api.md) and the
[changelog](changelog.md).

## What's new in 3.11.42 — freshness, timestamps, summaries, HTTP cache/timeout, fleet health, audit linkage

- **Freshness contract (T1/T2):** `@probe(freshness=...)` and reserved
  `_freshness` metadata; helpers `freshness_from_days`, `freshness_from_timestamp`,
  `require_fresh_day`, `assert_day_is_today`, `iso8601`; envelopes add
  `data_as_of`, `freshness.state` (`fresh`/`stale`/`unknown`) and
  `verification.freshness_gate` (`passed`/`stale`/`unknown`) without changing
  `results_gate`. Rolling-log example: `examples/probes/availability_today.py`.
- **UTC timestamps (T3):** `ts_utc`, `checked_utc`, `checked_at`, `cached_at`,
  `freshness.checked_at`, audit `ts_utc`; naive result timestamps flagged in
  envelope `warnings` and `neuralosd shapes`.
- **Summary/headline (T4):** reserved `_summary` promoted to `summary`
  (≤240 chars) and `headline`, stripped from results, PII-masked; exposed in
  OpenAPI schemas.
- **HTTP cache/timeout (T5):** per-probe `cache_ttl_s` (cached `cached: true`,
  `cached_at`, `checked_at`, `age_s`) and per-probe `timeout_s`/config default
  60 s (clean `deterministic-error` timeout envelope, server healthy); both
  ask endpoints pass freshness/summary/audit fields through.
- **Refusal suggestions (T6):** up to 3 `{probe, description, score,
  trigger_hint}` near-misses for `no_probe_matches`/`below_floor`/`low_coverage`,
  never args/values; `--explain` shows the same.
- **Fleet health (T7):** `instances --health --json` and `GET /v1/instances`
  add `menu_version`, probe counts, `health`, `data_as_of`, `freshness`,
  `last_checked_at`.
- **Audit linkage (T8):** envelope `audit: {seq, hash}` matches the ledger row;
  `ask_id` is the idempotency key (one row per ask).

See [Freshness & Envelope](freshness.md) and the [changelog](changelog.md).

## What's new in 3.11.41 — agent loops, durable runs and mission evals

- **Loop-native tool contract:** refusals now carry `retryable`, `hint`,
  `next_actions`, `missing_args`/`partial_args` and `probe_hint`; `validate`
  and `dry_run` check questions or probe calls without executing; compact
  menu profiles and response shaping (`detail`, `fields`, `limit`, `cursor`,
  `explain_cost`) keep envelopes token-efficient.
- **Durable run state:** SQLite-backed plans, runs, steps, events,
  checkpoints, approvals and idempotency (survives restarts); cancellation,
  resume, run tokens, long-poll wait and JSON/NDJSON/SSE events.
- **Goal → plan → act:** validated plans with risks/missing inputs/estimates,
  edit/approve flow, read-only parallel fan-out, write plan→approve→apply and
  undo templates; budget, duplicate, stagnation and circuit-breaker guards.
- **Observability & evals:** `explain`, sanitized `/agent/trace`, and
  `neuralosd missions` scenarios with loop-length/tool-choice/refusal-recovery
  metrics (plus opt-in write/undo and custom cancel/resume scenarios).
- **Unified multi-instance discovery:** cross-instance `/capabilities`,
  provenance-stamped `/ask` and `/validate` preserving per-instance RBAC and
  the server auth token.
- **CLI/MCP/docs:** new `validate`, `agent`, `missions` commands, four new MCP
  tools (`validate`, `dry_run`, `agent_plan`, `agent_run`), bundled
  `neuralosd docs agent-loops`, and updated `--help` pages.

See [Agent Loops](agent-loops.md) and the [changelog](changelog.md).

## What's new in 3.11.38 — reported-issue fixes + nah test CLI fix

- **Router write/read safety:** equal-score ties break toward read probes in
  either registration order; read questions remain separated from write `plan`
  capabilities.
- **Model fallback gate:** `write=True`/`confirm=True` probes are excluded from
  model and provider fallbacks, and post-selection validation refuses a `_tool`
  outside the candidates offered or hidden from the menu.
- **Confirmation is always enforced:** `confirm=True` probes no longer execute
  when no confirmation store is installed; multi-instance serving gains an
  authenticated `POST /{name}/confirm/{token}` route and a server confirmation
  store. Injection fields and kwargs cannot bypass the token gate.
- **`neuralosd nah test` fixed:** the test subcommand no longer overwrites the
  top-level CLI dispatch dest; dry-runs print their decision again.

## What's new in 3.11.36 — optional nahGuard guard

neuralosd can now use [nah](https://nahguard.ai) as an optional, off-by-default
operational guard around coding-agent and subprocess actions:

- **Pi / autonomous builds:** `neuralosd nah setup pi` installs nah's Pi
  extension; with `NEURALOSD_NAH=1` and the hook installed, Pi builds load it
  instead of `--no-extensions`, and a preflight warns or refuses (fail-closed)
  when the hook is missing.
- **Coding agents driving neuralosd:** `neuralosd nah setup claude` (or
  `codex`, `opencode`, `openclaw`, `hermes`, `grok`, `antigravity`) installs
  nah's runtime hook.
- **Subprocess-heavy features:** `NEURALOSD_NAH=1` checks Pi/Pi Durable
  launches, process plugins, browser/log CLI connectors, deploy backends and
  sandbox adapters through `nah test --json`; `NEURALOSD_NAH_FAIL_CLOSED=1`
  switches the default fail-open policy to fail-closed.
- **CLI:** `neuralosd nah status|setup|test` (`--json` everywhere; `test` is a
  dry run with exit 0 delegate / 1 block / 2 unavailable).

See [nahGuard integration](nah.md).

## What's new in 3.11.35 — golden error-field fix

Fixed a false-positive regression in golden/eval result classification: a
probe result field named `error` is now treated as a failure only when its
value is a genuine non-empty message string. Results with `"error": null`,
`""`, `0` or data lists/dicts pass again, while real error envelopes still
fail. The same shared classification is applied across golden replay, router
verification/caching, `eval --execute`, online eval and write probes.

## What's new in 3.11.34 — evaluation spine & security hardening

neuralosd now ships a complete deterministic evaluation spine: code-based
graders in every `eval` report, suite tags separating **regression** from
**capability** cases, `--stability K` pass^k/pass@k consistency checks, a
model-free prompt-injection **red-team** suite (`neuralosd redteam`,
`eval --suite security` and every `init` build gate), write **outcome
verification** (`verify=`) plus durable plan→apply→undo **trajectory** checks,
and `neuralosd online` to turn production audit traces into error-analysis
findings and routing-proven regression candidates with sanitised JSONL/OTLP
export. An optional separate-context advisory judge and calibration helper
exist off by default and can never override code/source truth. The security
audit hardened URL schemes, connector path encoding, XML entity parsing,
backup archive allowlists, plugin-name traversal, SQLite identifier escaping
and more. See [Build evals](evals.md).

## What's new in 3.11.33 — full runtime audit

A whole-repo audit fixed false positives/negatives, implicit state-machine
holes and edge cases across the router, writes, build evals, API/MCP
surfaces, plugins, autopilot and source connectors. Highlights: policy hooks
enforced on every execution path; failed writes and missing change tickets
refused without marking a plan applied; signature defaults and strict
argument bounds respected; caches bypassed under per-request PII policy and
`use_cache=False`; clean POST desync handling and plan-scoped idempotency;
OpenAPI exposes plan diff/exceptions/ack; multi-instance rejects traversal
and oversized bodies; syslog tails newest-first with ISO timestamps; sidecar
and reload races fixed. See [Changelog](changelog.md).

## What's new in 3.11.32 — eval-first builds with source-truth gates

`neuralosd init` now reads the source independently and writes source-derived
golden **value oracles** with receipts (count, sum, average, distinct set,
breakdown total, paraphrase variants). A build gate replays them, runs the
build eval (routing, traps, cold execution, paraphrase), saves
`build_eval.json`, and marks `instance.json` `evals.status` as `verified` /
`unverified` / `failed` — failing init on a wrong value, data-health failure,
probe error or answered trap. Validation results that fail all records or
fall below 95% coverage fail closed; `eval --check-source` detects source
drift; pi builds return an oracle/routing-only verification receipt. See
[Build evals](evals.md).

## What's new in 3.11.31 — one standard instance home

Every instance neuralosd creates now lives under **`~/neuralos-instances/`**:
the home is created at install/first run (and by the npm installer),
`neuralosd init` and `plasma init` default to a subfolder of it, and every
generator writes the same standard layout — `instance.json`
(`neuralosd.instance/1`), `probes.py`, `golden.json`, `traps.json`,
`README.md`. `neuralosd instances` lists them; `--check` enforces the
standard and `--fix` adopts legacy instances without overwriting anything.
Autopilot also skips the duplicate in-flight re-ask when the menu is
unchanged and caches ledger reads by file stat. See [Instances](instances.md).

## What's new in 3.11.27 — autonomous extension

`ask --auto-extend` (or `serve --auto-extend`, `NEURALOSD_AUTO_EXTEND=1`,
or `neuralosd autopilot`) now closes a refusal autonomously: a one-question
gap proposal → pi builds the missing **read** capability → the instance reloads
in place → the original question is re-asked and answered with an `auto_extend`
receipt. Budgeted per hour, cooled down per question, locked per instance,
and write probes stay confirmation-gated. See [Autopilot](autopilot.md).

## What's new in 3.11.25 — the gap loop grows up

`neuralosd gaps` now classifies every refusal before proposing anything:
missing read capability, write-policy decision, trigger collision, argument
grammar or empty data. Paraphrases cluster with the router's trigram signal,
clusters rank by reason × recency, and each proposal carries a stable ID, the
audit hash, the menu version and `first_seen`/`last_seen`/`trend`. `--redact`
makes reports shareable; `--since`/`--max-rows` bound the work.

The new **`neuralosd extend`** closes the loop: mine → human approval → apply
approved triggers (derived metrics only; code probes get edit suggestions) →
optionally `--build` a read capability → **`--verify` replays the original
questions** and reports closed/open/manual. Write proposals never build without
`--allow-write` and a complete `nsp/1` write declaration. `--promote-golden`
adds routing receipts; opt-in `--promote-traps` records policy refusals. See
[the gap loop](gaps.md).

## What's new in 3.11.23 — Python 3.10/3.11 fix and stricter validation

3.11.22 added the portable probe format; this patch makes it import cleanly on
Python 3.10/3.11 (an f-string expression spanned a line break, legal only from
3.12) and tightens `nsp/1` validation: `parameters` is required, amount
ceilings must be plain decimal strings, `probe_count` must be an integer, and
`spec validate` checks an instance document as written — format version,
unknown fields and instance digest included.

## What's new in 3.11.22 — the portable probe format (`nsp/1`)

A probe declaration is now an open, validatable artifact, not a Python
convention. **`neuralosd spec validate`** checks a menu or instance against the
versioned `nsp/1` format — triggers, argument cages, write governance and
digests — and exits non-zero for CI; **`spec export`** emits canonical JSON
with per-probe and instance digests; **`spec schema`** prints the JSON Schema.
The normative specification is at
<https://drolu.github.io/neuralOS/probe-format/>, and OpenAPI/MCP manifests
now use the same canonical parameter spelling.

## What's new in 3.9.1 — `neuralosd embed` + bounded caches

The embed story is now a first-class CLI surface: `neuralosd embed info`
locates the engine on this machine (or tells you exactly what is missing)
and `neuralosd embed bundle --out DIR` assembles a host-ready bundle.
Under the hood, the long-lived MCP server's caches are LRU-bounded so a
host sweeping many instances can no longer leak resident engines.

## What's new in 3.9.0 — embed bundles, verified per platform

The sqlite moment, shipped as artifacts:

- **`neuralosd-embed-<platform>` bundles** on every release
  (macos-arm64, linux-x64, linux-arm64, windows-x64): the 1.3 MB
  `libneedle3` engine, the 35 MB `needle3.cact` weights, `needle.h`,
  runnable host examples and `SHA256SUMS` — and CI **runs the engine on
  a real runner of each platform before the bundle may ship**.
- **Host examples in five languages** — the five-call ABI
  (`needle_load`, `needle_init`, `needle_complete`, `needle_embed`,
  `needle_reset`) in C, Python (ctypes), Go, Rust and Deno/TS.
- **The embed blueprint** — what exists today, per-app-type patterns,
  and the upstream asks (iOS / Android / WASM engine builds):
  [embed-blueprint.md](embed-blueprint.md).

## What's new in 3.8.0 — embed it like sqlite

neuralOSd is now a library you embed, not only a server you call:

- **From Python, in-process** — `Instance.ask(...)` and
  `Instance.embed(text)`; no server at all.
- **From C, zero dependencies** — `clients/c` (`libnosd`): open a
  handle, ask, free the answer. Unix domain socket or TCP. Refusals
  come back as a bare token.
- **The 121M engine from C** — `needle.h` documents the libneedle3
  ABI; `Instance.embed` uses it from Python.
- **Same host, no TCP** — `neuralosd serve --unix-socket`.

The menu, the gate, the audit and the refusal-if-unverified contract
stay wherever the runtime runs.

[SDK and embed](sdk.md) · [C client](https://github.com/DrOlu/neuralosd/tree/main/clients/c) · [Changelog](changelog.md)

## What's new in 3.7.1 — plugins

Plugins add probe packs, sources, model providers (on-device, Ollama,
OpenAI-compatible), sandbox backends and audit sinks without forking the
core. The gate, signed envelope and audit chain stay core-owned.

```sh
neuralosd plugin new acme --kind probes --out ./acme
neuralosd plugin enable acme --instance-dir ./sales --path ./acme
neuralosd ask --instance-dir ./sales --model-provider ollama:llama3.1 "…"
neuralosd init --source plugin:tickets:7 --plugin-dir ./tickets --name tickets
neuralosd deploy --instance-dir ./sales --backend my-backend --plugin-dir ./my-backend
```

[Plugins guide](plugins.md) · [CLI reference](cli.md) · [API reference](reference.md)

## What's new in 3.6.0 — Plasma, driven end to end

[Plasma guide](plasma.md)

## What's new in 2.8.1 — gossip + streaming

- **Federation gossip** — `mesh gossip-push/pull`: the fingerprint
  exchange becomes a protocol — validated blobs, capped counts, per-peer
  dedup. Your next probe is one another org already needed.
- **Streaming ingestion** — `neuralosd watch` tails logs into a bounded
  buffer and alerts on thresholds with webhooks.

## What's new in 2.9.8 — the pi build path, wired end to end

Four releases of fixing what only breaks on a real host (2.9.5 → 2.9.8):

- **Multi-instance doors stop colliding** (2.9.5) — two `serve
  --instances-dir` defects that corrupted fleet state fixed.
- **Every refusal is dated, and self-test traffic is out of the SLO**
  (2.9.6) — defect rows carry `ts`/`mode`/`refusal_reason`; `golden` and
  `trap` replays land in a separate ledger so the fleet refusal-rate SLO
  measures users, not the test suite.
- **The durable bridge actually ships — and loads** (2.9.7) —
  `pi_durable_bridge.mjs` was missing from every pip install AND could
  never load from site-packages (ESM resolves from the file's own path).
  It's packaged now, and staged automatically beside whichever
  node_modules holds @earendil-works/pi-durable, so `--durable` works
  the same from pip, binaries, and dev checkouts. A packaging
  completeness test keeps every loose file honest.
- **Build failures name their cause** (2.9.8) — a failed durable open
  (bad provider, missing sqlite) reports the bridge's own message
  instead of a downstream `submit: not open`.

The `pi` and `pi_durable` doctor checks now cover the whole path — and a
one-shot build through a custom models.json provider was proven live:
pi authored a verified new probe against the real workbook, banks
untouched, both banks replaying green.

## What's new in 2.9.4 — mesh hardening: preflight, provenance, trust

- **Preflight — "would you even answer this?"** — `Router.dry_run()` and
  `mesh preflight` run the decision half of the engine with the execution
  half removed: a neighbour (or your own tooling) learns `answered` /
  `refused` + `refusal_reason` + the score vector **without touching a
  row**. Fan-out over an estate collapses to N cheap probes + 1 real ask.
- **Signed, versioned verdicts** — every mesh answer and refusal carries
  `menu_version` / `gate_version` / `mesh_protocol_version` and a
  signature over the *sent* view (hmac-sha256 when a mesh key is set).
  Redaction happens before signing, so the signature always matches what
  was sent. Peers on a stale menu are detectable; tampering is detectable.
- **Trust classes** — `TrustPolicy` over `self` / `trusted` / `known` /
  `untrusted` decides what crosses the boundary: raw scores vs a coarse
  confidence band, filter ledger vs a labelled `"withheld"`. Strangers can
  no longer enumerate your probe menu from refusals, and capabilities
  advertise trigger *types*, never enum values.
- **Honest delegation** — a peer's refusal surfaces as a refusal (with its
  reason), answers are verified against what the peer advertised and
  stamped `verified: true` / `answered_unverified`, loops are cut by a
  visited set, chains by `MAX_HOPS=3`, and everything by a deadline.
- **Discovery with the router's own brain** — peers are shortlisted by the
  same scorer that routes local questions, filtered by preflight; plus
  bounded heartbeats with menu-drift detection and two-way gap gossip with
  honest per-cluster verdicts (`covered` / `extend_trigger` /
  `new_subject` / `new_probe`).
- **Release-engine fix** — component auto-updates now bump ALL FOUR version
  carriers (pyproject, runtime, SDK, npm) together. 2.9.3 was a
  dependency-only release (boxlite 0.12.0) that shipped between here and
  the mesh work; PyPI never reuses versions, so the mesh release is 2.9.4.

## What's new in 2.9.1 — robustness sweep

- **Refusals stay honest over HTTP** — the 422 body now carries the full
  envelope with a bare-token `refusal_reason`, so `RefusalError` works the
  same in-process and over the wire.
- **No silent wrong answers** — thousands separators, negative numbers,
  dates-as-limits, duplicate probe names and enum collisions are all caught
  or refused instead of guessed.
- **Results never 500 the service** — `Decimal`/`date`/`bytes` and cyclic
  structures are coerced or rendered safely.
- **Continuous guards** — precision/recall sweep, malformed-input sweep and
  a new robustness CI workflow across three operating systems.

## What's new in 2.9.0 — Plasma EDR integration

- **`plasma:` source connector** — reads events.jsonl from Plasma's
  WHIDS/krabsetw/identity sensors on Windows nodes; normalizes to the
  standard event shape; validation counts parse errors.
- **Security probes** — `critical_alerts`, `failed_logons`,
  `new_scheduled_tasks`, `events_by_type`, `events_by_host` — with
  birth traps.
- **Actuation with proof** — `neuralosd actuate` (dry-run → plan_id →
  apply → undo), every step journaled with who/when/what/why/rollback.
  Five actions: block_ip, isolate_host, disable_user, rotate_credential,
  quarantine_file.
- Dispatch order fix: prefix sources checked before extension sources.

## What's new in 2.8.0 — joins everywhere + roles

- **Joins for every source kind** — `--extra-source` now takes sqlite,
  Excel, JSON, authenticated APIs (credentials caged), or CSV; named joins
  (`--on prices:region=region`) are deterministic nested loops.
- **Roles management** — `neuralosd roles` manages allow-lists and
  row-level filters with validation and a journal; `serve` enforces them
  per request via the `X-NeuralOS-Role` header.
- Fixed: the RBAC row cage left a stale `count` next to filtered rows;
  `--extra-source` was silently dropped by a CLI dest-name mismatch.

## What's new in 2.7.0 — durable builds + doctor

- **Pi Durable** — `neuralosd build "<capability>" --durable`: the build
  conversation runs in a crash-resumable Pi Durable harness with
  exactly-once submissions; `--resume` continues after a crash.
  `neuralosd pi durable --status|--steer|--stop` for operator sessions.
- **`neuralosd doctor`** — health-checks every integration in one command.
- **Faster ops on big audits** (bounded reads) and **smarter build
  prompts** (bridge inventory + probe names + data sample up front).

## What's new in 2.6.0 — natural language builds

- **pi as the builder** — `neuralosd build "average shipping cost per unit
  by region"`: the pi coding agent writes the probe code, neuralosd
  verifies it (banks untouched, instance loads, banks replay green —
  anything else is restored). Default model: z-ai/glm-5.3-flash.
- **pi as the operator** — `neuralosd pi ask "why did refusals go up?"`:
  natural-language ops over the closed command list.
- `neuralosd pi --setup` verifies pi, the model, and a live ping.

## What's new in 2.5.0 — agent2agent + durable

- **synapse-gateway, for real** — the mesh client now speaks the documented
  gateway REST surface (`/api/mesh/*`, Bearer token from
  `REACTORPRO_GATEWAY_TOKEN` or gateway.env). Ask any peer:
  `neuralosd mesh send --target grip-001 "summarise the build"`. Durable
  tasks, mailbox, trust — and `mesh setup` to verify it all.
- **Temporal durable execution** — the loop's recurring work (golden bank,
  gap mining, shadow evaluation, snapshots) as durable activities:
  `neuralosd temporal --setup`, `temporal worker`, `temporal
  schedule-create --cron "0 2 * * *"`.

## What's new in 2.4.0 — sources, proof, trust

- **agent-browser connector** — `init --source browser:<url>` turns a web
  page into a profiled source through the
  [agent-browser](https://github.com/vercel/agent-browser) CLI:
  accessibility-tree snapshots become rows, roles become caged enums, and
  `neuralosd browser --session` drives persistent sessions (open / snapshot
  / click / fill / network). Verified answers now reach the web.
- **Authenticated API sources** — `init --source api:<url>` with credential
  **caging**: the instance stores only a secret *reference*
  (`scrt:` / `op:` / `env:`), resolved at ask time — the secret never
  touches disk.
- **Multi-source instances with caged joins** — `--extra-source` + `--on`:
  one instance, several row sources, one deterministic join.
- **Value-level oracles** — golden cases now verify the ANSWER with typed
  shapes (count / percent / ratio / date / text) and invariants. Wrong
  value ≠ pass, even when routing is perfect.
- **Snapshot pinning** — `snapshot --label q3` freezes hashed observations;
  `ask --as-of q3` answers from the pin after the source changes.
  Answers become reproducible evidence.
- **RBAC / row-level caging** — `acl.json` gives roles probe allow-lists
  and row filters; `ask --role analyst` serves only what that role may see.
- **Refusal-rate SLO + fleet dashboard** — `slo` and `fleet` quantify the
  menu-gap signal; exit 1 on breach.
- **Golden-bank CI badge** — `badge` emits a shields.io endpoint + a GitHub
  Actions gate; bank health lives in the README, outside the box.
- **Cluster-driven synonyms** — `synonyms` proposes triggers from gap
  clusters (audit score vectors + caged enums as ownership evidence);
  human-approved, applied to derived metrics, emitted as edit suggestions
  for probes.py.
- **Streaming windows** — log instances get a caged `recent_events(minutes)`
  probe: ask over "the last hour".

## What's new in 2.3.0 — the loop grows up

Ten closing moves that turn the verify-answer loop into a self-improving
one. Full details in [Usage §6b](usage.md#6b-close-the-loop-v230) and the
[changelog](changelog.md).

1. **Probe birth traps** — every reason-installed probe synthesizes its
   misuse trap into `traps.json` and **proves the refusal** with the live
   router before the loop reports success. A capability ships guarded, or
   the install fails loudly.
2. **Refusal clustering** — `gaps` clusters refusals into patterns with
   cost framing: *"this gap cost you 412 refused queries across 38
   phrasings."* Prioritize by what users repeatedly want.
3. **Negative-feedback ingestion** — `neuralosd feedback` turns a
   thumbs-down into a bank candidate with the user's correction attached;
   `--apply` promotes only **proven** candidates.
4. **Schema-similarity probe transfer** — `neuralosd transfer` proposes a
   schema sibling's probes with the golden bank translated and re-oracle
   flagged. Proposals never auto-install.
5. **Oracle provenance** — `golden --record` stores who verified a value,
   when, from what source, how; `golden --receipts` prints the evidence
   chain. The golden bank is an evidence chain now, not just a test file.
6. **Shadow mode** — `reason --shadow` installs probes that cannot serve
   traffic; `shadow --evaluate/--promote` promotes only on oracle
   agreement. Kills the "generated probe confidently wrong" class.
7. **Consensus** — `reason --consensus-model` requires a second, DIFFERENT
   model to independently pick the same ids; disagreement refuses the
   install.
8. **Auto-deprecation** — `neuralosd mothball` demotes probes nobody
   queries (kept on disk, reinstatable). Tight menus route better.
9. **Schema-drift re-audit** — `neuralosd drift` re-profiles a changed
   source and flags the probes it breaks *before* they fail at runtime.
10. **Federated gap learning** — `gaps --export-fingerprints` /
    `--ingest-fingerprints`: peers on the mesh share anonymized token-pair
    hashes + counts, never the questions. Capability discovery,
    crowd-sourced, privacy-preserving.

## What's new in 2.1–2.2 — more sources, deeper Excel

- **SQLite connector** — `neuralosd init --source app.db` profiles a
  database with stdlib `sqlite3` (zero deps, works in the frozen binary).
- **Deep Excel** — formulas, every sheet, and **named ranges** profiled;
  `sheets` / `named_ranges` / `formula_scan` probes scaffolded.
- **Log sources** — `syslog:<path>` (RFC3164/5424, stdlib only),
  `journal:[unit]` (journald), `wevtutil:<Channel>` (Windows Event Log) —
  all normalized to `{ts, host, app, level, message}` events.
- **Auto-trap synthesis** — every registered probe gets its misuse trap in
  `traps.json` at birth (`NEURALOSD_AUTO_TRAPS=0` disables).
- **Cross-instance bridge fix** — no instance can inherit another's data
  layer.

Also in recent releases: the [`neuralosd_sdk`](sdk.md) Python/JS clients,
bearer-token auth on `serve`, and the import auditor (`neuralosd audit`).
