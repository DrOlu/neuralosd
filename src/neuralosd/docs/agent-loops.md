# Agent loops — token-efficient, durable, guarded orchestration

neuralOSd is optimised for agents and agentic loops, not only for one-shot
questions. This page covers the loop-native contract, durable run state,
goal → plan → act orchestration, guardrails, observability, mission evals,
multi-instance discovery and response shaping.

Everything here is deterministic-first: probes still come from a closed menu,
refusals are first-class (never guesses), writes stay behind approval gates,
and no new tool bypasses the router's policy/audit/masking pipeline.

---

## 1. Loop-native tool contract

### Actionable refusals

A refusal (`422` on the HTTP API, exit `2` for `ask`/`validate`, or a refused
loop step) carries the existing `refusal_reason` plus a `refusal` object:

| Field | Meaning |
|---|---|
| `code` | stable refusal reason (`no_probe_matches`, `args_not_extractable`, `below_floor`, …) |
| `retryable` | whether a retry with better input can succeed |
| `hint` | one-line human/agent guidance |
| `next_actions` | ordered tool/action names, e.g. `["search", "catalog", "rephrase"]` |
| `suggested_action` | the primary next action |
| `candidates` | retrieved probe candidates with scores |
| `missing_args` | required arguments the question/probe call did not supply (`name`, `type`, `description`) |
| `partial_args` | arguments that were extractable |
| `probe_hint` | the probe whose arguments are missing |
| `retry_after_ms` | suggested wait when applicable |

http
```bash
curl -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"question":"rows by region"}' \
  http://127.0.0.1:9998/v1/instances/sales/ask
# 422 -> {"refusal_reason":"args_not_extractable",
#         "refusal":{"retryable":true,"missing_args":[{"name":"region",…}],
#                    "next_actions":["describe","retry_with_argument"], …}}
```

### Validate and dry-run without executing

- `POST /v1/instances/{instance}/validate`
- `neuralosd validate --instance-dir DIR [--probe NAME --args JSON] [QUESTION]`
- MCP tools `validate` and `dry_run` (`explain` also accepts `question` or an `id`)

`validate` accepts either `{"question": "..."}` (routing dry-run) or
`{"probe": "...", "args": {...}}` (strict argument validation). It returns
`valid`, `errors`, `missing_args`, `requires_approval`, `write`/`confirm`,
`would_answer`/`would_run`, and the refusal contract, without executing a
probe, auditing or caching. Invalid input exits `2` in the CLI.

### Compact tool profiles

`GET /v1/instances/{instance}/menu?detail=compact` (or MCP `describe` with
`detail:"compact"`, or `compact_menu()`) returns token-efficient probes:
short descriptions (≤160 chars), the first 3 triggers, required arguments only
(with enum/pattern/bounds), and `write`/`confirm`/`profile` flags. Use
`detail=full` when complete descriptions and optional arguments are needed.

### Token-efficient envelopes

Add response shaping to `ask` over HTTP (body/`options`/query), MCP (`ask`),
or CLI (`neuralosd ask`):

- `detail=auto|compact|full` — `compact` keeps core keys only;
- `fields=a,b` — project result objects/rows;
- `limit=N` — cap list rows;
- `cursor=C` — paginate from a previous `truncated.next_cursor`;
- `explain_cost=true` — add `cost` metadata (`latency_ms`, `rows`,
  `result_bytes`, `cached`, `mode`, `probe`).

Truncation is explicit: `truncated: {"why":"row_limit","next_cursor":"…","total":N}`.
Invalid shaping options return `400 invalid_request`, never silently coerce.

---

## 2. Durable run state

`AgentLoopStore` keeps state in `<instance_dir>/.agentic/agentloops.sqlite`
(mode `0600`, WAL, serialized writes, bounded TTL cleanup). Tables cover:

- idempotency records (`idem`), plans (`plans`), runs (`runs`), step timeline
  (`steps`), ordered events (`events`), checkpoints (`checkpoints`),
  approvals (`approvals`), and hashed run capability tokens (`run_tokens`).

Runs move through `queued` → `running` → `waiting_approval` → `done` / `failed`
/ `cancelled` with structured `stop_reason` (`completed`, `budget_steps`,
`budget_calls`, `budget_wall_time`, `budget_cost`, `duplicate_call`,
`stagnation`, `circuit_breaker`, `step_failed`, `approval_rejected`,
`cancelled`, `invalid_plan`). Checkpoints durably record context, usage,
seen-call counts, digests and failure counts, so `resume` skips completed
steps, retries failed ones and never repeats a write.

- `POST /v1/instances/{instance}/agent/runs` / `GET .../runs` starts/lists runs.
- `GET .../runs/{run_id}` returns timeline, steps, usage, approvals.
- `GET .../runs/{run_id}/events?format=json|ndjson|sse&after=N` streams events.
- `GET .../runs/{run_id}/wait?timeout_ms=N` long-polls until terminal (max 60s).
- `POST .../runs/{run_id}/cancel` and `/resume` require the run's
  `X-Run-Token` (or body `run_token`).
