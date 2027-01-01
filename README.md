# neuralosd — deterministic-first agentic runtime

**One pip install. Two sandbox backends. Any data source. Offline. On CPU.**

`neuralosd` is the agentic runtime for [neuralOS](https://neuralos.ng) — the
121M-parameter on-device tool-calling model. It turns any data source into a
private, offline question-answering service inside hardware-isolated microVMs.

```bash
pip install neuralosd[all]

# or with uv (faster, and can supply its own Python)
uv pip install "neuralosd[all]"
uv tool install neuralosd                      # global CLI
uvx neuralosd ask --instance-dir . "how many rows"   # no install at all
```

Keep an install current with `neuralosd update --check` (or `neuralosd update
--yes`): pip/uv/pipx installs upgrade through their package manager; the
standalone binaries verify the release's sha256 before an atomic swap. There
is no silent background updater.

Every command documents itself: `neuralosd help` lists the surface,
`neuralosd help <command>` (or `<command> --help`) prints a full page with
examples, exit codes and safety notes, and `neuralosd help --json` emits the
machine-readable catalogue for orchestrating agents.

## Single-file binaries (no Python required)

Every [release](https://github.com/DrOlu/neuralosd/releases) ships standalone
Nuitka binaries in **three variants** — the Python runtime, the framework, the
docs and the skills are all embedded in one file:

| Variant | File | Adds |
|---|---|---|
| base | `neuralosd-<platform>` | framework + docs + skills + on-device model |
| boxlite | `neuralosd-boxlite-<platform>` | + the BoxLite microVM engine |
| msb | `neuralosd-msb-<platform>` | + the Microsandbox `msb` runtime |

Each variant carries **exactly** its own backend — check with
`neuralosd backends`:

```
Sandbox backends:
  boxlite  [available]
  msb      [not installed]
```

| | macos-arm64 | linux-x64 | linux-arm64 | windows-x64 |
|---|---|---|---|---|
| base | ✓ | ✓ | ✓ | ✓ |
| boxlite | ✓ | ✓ | ✓ | — |
| msb | ✓ | ✓ | ✓ | ✓ |

— = no upstream wheel for that platform (boxlite: no Windows build).
macOS binaries are Apple-silicon only — there is no Intel-macOS (x64) build.

```bash
# base
curl -L -o neuralosd https://github.com/DrOlu/neuralosd/releases/latest/download/neuralosd-linux-x64
chmod +x neuralosd
./neuralosd init --source data.csv --name mydata
./neuralosd ask --instance-dir ./mydata "how many rows"

# with a sandbox backend
curl -L -o neuralosd-msb https://github.com/DrOlu/neuralosd/releases/latest/download/neuralosd-msb-macos-arm64
chmod +x neuralosd-msb
./neuralosd-msb backends            # msb [available]
./neuralosd-msb deploy --instance-dir ./mydata --name box --backend msb
```

The first run extracts the payload once (~10 s); later runs are cached and
start in ~0.25 s. Built with [Nuitka](https://nuitka.net); every binary is
verified by an end-to-end CLI smoke suite plus a strict backend check in CI.

### Beyond what's baked in: the sidecar

A frozen binary cannot import the host's packages — installing a library does
not make it visible. So when a probe needs something the binary doesn't carry,
it can run that probe in the **host Python** instead, via a small helper:

```bash
# on the HOST (not inside the binary):
pip install neuralosd        # provides the `neuralosd-sidecar` command
pip install pypdf pywinrm    # whatever your probes need

# then just use the binary as normal — it delegates automatically
./neuralosd-msb ask --instance-dir ./mydata "pdf pages"
```

**No Python on the machine?** uv can supply one. `neuralosd sidecar --setup`
creates a dedicated environment at `~/.neuralosd/sidecar` — installing a
Python if necessary — and the binary then finds it with **no configuration at
all**:

```bash
neuralosd sidecar --status                      # uv found? provisioned?
neuralosd sidecar --setup --with pypdf,pywinrm  # create it
neuralosd sidecar --setup --force               # rebuild from scratch
```

Provisioning is always explicit — it touches the network, so it never happens
silently while answering a question.

How it decides:

| Situation | Behaviour |
|---|---|
| probe's imports all resolve in the binary | runs **in-process** (fast, no subprocess) |
| probe's import is missing (even lazily, inside the function) | retried in the **sidecar** |
| probe marked `tier="sidecar"` | always runs in the sidecar |
| missing import, no sidecar installed | exits with `pip install <lib>` and the `neuralosd sidecar --setup` hint |

Opt out with `NEURALOSD_SIDECAR=off`, or point at a specific helper with
`NEURALOSD_SIDECAR=/path/to/neuralosd-sidecar`.

So the binary stays **one stable file**, and you never rebuild it to gain a
library — you just add the library to the helper.

## What it does

```
YOUR DATA (CSV, DB, API, logs)     THE RUNTIME                THE RESULT
──────────────────────           ──────────────            ──────────────
profile → model → generate  →   @probe + router    →    ask in English,
                         →   chains + guardrails     get answers with
                         →   serve + monitor         their proof band
```

Every answer carries a **verification band**: `execution` (the probe ran and
the results gate passed), `golden` (the exact question is in the
human-written bank and its typed value oracle agreed), or `refused`. It is
a proof of the path, not a promise that the business logic is right — see
[Security](docs/security.md) and the envelope contract in
[the reference](docs/reference.md).

Connectors: CSV/TSV, SQLite, Excel, JSON/JSONL, syslog, journald, Windows
Event Log, REST APIs, browser snapshots, **Plasma EDR** events,
**mitmproxy HAR** captures, and **rea** evidence bundles.

**Plasma, driven end to end.** Plasma 1.24 publishes its CLI as
`plasma help --json`; neuralOSd turns every generatable read-only command
into a typed probe and keeps plan-gated containment/prevention two-step:

```sh
neuralosd plasma init --out ./plasma-estate --root .plasma
neuralosd ask --instance-dir ./plasma-estate "is the estate healthy"
neuralosd plasma plan "enforce run" --root .plasma   # dry-run, recorded
neuralosd plasma apply plp_0123456789ab --root .plasma
```

No shell, no arbitrary execution, and the model is never in the action
path. See [Plasma EDR](docs/plasma.md).

**Plugins, without forking the core.** Probe packs, data sources, model
providers (on-device, Ollama, OpenAI-compatible), sandbox backends and audit
sinks share one versioned manifest and registry. A provider may only name a
probe already in the menu; the gate, signed envelope and audit chain stay
core-owned.

```sh
neuralosd plugin new acme --kind probes --out ./acme
neuralosd plugin enable acme --instance-dir ./sales --path ./acme
neuralosd ask --instance-dir ./sales --model-provider ollama:llama3.1 "…"
```

See [Plugins](docs/plugins.md).

## Two sandbox backends

| Backend | Install | Best for |
|---|---|---|
| **BoxLite** | `pip install neuralosd[boxlite]` | persistent service boxes, CoW clones, port publication |
| **Microsandbox** | `pip install neuralosd[msb]` | live RAM snapshots, CoW forks, declarative recreate |

Both run the same probe contract. Switch by configuration, not code.

## Quick start

```bash
# 1. Install
pip install neuralosd[all]

# 2. Build an instance from your data
neuralosd init --source your_data.csv --name my-analyst

# 3. Deploy into a sandbox
neuralosd deploy --instance-dir ./my-analyst --name my-analyst --backend boxlite

# 4. Ask
neuralosd ask --instance my-analyst "how many records"
```

## The @probe framework

```python
from neuralosd import probe, Instance

@probe(
    description="Customers ranked by lifetime spend",
    triggers=["top customers", "best customers"],
    args={"limit": {"type": "integer", "min": 1, "max": 25, "default": 10}},
    pii=["email"],
)
def top_customers(limit: int = 10):
    return db.query("SELECT ... LIMIT %s", (limit,))

inst = Instance(name="my-analyst", probes=[top_customers])
env = inst.ask("top customers")
print(env["results"])
```

The declaration is enforced, not advisory. Since 3.11.0 the runtime:

- **caps every answer** (200 rows by default, `NEURALOSD_MAX_ROWS`) and says
  so in the envelope (`truncated`), so a probe that ignores its own "small
  results" promise cannot flood a client or the on-device model;
- **validates model-generated arguments** before a probe runs — an unknown
  keyword or a missing required argument is a typed `invalid_arguments`
  refusal with the detail, never a `TypeError` dressed up as data;
- **warns at load when a menu entry and its callable disagree** about
  arguments (`MenuDriftWarning`), instead of failing later on a question;
- **bounds the model engine cache** (4 engines, LRU) and keys it on the full
  argument specs, so a menu edit builds a fresh engine and a long-lived
  server does not accumulate one engine per menu version;
- **freezes each probe's result shape** (`neuralosd shapes --record`,
  3.11.2) — types and keys, never values. Self-test replays report a removed
  key or changed type as drift (a broken probe) and an added key as a note,
  and the per-instance OpenAPI publishes the shape as the `results` schema;
- **gives the on-device model the menu's argument schema** (3.11.4),
  re-extracts arguments the question proves better than the engine did, and
  **caches probe results by `(probe, args)`** with single-flight, so two
  phrasings of a slow report cost one execution;
- **evaluates a build** (`neuralosd eval`): every probe must win its own
  trigger, traps must refuse, and `--execute` measures one cold run per
  probe (rows, latency, empty/error, shape drift) under a budget — with
  `--save`/`--compare` baselines that keep old questions under test. `init`
  runs the routing half automatically;
- **publishes the declaration as a portable spec** (3.11.22): `neuralosd spec
  validate` checks a menu or instance against the open **neuralOS Probe Format
  (`nsp/1`)** — triggers, argument cages, write governance, digests — and
  exits non-zero for CI; `spec export` emits the canonical JSON with per-probe
  and instance digests; `spec schema` prints the JSON Schema. The normative
  specification is at <https://drolu.github.io/neuralOS/probe-format/>;
- **learns from its own refusals** (3.11.24): `neuralosd gaps` classifies every
  gap (missing read/write capability, routing, argument grammar, data), clusters
  paraphrases with the router's trigram signal, ranks by reason × recency and
  writes stable proposals with the audit hash; `neuralosd extend` applies only
  approved triggers, builds read capabilities only on request, blocks write
  builds without `--allow-write`, and `--verify` replays the original questions
  to prove closure. See [the gap loop](docs/gaps.md);
- **extends autonomously when asked** (3.11.27): `neuralosd ask --auto-extend`
  (or `serve --auto-extend`, `NEURALOSD_AUTO_EXTEND=1`, or the `autopilot`
  worker) turns a refused question into a missing read probe via pi, reloads
  the menu in place, re-asks the original question and returns its answer with
  an `auto_extend` receipt — budgeted, cooled down, locked, read-only by
  default. See [autopilot](docs/autopilot.md).
- **one standard instance home** (3.11.31): every created instance is a
  subfolder of `~/neuralos-instances/` (created at install/first run and by
  the npm installer; override with `$NEURALOSD_INSTANCES_HOME`) and carries
  the standard manifest `instance.json` (`neuralosd.instance/1`),
  `golden.json`, `traps.json` and `README.md`. `neuralosd init` defaults to
  `~/neuralos-instances/<name>`; `neuralosd instances [--check|--fix]` lists,
  validates and adopts instances. See [instances](docs/instances.md).
- **eval-first builds** (3.11.32): `neuralosd init` reads the source
  independently and writes source-derived golden value oracles with receipts,
  then runs a build gate (golden replay, routing/traps/execution/paraphrase,
  baseline `build_eval.json`) and records `evals.status`
  (`verified`/`unverified`/`failed`) in `instance.json`, exiting 1 on a
  failed gate. Validation failure/coverage <95% fails closed;
  `neuralosd eval --check-source` catches source drift; pi builds return a
  verification receipt. See [build evals](docs/evals.md).
- **full runtime audit** (3.11.33): policy hooks run before every execution
  path; failed writes and missing change tickets are refused without
  journaling an apply; signature defaults, strict argument bounds and
  per-request PII cache isolation fixed; POST desync, plan-scoped
  idempotency, OpenAPI plan diff/exceptions/ack routes, multi-instance body
  limits and traversal checks; syslog newest-first ISO tails; sidecar,
  reload, plugin and autopilot race fixes. See [changelog](docs/changelog.md).
- **evaluation spine** (3.11.34): deterministic code graders in every eval
  report; capability/regression/security/stability suites; `eval --stability K`
  pass^k/pass@k; model-free `neuralosd redteam` prompt-injection suite (also
  run by every `init` build gate); write `verify=` outcome verification and
  trajectory validation; `neuralosd online` production-trace error analysis,
  routing-proven regression candidates and sanitised JSONL/OTLP export;
  optional advisory judge with calibration — never authoritative. Security
  audit hardened URL schemes, connector path encoding, XML parsing, backup
  restore allowlists and plugin-name traversal. See
  [build evals](docs/evals.md) and [changelog](docs/changelog.md).
- **golden error-field fix** (3.11.35): result fields named `error` with
  null, empty, zero or data values no longer fail golden/eval; only genuine
  non-empty error messages do, consistently across golden, router, eval,
  online trace analysis and writes. See [changelog](docs/changelog.md).
- **reported-issue fixes** (3.11.38): read/write tie-breaking; model/provider
  fallbacks can no longer execute or name write/confirm or unexposed probes;
  `confirm=True` always pauses without a store and multi-instance serving gains
  an authenticated confirmation route; `neuralosd nah test` dispatch fixed.
  See [changelog](docs/changelog.md).
- **documentation map and quality gate** (3.12.1): `docs/start-here.md` role-based navigation, CI pyflakes-grade lint gate, and cleanup of 95 unused-import/f-string findings across the source tree.
- **security and state-machine hardening** (3.12.0): fail-closed plugin middleware/validators/policy hooks/transformers (`plugin_transform_failed`), plugin fingerprint in cache keys, transactional plugin registry/API updates with rollback, symlink rejection and source-compiled plugin loading, write undo args/journaling, TTL/ack fixes, approval/spawn state-machine guards, SQL field allowlist for agent steps, generic 500s with server-side logging, keep-alive body draining and URL validation. See [security](docs/security.md).
- **plugin API v2, enterprise capabilities and REST overhaul** (3.11.45): 21 plugin capability kinds (transformers, validators, retrievers, auth/secret/tenant providers, cache/state stores, notifiers, approval channels, exporters, policy engines, widgets, adapters and more), ordered middleware with recorded `plugin_effects`, permission-checked context, layered validated config, dependency ordering, bundles/profiles, quarantine/reload, process protocol v2 (health/reload/events/env grants), lockfile v2 + SBOM + verify/conformance, SSO header/static/hashed auth providers, tenant-scoped cache and audit attribution, JSON policy-as-code on read/write probes, WORM/JSONL/HTTP audit export, legal hold, compliance evidence packs, rate limits, and a REST overhaul (PATCH/DELETE/HEAD/OPTIONS, 405 + Allow, ETag/304, RFC 7807-style errors, plugin lifecycle endpoints, SBOM/compliance/legal-hold routes). See [plugins](docs/plugins.md) and [API](docs/api.md).
- **cache correctness, refresh, timeouts, timestamp hygiene, day grace and stale policy** (3.11.43): probe-source `code_hash` is part of the ask cache key, cache entries and envelopes (an edited probe always re-executes); cache entries carry host and instance-path identity so a copied cache is ignored; `ask --refresh/--no-cache` and HTTP `refresh: true` / `?refresh=1` force a cache bypass; stale cached answers are auto-refreshed by default (`cache_when_stale=refresh`, or `serve` marked stale); per-probe timeouts are enforced in ask, serve, golden, eval and shapes with `--max-seconds`/`--case-timeout` caps and clear `TIMEOUT`/`timeout` reporting; `normalize_timestamps(value, tz=...)` normalizes naive DB-helper strings (`fetched_utc`/`db_now`) and `neuralosd lint` flags naive source formatting with the shared `naive_timestamp` code; day freshness supports `grace_s` with `grace_until` and an injectable `clock`; optional `--refuse-stale`/`NEURALOSD_REFUSE_STALE=1` returns `refusal_reason: "stale_data"` (exit 2 / HTTP 422) while preserving `freshness`/`data_as_of`; OpenAPI and fleet health updated. See [freshness](docs/freshness.md).
- **freshness, envelope and integration upgrades** (3.11.42): probes can declare
  `freshness=` or return reserved `_freshness`/`_summary` metadata; envelopes
  carry `data_as_of`, `freshness.state` (`fresh`/`stale`/`unknown`),
  `verification.freshness_gate`, `summary`/`headline`, UTC ISO-8601 `Z`
  timestamps (`ts_utc`, `checked_utc`, `checked_at`, `cached_at`), and an
  `audit: {seq, hash}` ledger reference with idempotent `ask_id`; per-probe
  `cache_ttl_s` and `timeout_s` work over HTTP; refusals carry near-miss
  `suggestions`; `neuralosd instances --health --json` and `/v1/instances`
  expose fleet freshness/health; `neuralosd shapes` flags naive timestamps.
  See [freshness](docs/freshness.md).
- **agent-loop-native surface** (3.11.41): actionable refusals
  (`retryable`, `hint`, `next_actions`, `missing_args`), `validate` and
  `dry_run` tools, compact menu profiles and response shaping (`detail`,
  `fields`, `limit`, `cursor`, `explain_cost`); durable SQLite-backed plans,
  runs, checkpoints, idempotency, cancellation/resume and approvals; goal →
  plan → act workflows with read fan-out, write approval gates and undo;
  per-run budgets, duplicate/stagnation/circuit-breaker guardrails and scoped
  run tokens; timeline events (JSON/NDJSON/SSE), `explain` and sanitized
  trace export; `neuralosd missions` agent mission evals with loop metrics;
  and multi-instance `/capabilities`, `/ask`, `/validate` with provenance and
  preserved per-instance RBAC. See [agent loops](docs/agent-loops.md).
- **optional nahGuard guard** (3.11.36): off-by-default integration with the
  local deterministic [nah](https://nahguard.ai) guard. `neuralosd nah
  status|setup|test` installs runtime hooks (Pi, Claude Code, Codex, ...),
  reports the fail policy and dry-runs commands; `NEURALOSD_NAH=1` checks
  Pi/Pi Durable launches, process plugins, browser/log connectors, deploy
  backends and sandbox adapters through `nah test --json`, with fail-open or
  fail-closed policy. See [nahGuard integration](docs/nah.md).

## Freshness, summaries and fleet health

```python
from neuralosd import probe, require_fresh_day

@probe(description="Availability today", triggers=["availability today"],
       freshness={"max_age_s": 86400, "kind": "day", "timezone": "UTC"},
       cache_ttl_s=30, timeout_s=20)
def availability_today():
    days = read_rolling_log()
    return {"days": days,
            "_freshness": require_fresh_day(days, tz="Africa/Lagos"),
            "_summary": {"text": "Availability today",
                         "headline": {"runs": days[-1]["runs"]}}}
```

The envelope promotes `data_as_of`, `freshness` (`state`, `age_seconds`,
`max_age_s`, `checked_at`, optional `grace_s`/`grace_until`),
`verification.freshness_gate`, `summary` and `headline`, and strips reserved
keys from results. Cache hits/entries carry `code_hash`, host/path identity,
`cached`, `cached_at`, `checked_at` and `age_s`; `ask --refresh` (or HTTP
`refresh: true` / `?refresh=1`) forces a re-run; stale cached answers refresh
automatically. `--refuse-stale` returns `refusal_reason: "stale_data"` with
the freshness preserved. `normalize_timestamps(value, tz=...)` turns naive
DB-helper values (`fetched_utc`, `db_now`) into ISO-8601 with an explicit
offset; `neuralosd lint` flags naive timestamp formatting in source. Probes
run under per-probe timeouts in ask/serve/golden/eval/shapes, with
`--max-seconds`/`--case-timeout` caps. `neuralosd instances --health --json`
and `GET /v1/instances` report fleet health/freshness. See
[freshness](docs/freshness.md).

## Agent loops (durable plans, guardrails, approvals)

```bash
# validate without executing, then run a durable loop
neuralosd validate --instance-dir ./sales "total revenue by region"
neuralosd agent plan --instance-dir ./sales --goal "total revenue by region"
neuralosd agent run --instance-dir ./sales --plan-id lp_… --wait
neuralosd agent explain --instance-dir ./sales --id run_…

# loop-shaping flags keep envelopes small
neuralosd ask --instance-dir ./sales --detail compact --fields total \
  --limit 5 --explain-cost "total revenue"

# mission evals with loop-length / tool-choice / refusal-recovery metrics
neuralosd missions --instance-dir ./sales
```

HTTP adds `/validate`, `/agent/plan(s)`, `/agent/runs`, `/agent/approvals`,
`/agent/explain/{id}` and a sanitized `/agent/trace`; multi-instance serving
adds `/capabilities`, unified `/ask` and `/validate`. See
[agent loops](docs/agent-loops.md) for the full contract.

## Chains (multi-step answers)

```python
from neuralosd import chain, ChainRunner

@chain(name="genre_deep_dive", steps=[
    {"probe": "top_genres"},
    {"probe": "tracks_by_genre", "args": {"genre": "{{step_0.genre}}"}},
])
def genre_deep_dive(ctx): ...

runner = ChainRunner(probes_by_name)
runner.register("genre_deep_dive", genre_deep_dive._chain_steps)
result = runner.run("genre_deep_dive")
```

## Meta-selector (multi-instance routing)

```python
from neuralosd import MetaSelector

selector = MetaSelector({
    "finance": {"description": "revenue, invoices, customers"},
    "ops":     {"description": "incidents, uptime, alerts"},
})
instance = selector.route("how many open incidents")  # → "ops"
```

## HITL guardrails

```python
from neuralosd import ConfirmStore
store = ConfirmStore()
pending = store.create(probe_fn, args, reason="low confidence")
# ... human confirms ...
result = store.confirm(pending["confirm_token"])
```

## Optional nahGuard boundary guard

neuralosd can optionally use [nah](https://nahguard.ai) as an outer
deterministic handbrake around coding-agent and subprocess actions. It is
off by default and never required.

```bash
neuralosd nah status             # binary, policy, Pi hook
neuralosd nah setup pi           # install nah's Pi extension
export NEURALOSD_NAH=1           # guard neuralosd subprocess boundaries
neuralosd nah test "git push --force"   # dry run (exit 0 delegate, 1 block)
```

With `NEURALOSD_NAH=1`, guarded boundaries include Pi/Pi Durable launches,
process plugins, `agent-browser`/log CLI connectors, MSB/BoxLite deploy
backends and sandbox adapters. `NEURALOSD_NAH_FAIL_CLOSED=1` blocks when nah
is missing, times out or returns malformed output; the default is fail-open.
Probe/plugin authors can call `neuralosd.nah.run_guarded(...)`. See
[nahGuard integration](docs/nah.md) and [security](docs/security.md).

## HTTP API (`neuralosd serve`)

```bash
neuralosd serve --instance-dir ./my-instance --port 9998 --api-key "$KEY"
# OpenAPI 3.1: http://127.0.0.1:9998/openapi.json
# HTML reference: http://127.0.0.1:9998/docs
```

Authenticated `/v1` API over the same engine: discovery, ask, typed probe
execution, the plan lifecycle with idempotency and a per-instance lock, an
append-only hash-chained audit log, reload and metrics. `--read-only` refuses
every mutation; `--tls-cert/--tls-key` wrap the listener; the default bind is
loopback and a non-loopback bind requires a non-default key. See the
[HTTP API guide](docs/api.md).

## MCP server (a guarded surface for AI agents)

```bash
python3 -m neuralosd.mcp --dir /path/to/instance
# or add to Claude Desktop / Cursor MCP config
```

The server exposes eighteen tools — `ask`, `search`, `describe`, `catalog`,
`explain`, `health`, `memory`, `trace`, `delegate`, `discover`, `validate`,
`dry_run`, `agent_plan`, `agent_run`, `build`, `shadow`, `mothball`,
`confirm` — and every call goes through the same router
as `neuralosd ask`: the calibrated gate, argument caging, PII masking, the
results gate, the cache and the audit ledger. A refusal is a result with a
machine-readable `refusal.code`, not an error and never a guess. Tools are
discovered with `search`/`describe` instead of dumping the whole menu into
the agent's context.

Agents get the contracts a harness needs: `agent_id` / `session_id` /
`run_id` stamped on the audit row, per-agent ACL/PII/budget from
`acl.json`, `idempotency_key` so a retry never executes twice, session
memory, run traces, mesh delegation, HITL `confirm`, and the verified
`build`/`shadow`/`mothball` lifecycle.

The HTTP service (`neuralosd serve`) carries the same contracts: `POST /ask`
(sync or `async: true`), `GET /runs/{id}`, `GET /audit`, `GET /tools`,
`POST /v1/confirm/{token}`, with `X-Agent-Id` / `X-Session-Id` /
`X-Run-Id` headers.

## Code signing

Release binaries are currently **unsigned**. Windows Authenticode signing
through [SignPath](https://signpath.io) is planned and will be enabled when
the signing identity is approved; until then, verify a download against the
`sha256` digest published in the GitHub release metadata (`neuralosd update`
does this automatically for binary installs).

## License

[MIT](LICENSE)
