# CLI reference — every subcommand

`neuralosd` ships **65 top-level subcommands**, an `agent` group with **12 subcommands**, a `mesh` group with **20 subcommands**, and a `door` group with **3 subcommands**. This page is the complete reference: one entry per command, its key flags, and a runnable example. For guided tutorials see [usage](usage.md); for the Python/HTTP API see [reference](reference.md); for end-to-end recipes see the [cookbook](cookbook.md).

Conventions used everywhere below:

- **`--instance-dir DIR`** — the instance directory (contains `needle_menu.json`, `banks/`, `ask_audit.jsonl`). Most commands infer it from `./` if omitted. Verification commands (`golden`, `truth`, `invariants`, `calibrate`) historically use **`--dir`** instead — same meaning.
- **Exit codes**: `0` = answered/verified, `2` = refused (a JSON envelope with `error` + `refusal_reason` is printed), other non-zero = operational failure. Applies to `ask`, `serve` health probes, and the verification commands.
- **Arguments are never coerced** — a probe declared `int` will not accept `"42"`; the gate refuses instead of guessing.

## Command map

| Lifecycle | Commands |
|---|---|
| **Create & deploy** | `init` · `instances` · `deploy` · `door` (`list`/`stop`/`proxy`) · `backends` · `sidecar` |
| **Ask & serve** | `ask` · `validate` · `serve` · `reason` · `browser` |
| **Agent loops** | `agent` (`plan`/`plans`/`run`/`tools`/`status`/`events`/`wait`/`cancel`/`resume`/`approvals`/`decide`/`explain`) · `missions` · `flow` |
| **Author capabilities** | `build` · `pi` · `temporal` · `gaps` · `extend` · `autopilot` · `synonyms` · `transfer` · `shadow` · `feedback` · `mothball` · `drift` · `snapshot` |
| **Verify & observe** | `eval` · `golden` · `truth` · `invariants` · `shapes` · `calibrate` · `lint` · `spec` · `openapi` · `diff` · `slo` · `fleet` · `badge` · `doctor` · `audit` |
| **Act & watch** | `actuate` · `writes` · `plan` · `confirm` · `watch` · `roles` · `scrub` |
| **Operate** | `metrics` · `backup` · `restore` · `migrate` · `flow` · `cdc` · `nah` |
| **Plasma (EDR)** | `plasma` (`catalog`/`init`/`probes`/`call`/`plan`/`apply`/`pending`/`health`) |
| **Plugins** | `plugin` (`list`/`inspect`/`enable`/`disable`/`test`/`new`/`sources`/`providers`/`doctor`/`lock`/`install`) |
| **Mesh (Synapse)** | `mesh serve` · `register` · `discover` · `agents` · `ask` · `delegate` · `send` · `task-create/status/cancel/retry` · `mailbox` · `trust` · `setup` · `gossip-push` · `gossip-pull` · `preflight` · `gaps` · `verify` · `health` |
| **Meta** | `docs` · `version` · `update` · `help` |

---

## Create & deploy

### `init` — scaffold a new instance from a data source

```sh
neuralosd init --source ./sales_2024.csv --name global-sales
neuralosd init --source postgresql://user:pass@host/analytics --name fin --packages pandas
neuralosd init --source syslog:/var/log/system.log --name syslog --header "X-Tenant: acme" --secret-ref pg_password
neuralosd init --source plugin:acme:events.csv --plugin-dir ./acme --name acme
```

| Flag | Purpose |
|---|---|
| `--source` | CSV path, DB DSN, JSON, log path, or API URL (repeatable: multi-source instances) |
| `--name` | Instance name (used in service mode + mesh) |
| `--out` | Output directory (default `~/neuralos-instances/<name>`) |
| `--extra-source` | Append additional sources after scaffolding |
| `--header K: V` | Inject a header for API sources |
| `--secret-ref NAME` | Reference a secret by name instead of embedding it |
| `--since` / `--on` | Time-window hints for log/API sources |
| `--packages` | Extra pip packages the generated probes may import |
| `--plugin-dir DIR` | Load a source plugin for `--source plugin:NAME:SPEC` |
| `--no-eval` | Skip the build gate and baseline (oracle golden is still written) |

`init` records `evals` in `instance.json`: `status` is `verified` when
source-derived oracle values matched, `unverified` for live API / browser /
plugin / external-log sources that cannot be read independently at build
time (with `unverified_probes`), or `failed` on a wrong value, data-health
failure, probe error or answered trap. Oracle receipts carry `by`, `when`,
`source`, `method`, `dataset_sha256` and `as_of`. See
[build evals](evals.md).