- `Idempotency-Key` (HTTP header or body `idempotency_key`) replays the first
  start instead of creating a second run; API `/ask` idempotency uses the same
  durable store.
- Approvals (`GET .../agent/approvals?status=pending`,
  `GET/POST .../approvals/{token}/decide`) persist across restart; optional
  `callback_url` receives a webhook on decision; expiry is enforced.

Every run returns a scoped capability token (`run_token`) whose scope is
read-only by default; starting a plan that needs write/undo requires explicit
`capabilities: ["read","write"]`.

---

## 3. Goal → plan → act

```
POST /v1/instances/{instance}/agent/plan        # create + validate
GET  /v1/instances/{instance}/agent/plans       # list
GET  /v1/instances/{instance}/agent/plans/{id}
POST /v1/instances/{instance}/agent/plans/{id}/edit
POST /v1/instances/{instance}/agent/plans/{id}/approve
POST /v1/instances/{instance}/agent/plans/{id}/run
```

A spec is `{goal, steps, budget, on_failure, capabilities, tools,
callback_url?, approval_ttl?}`. `callback_url` (optional http(s) URL without
embedded credentials) receives an async webhook on approval decision;
`approval_ttl` (1–86400 seconds, default 300) bounds pending approvals. A plan without
steps uses the `goal` as a single `ask` step. Step kinds:

| Kind | Shape | Behaviour |
|---|---|---|
| `ask` | `{kind:"ask", question, retry?}` | routes through the closed menu; dry-run preview at plan time; refusal becomes an actionable `refused` step |
| `probe` | `{kind:"probe", probe, args, retry?}` | read probe with strict args/policy validation; write probes rejected here |
| `write` | `{kind:"write", probe, args, apply?}` | plans through the write journal; `apply:true` always pauses for approval |
| `undo` | `{kind:"undo", probe, undo:"plan_id or {{step_N.plan_id}}"}` | reverses one applied plan through the probe's declared undo |
| `parallel` | `{kind:"parallel", parallel:[read steps]}` | independent READ fan-out in threads; write/confirm/undo/nested parallel rejected |

Steps may set `depends_on: [earlier_index]`; `{{step_0.field}}` templates
resolve values from earlier step results (for writes/undos the step context
keeps `plan_id`, `target`, `result`). Plans include:

- `risks` (e.g. `approval_required`, `ask_refusal`),
- `missing_inputs` (required probe arguments not supplied),
- `estimate` (`steps`, `tool_calls`, heuristic `latency_ms`),
- `capabilities`, `requires_approval`, `valid`, `errors`, `plan_id`
  (`lp_<sha16>`, deterministic for the normalized spec).

Plans containing write/confirm steps (or write capabilities) are stored as
`proposed`; running them before approval returns `409 plan_not_approved`.
`edit` creates a new plan id and marks the old plan `edited`. Approved plans
record `approved_by` / `approved_at`.

A plan may declare `"tools": ["probe_a", "probe_b"]` to pin a task-scoped
tool bundle: explicit steps outside the bundle are rejected at validation and
an `ask` routing outside the bundle becomes a refused step
(`tool_not_in_bundle`). `GET .../agent/tools?names=a,b&detail=compact` (or
`neuralosd agent tools --names a,b`) builds such a bundle for a task.

`neuralosd agent` exposes the same surface: `plan`, `plans`, `run`, `tools`,
`status`, `events`, `wait`, `cancel`, `resume`, `approvals`, `decide`,
`explain`.

---

## 4. Guardrails and budgets

Defaults (`DEFAULT_BUDGET`) are overridable per plan or run via `budget`:

| Key | Default | Effect |
|---|---|---|
| `max_steps` | 12 | stop `budget_steps` before exceeding executed steps |
| `max_tool_calls` | 20 | stop `budget_calls` |
| `max_wall_ms` | 60000 | stop `budget_wall_time` |
| `max_cost` | 100.0 | heuristic step-cost budget; stop `budget_cost` |
| `max_duplicates` | 2 | repeated identical call → `duplicate_call` |
| `max_failures` | 3 | consecutive failed/refused steps → `circuit_breaker` |
| `stagnation_repeats` | 3 | identical result digests in a row → `stagnation` |

`on_failure` is `stop` (default) or `continue` (subject to the circuit
breaker). Runs are compared under a lock and persisted, so resumed runs keep
their seen counts/digests. Duplicate and budget stops are recorded as failed
steps or structured `stop_reason` values — never silent truncation.

Policy hooks and capability checks still run on every probe/write; a policy
denial is recorded with `code: "policy_denied"` and the hook's `rule_id`.
Approvals
are single-use, expiry-aware and masked in responses (`public_approval` hides
PII args). Read-only API mode (`serve --read-only`) continues to refuse
mutating routes.

---

## 5. Agent-readable observability

- **Timeline**: each step records `kind`, `name`, `status`, masked
  `input`/`output`, `error`, timestamps, `attempt`, `digest`.
