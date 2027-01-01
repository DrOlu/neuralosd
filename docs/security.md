# Security model

What neuralosd trusts, what it verifies, and where the boundary is.

## Trust boundaries

- **The instance directory is code.** `probes.py` and `bridge.py` are
  imported and executed with the process's privileges. Treat an instance
  directory as trusted input; do not point it at a directory an untrusted
  party can write.
- **`neuralosd build` runs model-authored code.** The verified builder
  checks banks, reload and restore, but it does not sandbox the probe it
  writes. It requires `"admin": true` once an `agents` block exists; do not
  expose it to an untrusted agent.
- **MCP stdio is local.** The host process chooses the `agent_id` it passes.
  The process boundary is the trust boundary.
- **HTTP is the multi-tenant boundary.** Identity, role, PII and budget are
  enforced there (see below).

## Plugins

Plugins are code and run with the runtime's privileges unless you choose the
out-of-process runtime.

- **Enable only what you reviewed.** `plugins.json` is per instance; an
  optional `allow` list refuses anything not named.
- **Pin code.** `plugins.lock` records a sha256 tree digest; a changed plugin
  is refused. `plugin install` verifies `integrity` and an optional detached
  OpenSSL signature before replacing files.
- **Out-of-process is lighter trust, not a VM.** It gets a scrubbed
  environment, a timeout and a line cap; use a sandbox backend for hostile
  code.
- **The gate stays sovereign.** A provider may only select a probe already in
  the menu and valid arguments; a policy hook may add a refusal, never remove
  one; a plugin cannot alter the envelope or the audit chain.
- **Secrets**: manifests and `plugins.json` carry references, never secret
  values. A provider's API key comes from the environment.

## Binding and transport

- `neuralosd serve` and `neuralosd serve-multi` bind `127.0.0.1` by default.
- A non-loopback bind is **refused** unless a credential is configured (a
  global token or at least one per-agent token). There is no silent wide
  bind.
- TLS is optional: `serve --tls-cert cert.pem --tls-key key.pem` wraps the
  listener. Terminating TLS at a reverse proxy remains valid; either way the
  bearer token must not cross an untrusted leg.
- Bodies are capped at 1 MB (413), live request threads are capped (503 on
  overflow), and a stalled socket times out after 30 s.

## Credentials and identity

**Operator token.** `--auth-token` or `$NEURALOSD_API_TOKEN`. It is a shared
operator credential: it may act as any agent and select any role. Use it for
a trusted proxy or an operator console, not as a per-user identity.

**Per-agent tokens.** In `acl.json`:

```json
{
  "agents": {
    "alice": {
      "token_sha256": "<sha256 of the token, 64 hex chars>",
      "role": "analyst",
      "pii": false,
      "admin": false,
      "budget": {"calls": 60, "window": 3600}
    }
  }
}
```

Generate the digest (the secret itself is never stored):

```bash
python3 -c "import hashlib; print(hashlib.sha256(b'alice-secret').hexdigest())"
```

With per-agent tokens:

- The token **binds** the identity. A request that presents Alice's token
  and claims `X-Agent-Id: bob` gets `403 agent_mismatch`.
- The role comes from the agent's ACL entry; `X-NeuralOS-Role` cannot
  escalate it.
- The `agents` block is an allow-list: an unlisted agent is denied.
- An agent sees only **its own** `/audit` rows and `/runs/{id}`; the
  operator token sees all.
- `pii: false` lets that agent read fields the instance normally masks.
  Audit and cache storage are always masked, whatever the response policy.
- `budget` is a sliding window of asks per agent.
- `admin: true` is required for `build`, `shadow`, `mothball` and
  `delegate` (MCP tools) once an `agents` block exists.

If **no** `agents` block exists, the instance keeps the trusted-operator
default: any authenticated caller may claim an agent id, admin is on, and
role selection is trusted. That is the laptop/single-operator mode. A
commercial multi-agent deployment must configure `agents`.

The first-class HTTP API (`neuralosd serve`) uses API keys
(`--api-key`/`--api-key-file`, default lab key `neuralosd`); a non-loopback
bind is refused while the default key is in use. Its audit rows store the
key-id (a SHA-256 prefix) and a SHA-256 of the question — never the key and
never the raw question — in a hash-chained ledger. `--read-only` refuses
every mutation.

## Data protection

- PII is masked in responses by default (key-name hints plus value shapes:
  email, phone, SSN, IBAN, card/account numbers, credentials).