Without `--out` the instance lands in the standard instance home at
`~/neuralos-instances/<name>` (override with `$NEURALOSD_INSTANCES_HOME`).
Every generator — `init`, plugin sources, `plasma init` — writes the same
standard layout: `instance.json` (`neuralosd.instance/1` manifest),
`probes.py` (or `needle_menu.json` + `bridge.py`), `golden.json`,
`traps.json`, `README.md`. `init` is eval-first: it reads the source
independently, writes source-derived oracle golden cases with receipts,
replays them, runs the build eval (routing, traps, execution, paraphrase),
saves `build_eval.json`, and records `evals.status`
(`verified`/`unverified`/`failed`) in `instance.json`; a failed gate exits 1.
See [build evals](evals.md), [instances](instances.md) and
[usage §3](usage.md#3-build-an-instance).

### `instances` — list and check the standard instance home

```sh
neuralosd instances
neuralosd instances --check
neuralosd instances --fix
neuralosd instances sales --json
```

| Flag | Purpose |
|---|---|
| `NAME ...` | Restrict to named instances (default: every subfolder of the home) |
| `--home DIR` | Use a different instances home (default `~/neuralos-instances` or `$NEURALOSD_INSTANCES_HOME`) |
| `--check` | Exit 1 if any instance is missing standard files |
| `--fix` | Add missing `instance.json`, `golden.json`, `traps.json`, `README.md` without overwriting |
| `--json` | Machine-readable report |

The instances home is created at install/first run (and by the npm
installer). `--fix` adopts legacy instances into the standard layout. See
[instances](instances.md).

### `deploy` — deploy the instance into a sandbox

```sh
neuralosd deploy --instance-dir ./global-sales --backend boxlite --name sales-prod --port 8501
neuralosd deploy --instance-dir ./global-sales --name sales-2 --backend msb --from-template sales-gold
neuralosd deploy --instance-dir ./global-sales --name sales-gold --save-template sales-gold --force
neuralosd deploy --instance-dir ./global-sales --backend fake --plugin-dir ./my-backend --name sales-edge
```

| Flag | Purpose |
|---|---|
| `--backend` | `boxlite` (recommended) or `msb` (Microsandbox); default lists via `backends` |
| `--name` / `--port` / `--bind` | Sandbox name, host port, bind address |
| `--packages` / `--index-url` | Extra packages inside the sandbox (custom index for air-gapped hosts) |
| `--from-template` | Clone a saved instance template |
| `--save-template` | Snapshot this instance as a reusable template |
| `--force` | Replace an existing sandbox of the same name |

### `door` — manage deployed instance doors (host → sandbox)

```sh
neuralosd door list --json
neuralosd door stop sales-prod
neuralosd door proxy --name sales-prod --port 8501 --target 8420 --host 0.0.0.0
```

- **`door list`** — every registered door with its backend, ports and health (`--json` for machine-readable).
- **`door stop NAME`** — stop the sandbox and forget the registration.
- **`door proxy`** — expose the sandbox's service port on the host (`--name`, `--port`, `--target`, `--host`, `--backend`, `--instance-dir`).

### `backends` — list available sandbox backends

```sh
neuralosd backends
```

Prints which of BoxLite / Microsandbox are installed and usable on this host, with hints for missing ones.

### `sidecar` — provision a sidecar environment

```sh
neuralosd sidecar --python /usr/bin/python3 --force
```

Single-file binaries can't carry every scientific library. The sidecar provisions a Python environment so the binary can use **host libraries** (pandas, numpy, …) without a sandbox. `--force` rebuilds; the binary detects and uses it automatically.

---

## Ask & serve

### `ask` — ask a question

```sh
neuralosd ask --instance-dir ./global-sales "total revenue by region"
neuralosd ask --instance-dir ./syslog --role oncall --as-of 2026-12-01 "failed logins on ws1"
neuralosd ask --strict --instance-dir ./fin "net margin per quarter"
```

| Flag | Purpose |
|---|---|
| `--model` | Load the on-device model as a routing fallback |
| `--model-provider SPEC` | Routing fallback: deterministic, `ollama[:MODEL]`, `openai:BASE:MODEL` |
| `--plugin-dir DIR` | Load a plugin directory for this call (repeatable) |
| `--strict` | Reject answers that fall back to partial menus |
| `--explain` | Dry run: show the probe, arguments and gate decision without executing or auditing |
| `--as-of ISO` | Point temporal questions at a specific date |
| `--role ROLE` | Ask under an `acl.json` role (allow-list + row filters apply) |
| `--auto-extend` | On refusal, autonomously build the missing read probe, reload and answer |
| `--auto-write` | Allow autonomous write-probe builds (still confirmation-gated) |
| `--auto-max-per-hour`, `--auto-timeout` | Build budget and build timeout |

**Exit `0`** with populated `results`, or **exit `2`** with `results: null` and a typed `refusal_reason` (`no_probe_matches`, `dropped_filter`, `arg_type_mismatch`, …). A refusal is an answer, not an error — every refusal is journaled to `ask_audit.jsonl` and can become a roadmap item via `gaps`. See [usage §6](usage.md#6-ask-questions).

### `serve` — start the authenticated HTTP API

```sh
neuralosd serve --instance-dir ./global-sales --port 9998 --api-key "$KEY"
neuralosd serve --instance-dir ./a --instance-dir ./b --port 9998 \
    --read-only --tls-cert server.crt --tls-key server.key
```

| Flag | Purpose |
|---|---|
| `--instance-dir` | Instance directory (repeatable; directory name = instance name) |
| `--instances-dir` | Legacy multi-instance door (kept for compatibility) |
| `--api-key` / `--api-key-file` | API key(s); default lab key `neuralosd` |
| `--read-only` | Refuse apply/undo/reload (reads and dry-runs remain) |
| `--tls-cert` / `--tls-key` | Wrap the listener in TLS (both required) |
| `--timeout`, `--max-body`, `--max-output`, `--plan-ttl` | Limits |
| `--audit/--no-audit` | API audit chain (default on) |
| `--allow-mesh` | Enable the mesh discover/preflight/delegate endpoints (off by default) |
| `--host` / `--port` | Bind address (default `127.0.0.1:9998`) |
| `--model` / `--strict` | Same semantics as `ask` |
| `--model-provider SPEC` | Routing fallback provider for every instance |
| `--plugin-dir DIR` | Load a plugin directory (repeatable) |
| `--auto-extend` / `--auto-write` | Autonomous extension for HTTP `/ask` (see [Autopilot](autopilot.md)) |

The `/v1` surface, auth, OpenAPI 3.1 at `/openapi.json`, `/docs`, plans,
audit and deployment notes are in the [HTTP API guide](api.md). A
non-loopback bind is refused unless a non-default key is configured.

### `reason` — escalate to a reasoning model, then extend the menu

```sh
neuralosd reason --instance-dir ./global-sales "why did EMEA margins dip in Q3" --consensus-model qwen3:8b
neuralosd reason --shadow --instance-dir ./global-sales "…"          # draft, don't register
```

Runs the multi-step reasoning loop when no probe can answer: proposes derived metrics, optionally reaches consensus across models, verifies against the truth oracle, and (without `--shadow`) registers what passes. Flags: `--model`, `--ollama URL`, `--oracle`, `--scale ratio|percent`, `--consensus-model`, `--shadow`.

### `browser` — drive a named agent-browser session

```sh
neuralosd browser open --url https://status.internal.example --session ops
neuralosd browser snapshot --session ops
neuralosd browser click --target e12 --session ops
neuralosd browser fill --target e7 --text "acme" --session ops
```

Subcommands: `open`, `snapshot`, `click`, `fill`, `type`, `network`, `text`, `setup`. Lets a probe read data that only exists behind a login or a JS-rendered page.

---

## Author capabilities

### `build` — natural language in, VERIFIED capability out

```sh
neuralosd build --instance-dir ./global-sales "shipping cost per unit by region"
neuralosd build --instance-dir ./global-sales --durable "…"         # survives crashes/reboots
neuralosd build --instance-dir ./global-sales --durable --resume    # resume an interrupted build
neuralosd build --instance-dir ./global-sales --provider superagent --timeout 1800 "…"
```

Delegates to the **pi coding agent**: pi profiles the data, writes the probe + triggers + Pydantic args, and the **verification gate** decides. The gate merges only clean work — golden bank and truth oracle must stay **byte-identical**, all questions must replay green — otherwise the instance is auto-restored to its pre-build state. Flags: `--provider` (pi provider; see `NEURALOSD_PI_PROVIDER`), `--session` (inspect/steer an existing session), `--timeout`, `--durable`, `--resume`.

### `pi` — drive the pi coding agent (operator mode + setup)

```sh
neuralosd pi --instance-dir ./global-sales "inspect the banks layout"
neuralosd pi --instance-dir ./global-sales --durable --status       # durable run status
neuralosd pi --instance-dir ./global-sales --steer "use polars"     # steer a running build
neuralosd pi --instance-dir ./global-sales --stop                   # stop the durable run
```

One-shot operator sessions over the same staged bridge `build` uses. Flags: `--model`, `--provider`, `--session`, `--timeout`, `--durable`, `--status`, `--steer MESSAGE`, `--stop`.

### `temporal` — durable execution via Temporal

```sh
neuralosd temporal --setup                                    # check CLI + server + SDK
neuralosd temporal --worker --instance-dir ./global-sales     # run a durable worker
neuralosd temporal --run-activity loop_activity --instance-dir ./global-sales
neuralosd temporal --schedule-create --instance-dir ./global-sales --cron "0 * * * *"
```

For teams standardised on Temporal: runs the self-test/loop as durable workflow activities with schedules. See also the **Restate** route in [usage §6c](usage.md#6c-web-apis-and-trust-v240) if you prefer single-binary durable execution.

### `gaps` — mine reason-classified gap clusters

```sh
neuralosd gaps ./global-sales/ask_audit.jsonl --menu ./global-sales/needle_menu.json
neuralosd gaps ./global-sales/ask_audit.jsonl --since 7d --redact mask --out gaps.json
neuralosd gaps ./global-sales/ask_audit.jsonl --export-fingerprints ./fps.json --min-fingerprint-count 3
neuralosd gaps ./global-sales/ask_audit.jsonl --ingest-fingerprints ./peers.json   # mesh gossip import
```

Classifies every gap (missing read probe, write policy, routing, argument grammar, data), clusters paraphrases with the router's trigram signal, ranks by reason × recency, and emits stable proposal IDs with the audit hash and menu version. `--since`/`--until`/`--max-rows` bound the work; `--redact` makes the report shareable. See [Gap loop](gaps.md).

### `extend` — approve, apply and verify menu growth

```sh
neuralosd extend --instance-dir ./global-sales
neuralosd extend --instance-dir ./global-sales --apply gap_proposals.json
neuralosd extend --instance-dir ./global-sales --apply gap_proposals.json --build
neuralosd extend --instance-dir ./global-sales --verify gap_proposals.json
```

The review-gated loop: mined proposals are inert until approved. `--apply` extends derived metrics and writes exact edit suggestions for code probes; `--build` asks pi to build approved read capabilities. Write proposals require `--allow-write` and a complete `nsp/1` write declaration. `--verify` replays the original questions (closed/open/manual); `--promote-golden` records routing receipts, and opt-in `--promote-traps` records policy refusals.

### `autopilot` — autonomous ask, build, reload and answer

```sh
neuralosd autopilot --instance-dir ./global-sales --once
neuralosd autopilot --instance-dir ./global-sales --interval 60
neuralosd ask --instance-dir ./global-sales --auto-extend "weather today"
neuralosd serve --instance-dir ./global-sales --auto-extend --port 9998 --api-key "$KEY"
```

The autonomous form of the gap loop. A refused question becomes a one-question
proposal, pi builds the missing read capability, the instance reloads in place,
and the original question is re-asked and answered with an `auto_extend`
receipt. Budgeted per hour, cooled down per question and locked per instance.
Write probes require `--auto-write` and still return a confirmation plan. See
[Autopilot](autopilot.md).

### `synonyms` — propose (and apply) trigger synonyms

```sh
neuralosd synonyms --instance-dir ./global-sales               # print proposals
neuralosd synonyms --instance-dir ./global-sales --apply proposals.json
```

The human-gated half of gap mining: reviews the proposed trigger additions, then applies exactly the approved set to derived metrics. Code probes receive an exact edit suggestion; probe source is never silently rewritten.

### `transfer` — propose a schema-sibling's probes for a new source

```sh
neuralosd transfer --from ./sales_2024.csv --to ./sales_2025.csv --min-sim 0.6 --out transfer.json
```

Profiles both sources, finds schema siblings, and translates the golden bank so a proven instance can be re-validated against a new file/database with minimal rewriting.

### `shadow` — canary new probes without serving them

```sh
neuralosd shadow --instance-dir ./global-sales                 # report shadowed probes
neuralosd shadow --instance-dir ./global-sales --evaluate      # one agreement pass vs oracles
neuralosd shadow --instance-dir ./global-sales --promote --min-agreement 0.98 --min-runs 20
```

Shadowed probes run on real traffic but their answers are only **recorded, never served**, until agreement with the oracles clears your thresholds.

### `feedback` — turn a rejected answer into a golden/trap candidate

```sh
neuralosd feedback --instance-dir ./global-sales \
  --question "revenue by region" --verdict bad \
  --correction "exclude intercompany" --by ada --apply
```

The operator feedback loop: records who flagged what, appends to the banks as golden corrections or traps (questions that must keep refusing), `--apply` writes it into the instance.

### `mothball` — demote probes nobody queries (kept, reinstatable)

```sh
neuralosd mothball --instance-dir ./global-sales --age-days 90          # report candidates
neuralosd mothball --instance-dir ./global-sales --age-days 90 --apply  # demote them
neuralosd mothball --instance-dir ./global-sales --reinstate probe_id   # bring one back
```

Shrinks the menu without deleting work — mothballed probes stay on disk and leave no trace in the gate except absence.

### `drift` — re-audit against a changed source schema

```sh
neuralosd drift --instance-dir ./global-sales --source ./sales_2025.xlsx
```

The source changed under a live instance: re-profiles, diffs columns/semantics, and reports which probes/oracles are affected before anything breaks.

### `snapshot` — pin a hashed snapshot of every probe observation

```sh
neuralosd snapshot --instance-dir ./global-sales --label pre-migration-2026-12
```

Cryptographic baselines for every probe's current observation — the reference point `diff`, `drift` and audits compare against.

---

## Verify & observe

### `eval` — evaluate a build: routing, traps, optional cold runs

```sh
neuralosd eval ./global-sales                    # routing only — no probe runs
neuralosd eval ./global-sales --execute --budget 120
neuralosd eval ./global-sales --seed-golden --save
neuralosd eval ./global-sales --execute --compare --check-source
neuralosd eval ./global-sales --suite security --json
neuralosd eval ./global-sales --stability 3
neuralosd eval ./global-sales --suite all --save
neuralosd eval ./global-sales --compare --json
```

Answers three questions about ANY instance the moment it exists: does every
probe win **its own first trigger**, do the traps still refuse, and — with
`--execute` — what does one cold run of each probe return? Routing uses the
gate's `dry_run`, so the default mode executes nothing and works even when
the data source is unreachable. A caged probe whose trigger carries no value
("details of artist") is reported as **needs-argument** — selected, but not
answerable as asked — which is a warning, not a dead probe. `--execute` runs each routable read-only
probe once under the answer caps and reports rows, bytes, latency,
empty/error and drift against frozen shapes; `confirm=True` probes are
skipped and `--budget` (seconds, default 60) bounds the battery.

- `--question NAME=QUESTION` supplies an argument a caged probe's trigger
  cannot carry (e.g. a store name).
- `--seed-golden` appends the routings the run **proved** to `golden.json`
  as `expect_probe` cases — never a value; values still need a receipt.
- `--save` writes `build_eval.json`; `--compare` keeps the baseline's OLD
  questions under test, so a trigger edit that breaks a client is caught,
  and exits 1 when a routable probe stops routing, an executed probe errors,
  a shape drifts, or a trap is answered. Shape drift is compared in the
  CLIENT envelope `neuralosd shapes` froze — a dict result is the one-row
  list the router returns — so `eval` and `shapes` cannot disagree.
- `--check-source` compares the `dataset_sha256` recorded in `instance.json`
  at build time with the source on disk now (and any `extra_sources` digests);
  exit 1 when a source changed or is missing.
- A probe result reporting `validation.parsed == 0` with failures, or
  validation coverage below 95%, is treated as an execution error (fail
  closed).
- `--suite regression|capability|security|stability|all` filters cases by
  suite tag (repeatable/comma-separated; untagged bank items are regression).
  `--suite security` runs the deterministic prompt-injection red-team battery.
- `--stability K` reports pass^k (all attempts passed) and pass@k for every
  routing question; unstable routing fails the report.
- Every report carries deterministic `graders` receipts and a `trajectories`
  check of `write_journal.jsonl` (plan/apply/undo legality + outcome verify).
  `--compare` fails on stability/security/trajectory/grader regressions too.

`neuralosd init` now runs the full build gate automatically: it writes
source-derived value oracles into `golden.json`, replays them, runs this
eval (execution + paraphrase), saves the `build_eval.json` baseline and
records `evals.status` in `instance.json` (`verified` / `unverified` /
`failed`). Value-level accuracy comes from `golden` oracle receipts and
`truth`; `eval` remains the routing/serving/regression gate. `doctor`
includes it as its `build` check.

### `redteam` — deterministic prompt-injection and trust battery

```sh
neuralosd redteam ./global-sales
neuralosd redteam ./global-sales --json
```

Runs synthetic, model-free adversarial cases: destructive/injected actions
must refuse, writes/confirm probes cannot execute on `ask` or a bad token,
policy hooks cannot be bypassed, secrets are masked in responses and the audit
ledger, argument cages reject injected values, untrusted result instructions
are data, and failed write outcome verification is journaled/queued. Exit 1 on
any failed case.

### `online` — production trace analysis and regression candidates

```sh
neuralosd online ./global-sales
neuralosd online ./global-sales --json
neuralosd online ./global-sales --export ./traces.jsonl
neuralosd online ./global-sales --apply-cases --json
```

Reads the audit ledger and write journal, builds an error-analysis taxonomy
(answers, refusals by reason, execution/validation errors, write states,
outcome-verification failures), reports findings and proposes regression
candidates. `--apply-cases` promotes only golden/trap candidates that re-prove
routing/refusal via `dry_run`; `--export` writes sanitised JSONL or OTLP JSON
spans (no raw questions/args/results, `--export-format otlp`). Error-level
findings exit 1.

### `golden` — run the golden question bank

```sh
neuralosd golden --dir ./global-sales
neuralosd golden --dir ./global-sales --question "total revenue" --expect-probe revenue_by_region
neuralosd golden --dir ./global-sales --question "…" --expect-refusal --value null
neuralosd golden --dir ./global-sales --record --question "new capability" --expect-probe p --suite capability
neuralosd golden --dir ./global-sales --receipts --audit --by ada --source "PR #123 review"
```

Every golden question must route to its probe and return the recorded value; `--expect-refusal` pins questions that must keep refusing (traps). `--record` adds new verified Q/A pairs; `--receipts` prints who verified what; `--audit` writes the receipt into the bank.

When the instance has frozen result shapes (`shapes.json`), every answer is
also compared against them: a removed key or changed type fails the case
(`SHAPE DRIFT`), an added key is reported as a note. `doctor` counts drift as
a failure too.

### `truth` — run the truth oracle

```sh
neuralosd truth --dir ./global-sales --audit ./global-sales/ask_audit.selftest.jsonl
```

Recomputes every probe's expected values from the source of truth — the oracle that makes "banks stay byte-identical" enforceable. Non-zero exit on any mismatch.

### `invariants` — run property checks

```sh
neuralosd invariants --dir ./global-sales
```

Property-based checks that must hold for every observation (non-negative totals, referential integrity, `lte_1` expectations for ratio metrics, …).

### `shapes` — observe and freeze each probe's result shape

```sh
neuralosd shapes ./global-sales --record
neuralosd shapes ./global-sales
neuralosd shapes ./global-sales --question 'revenue_by_period=revenue for q3 2026'
```

`--record` runs every read-only probe once and freezes its answer structure in
`shapes.json` — types and keys, never values, never row counts. Without
`--record` it re-observes and diffs against the freeze:

- **DRIFT** — a key disappeared or a type changed. The probe broke the shape
  its clients rely on; exit 1.
- **GROWN** — a key was added. Reported as a note, exit 0.

`confirm=True` probes are skipped, never run unconfirmed. A caged argument
the probe's own first trigger cannot supply is skipped and reported; pass
`--question name=question` to give it one. The frozen shape is also published
as the per-instance OpenAPI `results` schema. Nothing is cached or audited,
and the fingerprint holds no values.

Use it after a `build`/`reason` adds probes, before a release, or in CI to
catch a bridge change that silently reorganised a digest.

### `calibrate` — learn per-probe confidence gates

```sh
neuralosd calibrate --golden ./global-sales/golden.json --traps ./global-sales/traps.json
neuralosd calibrate --golden ./global-sales/golden.json --allow-no-traps
```

Fits the per-probe confidence thresholds from golden passes and trap refusals, so the gate admits answers and rejects near-misses at the right per-probe sensitivity.

### `lint` — trigger collision linter

```sh
neuralosd lint ./global-sales/needle_menu.json --top 10
```

Finds trigger phrases that would route to the wrong probe (collisions between menus/probes) before they become silent misroutes.

### `spec` — validate and export the probe format (nsp/1)

```sh
neuralosd spec validate ./global-sales --strict --json
neuralosd spec export ./global-sales --out probe_spec.json
neuralosd spec schema --out probe.schema.json
```

Checks a menu or instance against the portable `nsp/1` probe format — names,
triggers, argument cages, write governance and digests — and emits the
canonical JSON document, or prints the machine-readable JSON Schema. A
directory with `needle_menu.json` is validated without importing its bridge.
`--strict` makes warnings fail, so the command is a CI gate. The format itself
is documented in [Probe format](spec.md) and at
<https://drolu.github.io/neuralOS/probe-format/>.

### `openapi` — generate OpenAPI + MCP manifest

```sh
neuralosd openapi ./global-sales/needle_menu.json --agent global-sales
```

Emits an OpenAPI spec of the probe surface and an MCP manifest so any MCP client can call the instance's probes as typed tools.

### `diff` — profile schema-evolution diff

```sh
neuralosd diff ./old.csv ./new.csv --menu ./global-sales/needle_menu.json
```

Compares two profiles (columns, types, semantics) and reports what the instance's probes would notice.

### `slo` — refusal-rate SLO for one instance

```sh
neuralosd slo --instance-dir ./global-sales --window-hours 168 --max-refusal-rate 0.15
```

Computes the honest refusal-rate SLO over the audit log window; non-zero exit when over budget. Deliberately excludes **dated refusals** (records whose timestamp fell outside the question's time range) from the denominator — those are correct behaviour, not misses.

### `fleet` — multi-instance health dashboard

```sh
neuralosd fleet ~/neuralos-instances/finance ~/neuralos-instances/sales ~/neuralos-instances/syslog --max-refusal-rate 0.2
```

One table across many instance dirs: menu/probe counts, refusal SLOs, bank health, last-build age. Non-zero exit if any instance breaches its budget — CI-friendly.

### `badge` — golden-bank health badge + GitHub Actions snippet

```sh
neuralosd badge --instance-dir ./global-sales --actions-out .github/workflows/golden-badge.yml
```

Generates a shields-style JSON badge endpoint + the workflow snippet to keep it fresh on every push.

### `doctor` — health-check every integration

```sh
neuralosd doctor                          # host-level: engines, node, packages
neuralosd doctor --instance-dir ./global-sales --json
```

Checks each integration and says what to install when something is missing: `pi` (resolves the binary + pings it live), `pi_durable` (node + required npm packages + the packaged bridge), `browser`, `temporal`, `synapse`, `banks`. `--json` for machines.

### `nah` — optional nahGuard hooks and subprocess-boundary guard

```sh
neuralosd nah status
neuralosd nah status --json
neuralosd nah setup pi
neuralosd nah setup claude --fail-closed
neuralosd nah test "git push --force"
```

Integrates the optional local [nah](https://nahguard.ai) guard at three
places: Pi/autopilot builds, coding-agent runtimes that drive neuralosd, and
shell/subprocess-heavy features (process plugins, deploy backends,
browser/log connectors, sandbox adapters). `status` reports enablement, the
nah binary/version, the fail policy and whether Pi's nah extension is
installed. `setup RUNTIME` installs nah's runtime hook (default `pi`) and
prints its status. `test COMMAND` is a dry run through `nah test --json`
(exit 0 delegated, 1 blocked, 2 unavailable/malformed).

The guard is **off by default**. Set `NEURALOSD_NAH=1` to check neuralosd's
own subprocess boundaries, `NEURALOSD_NAH_FAIL_CLOSED=1` to block when nah
is missing/times out/malformed (default fail-open), and
`NEURALOSD_NAH_BIN` to override the binary. With the guard on and Pi's hook
installed, Pi builds load that extension instead of `--no-extensions`. See
[nahGuard integration](nah.md).

### `audit` — classify instance imports

```sh
neuralosd audit --instance-dir ./global-sales
neuralosd audit --root ~/neuralos-instances --json
```

For every import in every probe: **bundled** (safe), **host-only** (works only where the library exists — sidecar/sandbox), or **missing-everywhere** (will fail at ask time). Run it in CI before shipping an instance.

---

## Act & watch

### `actuate` — named, journaled, reversible action

```sh
neuralosd actuate --instance-dir ./security --action block_ip --target 10.0.0.42 \
  --reason "SSH brute force" --operator ada --dry-run
neuralosd actuate --instance-dir ./security --action block_ip --target 10.0.0.42 --apply
neuralosd actuate --instance-dir ./security --undo --undo-plan PLAN-8f3
```

The only sanctioned write path. Actions are a **closed list** (e.g. `block_ip`, `isolate_host`, `disable_user`); every run is **dry-run first** (`--plan` from a seen dry-run is required for `--apply`), journaled, and reversible (`--undo --undo-plan ID`). No arbitrary shell, ever.

### `writes` — inspect write plans and undo one applied target

```sh
neuralosd writes --instance-dir ./provisioning --list
neuralosd writes --instance-dir ./provisioning --show plan-8f3a1c02d4e5
neuralosd writes --instance-dir ./provisioning --undo plan-8f3a1c02d4e5 \
  --reason "wrong role requested"
neuralosd writes --instance-dir ./provisioning --exceptions
```

A probe declared `write=True` never executes on `ask`; `ask` mints a
deterministic plan and returns a pending confirmation. `--list` shows every
plan with its last state, `--undo` reverses **one** APPLIED target through the
probe's declared undo, and `--exceptions` lists the refused transitions
(freeze, daily cap, policy) queued for review. See [Write probes](writes.md).

### `watch` — stream sources into a bounded buffer; alert on rules

```sh
neuralosd watch --instance-dir ./syslog --source syslog:/var/log/auth.log \
  --rules rules.json --interval 5 --cap 5000
neuralosd watch --instance-dir ./syslog --rules rules.json --webhook https://ops.example/hook --once
```

Sources: `syslog:/path`, `journal` (repeatable). Rules match against the bounded ring buffer; alerts can fire **webhooks** (pipe them into an issue tracker and the loop closes itself). `--once` for one poll cycle (CI/cron friendly).

### `roles` — manage `acl.json` roles

```sh
neuralosd roles --instance-dir ./fin --op list
neuralosd roles --instance-dir ./fin --op set --role analyst --allow revenue_by_region,margin_by_quarter
neuralosd roles --instance-dir ./fin --op set --role analyst --row-filter 'region=in:EMEA'
neuralosd roles --instance-dir ./fin --op remove --role intern
```

Allow-list which probes a role may call and, optionally, apply row filters so `ask --role analyst` physically cannot see other regions' rows.

### `scrub` — sanitize cache + audit records already on disk

```sh
neuralosd scrub --instance-dir ./syslog
neuralosd scrub --instance-dir ./syslog --purge-cache
```

PII/secret hygiene after the fact: rewrites audit records against current scrubbing rules; `--purge-cache` drops the derived caches too.

---

## Mesh — Synapse integration

Most `mesh` subcommands accept `--gateway URL` (default: `$REACTORPRO_GATEWAY_URL` or `$NEURALOSD_SYNAPSE_URL` or `http://127.0.0.1:3000`) and `--timeout`. Gateways are pinned by identity/fingerprint (HMAC-SHA256 envelopes). Protocol version `1`.

```sh
# This edge answers mesh questions
neuralosd mesh serve --instance-dir ./global-sales --publish --heartbeat 30

# Find and call peers
neuralosd mesh discover --skill "revenue" --preflight
neuralosd mesh send --target finance-edge "total revenue by region"
neuralosd mesh delegate "q3 margin split by product line" --max-hops 2 --deadline-ms 60000

# Local router first, mesh when the local gate refuses
neuralosd mesh ask --instance-dir ./global-sales --delegate --preflight "…" 

# Durable async work + mailbox
neuralosd mesh task-create --target reporting-edge "build the nightly report"
neuralosd mesh task-status T-91 --refresh
neuralosd mesh task-retry T-91
neuralosd mesh mailbox --target finance-edge --skill report

# Trust + hygiene
neuralosd mesh trust                        # list the gateway's trust records
neuralosd mesh verify --file envelope.json
neuralosd mesh setup --token-path $HOME/.config/reactorpro/gateway.env   # credential + reachability check
neuralosd mesh health

# The gap loop, mesh-wide
neuralosd mesh register --instance-dir ./global-sales --publish --json
neuralosd mesh gossip-push --peers finance-edge --audit ./global-sales/ask_audit.jsonl   # publish my gap fingerprints
neuralosd mesh gossip-pull --inbox ./global-sales/gossip_inbox                            # collect peers' fingerprints
neuralosd mesh gaps --instance-dir ./global-sales           # cluster (mine + gossip) into proposals
neuralosd mesh preflight "…" --instance-dir ./global-sales  # would the gate answer? (no probe runs)
```

| Subcommand | One-line purpose |
|---|---|
| `serve` | Answer mesh questions for this instance (`--publish` to make it public) |
| `register` | Register the instance's capability menu on the gateway |
| `discover` | Find peers by skill/instance name (`--preflight` asks "would you answer this?") |
| `agents` | The peer directory (phonebook) with capabilities |
| `ask` | Local router first; `--delegate` forwards refusals to the best peer |
| `delegate` | Forward a question to the best peer, verified |
| `send` | Synchronous ask to one peer (dispatch/invoke) |
| `task-create/status/cancel/retry` | Durable async tasks on a peer — idempotent create, refreshable status, same-id retry |
| `mailbox` | Durable fire-and-forget message to a peer |
| `trust` | List the gateway's peer trust records (identities + fingerprints) |
| `verify` | Verify any signed envelope offline (stdin or `--file`) |
| `setup` | Check gateway token + reachability |
| `health` | Gateway liveness |
| `gossip-push` / `gossip-pull` | Share/collect gap fingerprints so peers learn what to build |
| `gaps` | Cluster refused questions (local + gossiped) into trigger proposals |
| `preflight` | Ask the gate "would you answer this?" without running a probe |

Trust classes (from `mesh trust` + gateway policy) keep strangers to **argument-types-only** envelopes; trusted peers get real args and durable tasks.

---

## Plasma — drive the EDR from neuralOSd

Plasma 1.24+ publishes its CLI as `plasma help --json`. neuralOSd consumes
that catalog: every generatable **read-only** command becomes a typed probe,
and plan-gated commands stay two-step. Full guide: [Plasma EDR](plasma.md).

```sh
neuralosd plasma catalog --read-only
neuralosd plasma init --root .plasma
neuralosd plasma init --out ./plasma-estate --root .plasma
neuralosd ask --instance-dir ./plasma-estate "is the estate healthy"
neuralosd plasma call health
neuralosd plasma plan "enforce run" --root .plasma
neuralosd plasma apply plp_0123456789ab --root .plasma
```

| Subcommand | Purpose |
|---|---|
| `catalog` | List Plasma commands, groups and safety classes |
| `init` | Scaffold an instance whose probes are the catalog's read-only commands |
| `probes` | Show the probes `init` would generate |
| `call` | Run one read-only command with validated `--param k=v` |
| `plan` | Dry-run a plan-gated command and record the plan |
| `apply` | Execute a recorded plan once (Plasma's `--apply --plan`) |
| `pending` | List containment decisions awaiting approval |
| `health` | Plasma health verdict |

---

## Plugins

Plugins add probes, sources, model providers, sandbox backends and audit
sinks without forking the core. Full guide: [Plugins](plugins.md).

```sh
neuralosd plugin new acme --kind probes --out ./acme
neuralosd plugin test ./acme
neuralosd plugin enable acme --instance-dir ./sales --path ./acme
neuralosd ask --instance-dir ./sales --model-provider ollama:llama3.1 "…"
neuralosd plugin lock --instance-dir ./sales
```

| Subcommand | Purpose |
|---|---|
| `list` | Enabled + installed plugins |
| `inspect` | Validate and print a manifest |
| `enable` / `disable` | Edit the instance's plugins.json |
| `test` | Load a plugin and report what it registered |
| `new` | Scaffold a probe pack or provider |
| `sources` / `providers` | List registered sources / model providers |
| `doctor` | Check every enabled plugin |
| `lock` | Pin versions and code digests |
| `install` | Verify integrity/signature, then install |

---

## Meta

### `docs` — read the bundled documentation

```sh
neuralosd docs usage
neuralosd docs reference
```

The same docs shipped inside the binary — readable on an air-gapped host with no internet.

### `version` — what is installed

```sh
neuralosd version
neuralosd version --json          # {"version": "...", "install": "pip|frozen"}
neuralosd --version               # same, one line
```

### `update` — check for, or apply, a newer release

```sh
neuralosd update --check          # current → latest; changes nothing
neuralosd update --check --json   # suitable for a scheduler
neuralosd update                  # asks, then applies
neuralosd update --yes            # non-interactive
neuralosd update --channel pre    # include pre-releases
```

There is **no silent background updater**. A deterministic, offline-first
runtime must not call the network on import or on every ask, so the check
runs only when you run it.

How the update is applied depends on how neuralosd was installed:

- **pip / uv / pipx / uv tool** — the running interpreter's package manager
  upgrades the package (`pip install --upgrade neuralosd==<latest>`,
  `pipx upgrade neuralosd`, or `uv tool upgrade neuralosd`). An editable
  development checkout is refused: use `git pull` instead. Restart
  long-running services after the update.
- **Standalone binary** (the release assets and the npm launcher's download)
  — the matching asset for this platform is downloaded from the GitHub
  release, its **sha256 digest from the release metadata is verified**, the
  previous binary is kept as `<name>.bak`, and the verified file is swapped
  in atomically. A digest-less asset is refused. On Windows a running
  executable cannot be replaced, so the verified file is written as
  `<name>.new` and the next step is printed.
- **npm launcher** (`npm i -g neuralosd`) — update the launcher with
  `npm install -g neuralosd@latest`; the binary it downloads follows.

A scheduler can run the check daily and only alert on a new version:

```sh
neuralosd update --check --json | grep -q '"update_available": true' && echo "update available"
```

### `help` — the full help catalogue

```sh
neuralosd help                    # every command, grouped, with a one-line purpose
neuralosd help ask                # the same page as `neuralosd ask --help`
neuralosd help mesh.serve         # nested commands too
neuralosd help --json             # machine-readable catalogue
```

Every command's `-h/--help` is written for someone who has never seen the
repository: a full description, the usage line, runnable examples, exit
codes, safety notes (does it mutate state?), and related commands. The JSON
catalogue additionally exposes every flag with its dest, default, choices
and required marker, so an orchestrating agent can discover the CLI without
parsing prose.

---

## Global patterns

**Tokens & env.** `serve --auth-token` → `Authorization: Bearer` on HTTP; mesh auth comes from `REACTORPRO_GATEWAY_TOKEN` or the `gateway.env` file (`REACTORPRO_GATEWAY_ENV`, default `~/.config/reactorpro/gateway.env`). pi builds read `NEURALOSD_PI_PROVIDER` / `NEURALOSD_PI_MODEL` (flags override).

**Scripting.** Every command prints stable, parseable output and most offer a `--json` form; verification commands exit non-zero on failure so `set -e` pipelines just work:

```sh
neuralosd golden --dir ./global-sales && neuralosd slo --instance-dir ./global-sales || echo "bank or SLO regressed"
```

**The loop.** `ask` refusals → `gaps` clusters → `build` authors → `golden`/`truth` verify → the instance gets better without anyone guessing. That loop is the product.


---

## Agent loops & validation (3.11.41)

### `validate` — validate a question or probe call without executing

```sh
neuralosd validate --instance-dir ./sales "total revenue by region"
neuralosd validate --instance-dir ./sales --probe rows_by_region --args '{"region":"west"}'
```

Returns `valid`, `errors`, `missing_args`, `requires_approval`, refusal hints
(`retryable`, `hint`, `next_actions`), and `would_run`. Exit `0` valid, `2`
invalid/refused, no probe executes and nothing is audited or cached.

### `ask` response shaping

`--detail auto|compact|full`, `--fields a,b`, `--limit N`, `--cursor C`,
`--explain-cost` project/paginate result payloads and add explicit
`truncated: {why, next_cursor, total}` and cost metadata. `--detail compact`
keeps core envelope keys only.

### `agent` — durable plan → run → approve → observe

| Subcommand | Purpose |
|---|---|
| `agent plan` | create/validate/approve a plan (`--spec`, `--goal`, `--steps`, `--budget`, `--approve`, `--by`, or `--plan-id` to show) |
| `agent plans` | list stored plans |
| `agent run` | start a run from `--plan-id` or an inline spec; `--capabilities read,write`, `--idempotency-key`, `--wait` |
| `agent status` | inspect timeline, steps, usage, approvals |
| `agent events` | list lifecycle events (`--after N`) |
| `agent wait` | long-poll until terminal or `--timeout-ms` |
| `agent cancel` | cancel a run with `--run-token` |
| `agent resume` | resume a cancelled/failed run with `--run-token` (`--wait`) |
| `agent approvals` | list persisted approvals (`--status pending`) |
| `agent decide` | approve (`--approve`) or reject (`--reject`) a token (`--wait`) |
| `agent tools` | task-scoped tool bundle (`--names A,B`, `--detail compact|full`) |
| `agent explain` | explain a run/plan/approval/audit id (`--id`) |

Write/confirm plans must be approved before running and require explicit
`write` capability; write steps pause for a separate approval token. Budgets,
duplicate/stagnation guards, parallel read fan-out, undo templates, run
tokens, SSE/NDJSON events and sanitized trace export are covered in
[Agent Loops](agent-loops.md).

### `missions` — agent-loop mission evals

```sh
neuralosd missions --instance-dir ./sales
neuralosd missions --instance-dir ./sales --include-write
neuralosd missions --instance-dir ./sales --scenario ./missions.json
```

Runs read/tool-choice, refusal-recovery, duplicate-guard and optional
write-plan→approve→apply→undo / custom cancellation-resume missions, printing
loop-length, tool-choice accuracy, refusal recovery and mutation metrics.
Exit `0` when every executed mission passes.


---

## Freshness and fleet health commands (3.11.42)

- `neuralosd instances [--health] [--json]` — every row now includes
  `name`, `path`, `menu_version`, `probes`/`probe_count`, `health`
  (`fresh`/`stale`/`unknown`), `data_as_of`, `freshness` and
  `last_checked_at` derived from cache/audit evidence; `--health` loads each
  instance for live menu_version/probe count.
- `neuralosd ask --explain` — refusal output includes near-miss
  `suggestions` (never args/values).
- `neuralosd ask` / `serve` — envelopes add `data_as_of`, `freshness`,
  `verification.freshness_gate`, `summary`/`headline`, UTC `Z` timestamps
  (`ts_utc`, `checked_utc`, `checked_at`, `cached_at`), `warnings` for naive
  timestamps, `timeout` and `audit: {seq, hash}`.
- `neuralosd shapes` — reports `warnings` for naive timestamp strings in
  probe results (e.g. `YYYY-MM-DD HH:MM:SS` with no offset/Z); reserved
  `_freshness`/`_summary` keys are stripped before fingerprinting.
- `@probe(..., freshness=..., cache_ttl_s=..., timeout_s=...)` — new probe
  SDK declarations documented in `docs/freshness.md`; helpers `iso8601`,
  `freshness_from_days`, `freshness_from_timestamp`, `require_fresh_day`,
  `assert_day_is_today` are exported from `neuralosd`.


---

## Cache correctness, refresh, timeouts, timestamps and stale policy (3.11.43)

- `neuralosd ask --refresh` (alias `--no-cache`) bypasses the ask and
  probe-result caches, re-runs the probe and updates the cache.
- `neuralosd ask --refuse-stale` (or `NEURALOSD_REFUSE_STALE=1`,
  `router.json {"refuse_stale": true}`, or `serve --refuse-stale`) refuses
  stale answers with `refusal_reason: "stale_data"`, exit `2` (HTTP `422`),
  preserving `freshness` and `data_as_of`. Default off is unchanged.
- Cache entries now carry `code_hash`, `host` and `instance_path_hash`;
  editing an instance's `.py` source invalidates cached answers even when
  `menu_version` is unchanged, and a cache copied from another host/path is
  ignored. Cached answers whose re-evaluated freshness is `stale` are
  refreshed automatically (`cache_when_stale=refresh`; use `serve` via
  `NEURALOSD_CACHE_WHEN_STALE=serve` to return the stale answer marked stale).
- `neuralosd golden --max-seconds S --case-timeout S` — overall and per-case
  timeout caps; timed-out cases print a `TIMEOUT` line, later cases continue,
  and the command exits `1`.
- `neuralosd eval --max-seconds S --case-timeout S` — caps `--execute`
  overall and per probe; timeouts appear as `execute: "timeout"` and
  `summary.timeouts`, failing the report.
- `neuralosd shapes --case-timeout S` — probes run under the timeout
  contract; timed-out probes are reported with status `timeout` and exit `1`.
- `neuralosd lint` on an instance directory/probe file reports source-level
  naive timestamp formatting (`naive_timestamp` findings with file path/line;
  `.strftime`/f-strings without `%z`/`%Z` and naive timestamp literals) and
  exits `1`. Use `normalize_timestamps(value, tz=...)` (explicit timezone
  required) for DB-helper values such as `fetched_utc`/`db_now`; see
  `examples/probes/db_time.py`.
- `@probe(..., freshness={"kind": "day", "timezone": "...", "grace_s": 1800})`
  or `require_fresh_day(..., grace_s=1800)` keeps yesterday's bucket fresh
  until local midnight + `grace_s`; envelopes expose `freshness.grace_s` and
  `grace_until`. `Router(clock=...)` provides an injectable aware clock.


---

## Plugin API v2, enterprise controls and REST CLI (3.11.45)

- `neuralosd plugin new NAME --kind KIND` scaffolds any v2 kind (probes,
  model_provider, source, backend, audit_sink, policy_hook, transformer,
  validator, retriever, auth_provider, secret_provider, cache_store,
  state_store, notifier, approval_channel, exporter, tenant_resolver,
  widget, adapter, policy_engine, sandbox_runtime).
- `neuralosd plugin conformance PLUGIN_DIR [--json]` checks declared kinds
  registered capabilities, probe namespacing, middleware stages and prints
  the capability inventory; `plugin test` is the human-readable form.
- `neuralosd plugin verify --instance-dir DIR [--json]` checks manifests,
  lockfile v2, signatures, config schemas and dependencies.
- `neuralosd plugin sbom --instance-dir DIR` emits a CycloneDX-style SBOM.
- `neuralosd plugin reload|quarantine|unquarantine` manage lifecycle and the
  kill switch; `plugin lock` now writes `neuralosd.plugins.lock/2` with
  per-file hashes, kinds, runtime, permissions and dependency edges.
- `neuralosd compliance --instance-dir DIR [--json] [--legal-hold on|off
  --reason ... --by ...]` prints the compliance evidence pack (plugins,
  SBOM summary, ask/API audit chain verification, archives, refusal stats,
  legal hold) and exits 1 on findings.
- `neuralosd serve --rate-limit N --rate-window S` enforces per-key/tenant
  rate limits; plugin auth/tenant providers and SSO proxy headers extend
  authentication.