- **Events**: `run_created`, `run_started`, `approval_requested`,
  `step_finished`, `run_resumed`, `run_done`/`run_failed`/`run_cancelled`;
  available as JSON, NDJSON or SSE (`?format=ndjson|sse&after=N`).
- **Explain**: `GET /v1/instances/{instance}/agent/explain/{ident}` or
  `neuralosd agent explain --id ID` explains `run_*`, `lp_*`, `ap_*` and
  audit/ask/request id records, adding the refusal contract and `next_actions`.
- **Sanitized trace export**:
  `GET /v1/instances/{instance}/agent/trace?run_id=…&limit=…` merges durable
  run timelines/events with MCP ask traces, recursively masks
  tokens/secrets/PII (`sanitized: true`) and never includes `run_token` or
  approval tokens in the export.

---

## 6. Agent mission evals

`neuralosd missions --instance-dir DIR [--scenario FILE] [--include-write]`
(or `neuralosd.missions.run_missions`) runs multi-step loop scenarios:

- `read_tool_choice` — reads golden questions, checks expected probe choices;
- `refusal_recovery` — an unanswerable step must return a retryable refusal
  with `next_actions`, then a valid step completes;
- `duplicate_guard` — repeated identical calls stop with `duplicate_call`;
- `write_plan_approve_undo` (only with `--include-write`) — plan → approve
  plan → approval queue → apply → undo, verifying the unapproved-plan refusal;
- custom scenarios (JSON) for deterministic `cancel_resume` with slow probes,
  rejection paths, or arbitrary step specs.

Output includes `ok`, pass/fail/skipped counts, `pass_rate`, loop-length
metrics (`avg_loop_length`, `max_loop_length`, `avg_tool_calls`),
`tool_choice_accuracy`, `refusals`, `refusal_recovery_rate`,
`duplicates_prevented`, `approvals`, `write_applied`, `undo_undone`,
`cancellations`, `resumes`, duration and per-scenario checks/metrics.
Exit code `0` when all executed missions pass, `1` otherwise.

---

## 7. Unified multi-instance discovery and call surface

`neuralosd serve --instances-dir DIR` (multi mode) now exposes:

- `GET /capabilities?q=&detail=compact|full&limit=&instance=` — cross-instance
  capability catalog/search across every instance; each entry includes
  `instance` and `role` provenance, plus `score` when `q` is given.
- `GET /{instance}/capabilities` — the same catalog for one instance.
- `POST /ask` with `{"question": "...", "instance": "name"}` — routes to one
  instance and adds `provenance` (`instance`, `role`, `surface`, `probe`,
  `menu_version`). Without `instance`, it fans out to all instances and
  returns `answers` (per-instance envelope/refusal/pending) plus `provenance`,
  `answered` count and deterministic `selected` (highest confidence, then
  name). Refusals preserve status (`422`) and include the refusal contract.
- `POST /validate` — validates a question or probe across all instances, or
  for one with `instance`.

`X-NeuralOS-Role` is resolved per instance via the instance's `acl.json`
(unknown role → `403`), preserving per-instance RBAC and role-scoped menus;
the global auth token (Bearer / `X-API-Token`) still guards every route.
Shaping flags work on both single-instance and fan-out calls.

MCP adds `validate`, `dry_run`, `agent_plan`, `agent_run`, extends `explain`
with `id`, adds `describe detail:"compact"`, and lets `ask` carry shaping
options (`detail`, `fields`, `limit`, `cursor`, `explain_cost`). Loop errors
are returned as structured tool results with `code`/details.

---

## 8. Quick examples

```bash
# validate without executing
neuralosd validate --instance-dir ./sales --probe rows_by_region --args '{}'

# compact menu + shaped ask
curl -H "Authorization: Bearer $KEY" \
  'http://127.0.0.1:9998/v1/instances/sales/menu?detail=compact'
neuralosd ask --instance-dir ./sales --detail compact --fields total \
  --limit 5 --explain-cost "total revenue"

# durable plan -> approve -> run (read)
neuralosd agent plan --instance-dir ./sales --goal "total revenue by region"
neuralosd agent run --instance-dir ./sales --plan-id lp_… --wait

# write plan: approve the plan, then the run pauses for approval
neuralosd agent plan --instance-dir ./sales --spec @write-plan.json --approve --by reviewer
neuralosd agent run --instance-dir ./sales --plan-id lp_… \
  --capabilities read,write
neuralosd agent approvals --instance-dir ./sales --status pending
neuralosd agent decide --instance-dir ./sales --token ap_… --approve --wait

# mission evals
neuralosd missions --instance-dir ./sales
```

Security notes: the run token is a bearer credential for cancel/resume only;
plan approval and approval decisions are admin-gated over MCP and mutating in
the HTTP API; the SQLite store and trace export redact secrets/tokens/PII;
approval tokens are single-use/expiring; write/undo paths always go through
the existing write journal, change freeze, daily caps and policy hooks.