- The audit ledger and the ask cache are masked at write time regardless of
  the response policy.
- Audit rows carry `agent_id`, `session_id`, `run_id` and `source`. Treat
  the ledger as sensitive.
- Session memory and run traces live under `.agentic/` in the instance
  directory, are bounded, and are keyed by sanitised, hash-suffixed ids.

## Human-in-the-loop

A probe declared `confirm=True` does not execute. `ask` returns
`mode: pending_confirmation` with a single-use token (TTL 300 s); the
probe runs only through `POST /v1/confirm/{token}` (or the MCP `confirm`
tool). `invalid`, `expired` and `already_used` are distinct.

## Multi-instance serving

`serve --instances-dir` is an estate surface. It refuses to start without
`--api-key`/`--auth-token` (or `$NEURALOSD_SERVE_API_KEY`); `--no-auth` is the
explicit loopback-only escape hatch. Every route except liveness/readiness
requires the token, and `X-NeuralOS-Role` resolves through the same role-scoped
instance the single-instance service uses (unknown role → 403). Pending
confirmations are completed through the authenticated
`POST /{name}/confirm/{token}` route (single-use, in-memory). A single shared
token does not carry per-agent budgets; use per-instance `serve` when agents need
their own ACL entries.

## Write probes

A probe declared `write=True` changes a system. It is a **refusal-first**
capability, and the runtime enforces the boundary:

- `ask` never executes it. The router mints a deterministic plan
  (`write_journal.jsonl`) and returns a pending confirmation carrying the
  plan id.
- Apply is one-shot per plan, inside a daily cap
  (`NEURALOSD_MAX_WRITES_PER_DAY`, default 25), and refuses in code when a
  change freeze is on (`write_freeze` file or `NEURALOSD_WRITE_FREEZE`).
- A refusal is queued to `write_exceptions.jsonl` with its reason; it is
  never retried automatically.
- `undo` reverses **one** applied target through the probe's declared
  `undo=` callable. A write without one is journaled but reported as not
  reversible; a write that records no `_target` cannot be undone.
- The per-probe HTTP endpoint `/probes/{name}` refuses a write probe, and
  `eval --execute` and `shapes --record` skip it. There is no path that
  fires a write without a confirmation.
- The journal stores masked arguments and a masked result, never the raw
  payload. The raw arguments stay in the in-memory pending confirmation.
- The journal lock is per process; two server processes sharing an instance
  directory are not serialised by it. Run one writer per instance directory,
  or add a shared store, before scaling out.
- Undo is allowed during a change freeze (remediation is not a new change);
  planning and applying are refused.
- A connector is trusted code, like a plugin: it runs with the runtime's
  privileges. The registry is closed (only registered connectors), the vendor maps
  are endpoint declarations (not vendor SDKs), and every SQL value is bound.
- A role's `data_identity` is resolved through the vault at ask time and is never
  written to the menu, the ledger or a prompt. A target `rate`/`burst` is a local
  token bucket, not a guarantee about the target's own limits.
- `metrics` exposes counts and latency, never questions, arguments or results.
  `audit --export` writes the same masked rows the ledger stores.

## Denial-of-service bounds

- HTTP: 1 MB body, 64 concurrent requests, 30 s socket timeout, bounded
  audit query, bounded identity strings.
- Agent state: bounded session rows, trace events per run, idempotency
  entries, run records, budget maps and cached instance counts.
- The router's row cap (200) and byte ceiling (1 MiB) bound probe output on
  every surface; rows are sliced before masking, and a trimmed answer says so
  in `truncated`. A per-request PII policy disables the shared probe-result
  cache, so a payload masked for one caller is never served to another.

## Optional nahGuard boundary guard

neuralosd can optionally call [nah](https://nahguard.ai) — a local,
deterministic guard for command-shaped actions — before selected subprocess
boundaries. It is **off by default**, is not a core dependency, and does not
replace any neuralosd control.

- Install nah's own runtime hook for the coding agent using it
  (`neuralosd nah setup pi`, `setup claude`, `setup codex`, ...).
- Set `NEURALOSD_NAH=1` to boundary-check Pi/Pi Durable launches, process
  plugins, browser/log CLI connectors, deploy backends and sandbox adapters.
- `NEURALOSD_NAH_FAIL_CLOSED=1` blocks when nah is missing, times out or
  returns malformed output; the default is fail-open.
- The adapter sends only the command/code payload to the local binary —
  never environment variables — stores no decision log, and reports only
  metadata (verdict, reason, rules, boundary). A blocked CLI call exits `1`
  without a traceback.

nah is not a sandbox and cannot inspect arbitrary Python inside a read probe.
See [nahGuard integration](nah.md) for boundaries, the Python helper
(`neuralosd.nah.run_guarded`) and limitations.

## Known limits

- Budgets, idempotency, async runs and HITL tokens are **in-memory and per
  process**. Behind multiple workers or replicas they are not shared; use
  sticky sessions or a shared store before scaling out.
- No built-in TLS, authentication proxy, or network rate limit.
- MCP stdio has no authentication; the local process is the boundary.
- `build` executes model-authored Python with host privileges.
- Delegation sends the question to a mesh peer (admin-gated).
- The scheduler runs due jobs synchronously on one thread; there is no
  cross-process overlap protection.

## Reporting

For a suspected vulnerability, contact the maintainers privately rather
than opening a public issue with a reproduction.


## Security evals and red-teaming

`neuralosd redteam DIR` (also `neuralosd eval DIR --suite security`) runs a
deterministic, model-free prompt-injection and runtime-trust battery against
synthetic menus: injected/destructive action refusal, write/confirm gating,
policy-hook enforcement, secret masking in responses and the audit ledger,
argument-cage rejection of injected values, untrusted result payloads, and
journaled outcome-verification failures. The `init` build gate runs it too.
Production traces can be analyzed offline with `neuralosd online DIR`; exported
traces (`--export`, JSONL/OTLP) are sanitised (hashed questions, no args or
result payloads) and optional.


## Agent loops and durable state (3.11.41)

- **Read-only by default.** New runs receive a scoped capability token with
  `read` scope; plans containing `write`/`undo` require explicit
  `capabilities: ["read","write"]` and an approved plan. Write/confirm steps
  still pause on a single-use, expiring approval token; approvals are
  persisted and mask PII in API responses.
- **Approval boundaries.** Over MCP, plan editing/approval and approval
  decisions require admin policy; over HTTP, mutating agent routes are
  refused in `--read-only` mode and mutations are audited.
- **Run tokens.** `/cancel` and `/resume` require the per-run token
  (`X-Run-Token` or `run_token`); tokens are stored hashed (SHA-256) in the
  SQLite store and compared in constant time. Tokens are never included in
  trace exports or run listings.
- **Durable store.** `<instance_dir>/.agentic/agentloops.sqlite` is created
  with mode `0600`, WAL mode and serialized writes; inputs/outputs are masked
  (`_mask`) and capped before persistence.
- **Trace sanitization.** `/agent/trace` recursively redacts token, password,
  API-key, authorization and secret keys, masks PII fields, and is explicitly
  marked `sanitized: true` for safe export.
- **Guardrail exhaustion is fail-closed.** Budget, duplicate, stagnation and
  circuit-breaker stops terminate the run with a structured `stop_reason` and
  failure record; they never continue executing probes. Policy hooks,
  argument validation, change freezes and daily write caps remain enforced on
  the execution path.
- **Multi-instance boundary.** `/capabilities`, `/ask` and `/validate` on the
  multi-instance server keep the server auth token and resolve
  `X-NeuralOS-Role` per instance; unknown roles are `403` and role-scoped
  menus/row filters are preserved.


## Freshness, timestamps and audit linkage (3.11.42)

- **Honest freshness, never fabricated:** missing freshness metadata yields
  `state: "unknown"` and `freshness_gate: "unknown"` — never a false pass.
  A stale day/timestamp returns evidence marked `state: "stale"` and
  `freshness_gate: "stale"` while `results_gate` keeps its existing meaning.
- **UTC timestamps:** core timestamps are UTC ISO-8601 with `Z` (`ts_utc`,
  `checked_utc`, `checked_at`, `cached_at`, audit `ts_utc`, freshness
  `checked_at`); naive datetimes are refused by `iso8601()` and naive
  timestamp strings in probe results are flagged in envelope `warnings`.
- **Summary/headline PII:** summary/headline pass through the same PII masking
  as results in responses and at storage/audit time; reserved `_summary` and
  `_freshness` keys never leak into public `results`.
- **Bounded execution:** per-probe execution timeout (`timeout_s`, config
  default 60 s) prevents a hung live probe from blocking a worker; the
  timeout path returns a deterministic error envelope and does not cache the
  failed call.
- **Audit linkage:** each ask-ledger append includes monotonic `seq` and a
  hash of the canonical row; the envelope `audit` reference lets consumers
  correlate an answer with its exact ledger row. Duplicate `_audit` calls for
  the same `ask_id` are idempotent (one row per ask).


## Cache isolation, stale policy and timeout enforcement (3.11.43)

- **Cache isolation:** cache entries are keyed by the probe-source
  `code_hash` and labelled with host + instance-path identity. A cache copied
  from another host or instance path is ignored (miss, re-execute), and an
  edited probe file invalidates cached answers even when `menu_version` is
  unchanged. Legacy entries without identity fields remain readable.
- **Stale-data policy hook:** `--refuse-stale` / `NEURALOSD_REFUSE_STALE=1`
  / `router.json {"refuse_stale": true}` makes a stale freshness gate a
  refusal (`refusal_reason: "stale_data"`, exit 2 / HTTP 422) that still
  carries `freshness` and `data_as_of` for auditors and deployment shims.
  Default mode still returns stale evidence unmistakably marked stale.
- **Timeout fail-closed:** per-probe timeouts are enforced in ask, HTTP
  serve (ask and typed probe runs), golden, eval and shapes; timed-out
  results are reported as errors (`timeout: true` / `execute: "timeout"` /
  `TIMEOUT` lines) and are never cached. `--max-seconds` caps whole replay
  batteries.
- **Timestamp hygiene:** naive DB-helper timestamps must be normalized with
  an explicit timezone (`normalize_timestamps(value, tz=...)`); missing or
  invalid timezone is a hard error, never a guess. `neuralosd lint` flags
  naive source formatting (`naive_timestamp`) with file/line provenance.


## Plugin API v2, enterprise controls and REST hardening (3.11.45)

- **Capability-scoped plugins:** manifest permissions are checked by context
  APIs (`secrets`, `state`), process plugins only receive explicitly granted
  environment variables (`env_read`), and middleware/validators/policy engines
  are refusal-only or recorded transforms — they cannot bypass the gate,
  results gate, discarded ledger, PII masking, signed envelope or audit chain.
- **Authentication and tenancy:** plugin auth providers (static/hashed/SSO
  trusted-proxy headers) extend API authentication; tenant resolvers scope
  ask/result cache keys and stamp `tenant`, `subject` and `role` on audit rows.
  `--read-only` refuses every plugin lifecycle, legal-hold and policy mutation.
- **Supply chain:** lockfile v2 pins per-file hashes, kinds, runtime,
  permissions and dependencies; `plugin verify` / `conformance` / `sbom`
  report tampering, missing dependencies or non-conformant capabilities.
- **Audit & retention:** WORM/JSONL/HTTP exporters receive masked audit rows
  after the ledger append; the compliance evidence pack verifies ask/API hash
  chains; legal hold blocks retention pruning/archiving.
- **Quotas & REST:** per-key/tenant rate limits return 429 with Retry-After;
  method enforcement (405 + Allow), ETag/If-None-Match 304, HEAD/OPTIONS,
  security headers and uniform problem-style errors without breaking legacy
  response fields.

## 3.12.0 security and state-machine hardening

- **Fail-closed plugin hooks:** exceptions in veto middleware, validators,
  policy hooks, policy engines and result transformers now refuse the request
  (`plugin_error:<stage>`, `plugin_validator_error`, `policy_error`,
  `policy_engine_error`, `plugin_transform_failed`) rather than continuing.
  A broken redaction transformer can no longer leak the untransformed result.
- **Cache cannot bypass plugin controls:** a fingerprint of each plugin's
  manifest, code tree digest and effective config is part of the ask/result
  cache key and every cache entry; old entries are rejected/evicted on change.
- **Supply-chain integrity:** plugin tree digests reject symlinks; plugin
  modules are compiled from current source; registry registration is
  transactional with process-plugin cleanup on failure; process plugins get
  only explicitly granted env vars (string or list) and validated init types.
- **Transactional API mutations:** plugin PATCH/DELETE restores the previous
  `plugins.json` and reloads the old configuration if the new one fails;
  HTTP 500 responses no longer echo exception text; unread bodies are drained
  or the connection closed; broken pipes are tolerated; tenant identifiers
  and legal-hold metadata are validated; rate-limit state is pruned.
- **URL validation:** outbound webhooks, exporters, callbacks, synapse/update
  and boxlite REST URLs require `http(s)` without embedded credentials or
  control characters.
