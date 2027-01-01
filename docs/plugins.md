# Plugins

A plugin adds capabilities to neuralOSd without forking the core. Since
**plugin API v2** (3.11.45) one manifest and one registry cover the original
five kinds plus typed enterprise extension points:

| Kind | What it adds |
|---|---|
| **Probes** | Questions the instance can answer (namespaced by plugin) |
| **Source** | A new `--source` type / connector |
| **Model provider** | Routing fallback: on-device, Ollama, OpenAI-compatible, custom |
| **Backend / sandbox_runtime** | A new isolation tier alongside BoxLite/MSB |
| **Audit sink / exporter** | A destination for audit rows (JSONL, WORM, HTTP/SIEM) |
| **Policy hook / policy_engine** | Refusal-only gate hooks and declarative policy rules |
| **Transformer** | Post-process results (redact, normalize, enrich, reshape) |
| **Validator** | Pre-execution argument checks beyond the core gate |
| **Retriever** | Rerank/filter retrieved candidates within the closed menu |
| **Auth provider** | Token/OIDC-proxy/SSO identity resolution for the HTTP API |
| **Tenant resolver** | Resolve tenant from identity or trusted proxy headers |
| **Secret provider** | Resolve `resolve(ref)` secrets without baking them in config |
| **Cache store / state store** | Shared ask-cache and key/value state backends |
| **Notifier / approval_channel** | Alerts and approval requests on write events |
| **Widget / adapter** | Catalog/UI metadata and declarative connector adapters |
| **Middleware** | Ordered observe/transform/veto hooks at named pipeline stages |

The core keeps ownership of the refusal gate, the signed envelope and the
audit chain. A plugin can add a capability; it cannot remove a refusal or
invent an answer. All v1 plugins and manifests keep working (`plugin_api:
"1"` is still accepted alongside `"2"`).

## Quick start

```sh
# Scaffold a probe pack
neuralosd plugin new acme --kind probes --out ./acme
neuralosd plugin test ./acme

# Enable it for one instance
neuralosd plugin enable acme --instance-dir ./sales --path ./acme

neuralosd ask --instance-dir ./sales "acme hello"
```

`enable` writes `plugins.json` in the instance:

```json
{
  "plugins": [
    {"name": "acme", "path": "/abs/path/acme", "enabled": true,
     "config": {}}
  ],
  "model_provider": "ollama:llama3.1",
  "allow": ["acme"]
}
```

`model_provider` selects the routing fallback (see below). `allow` is an
operator allowlist: when present, any plugin not named is refused.

## Manifest

```json
{
  "schema": "neuralosd.plugin/1",
  "name": "acme",
  "version": "1.0.0",
  "plugin_api": "1",
  "neuralosd": ">=3.6,<4",
  "kinds": ["probes"],
  "runtime": "inprocess",
  "entrypoint": "plugin:register",
  "permissions": {"timeout_seconds": 30},
  "config_schema": {"type": "object"},
  "description": "Acme probe pack",
  "integrity": "sha256:…",
  "signature": "plugin.sig",
  "public_key": "plugin.pub"
}
```

- `plugin_api` is checked against the runtime (currently `1`).
- `neuralosd` is a version range (`>=3.6,<4`).
- `runtime` is `inprocess` (Python entrypoint) or `process`
  (newline-delimited JSON-RPC over stdin/stdout; `command` is required).
- `permissions.timeout_seconds` bounds an out-of-process call.

## Probe packs

```python
from neuralosd import probe

@probe(description="Acme invoices", triggers=["acme invoices", "acme billing"])
def invoices():
    return {"invoices": 12, "paid": 9}

def register(ctx):
    ctx.register_probe(invoices)
```

The probe is namespaced by the plugin (`acme_invoices`), collision-checked, and
appears in the CLI, HTTP API, MCP and help automatically. Every audit row for
it carries `plugin`, `plugin_version` and `plugin_digest`.

Optional `golden=` and `traps=` lists can be attached at registration.

## Model providers

A provider is a **closed-list router**: it may only name a probe that is
already in the menu and supply arguments the probe declares. The core executes
the probe and applies the results gate, so a provider cannot answer on its own.

```python
from neuralosd.plugins.providers import ModelProvider

class MyProvider(ModelProvider):
    name = "my-router"
    def select(self, question, menu, k=8):
        return {"probe": "acme_invoices", "args": {}}  # or None to abstain

def register(ctx):
    ctx.register_provider("my-router", MyProvider())
```

Built-in providers, selectable with `--model-provider` or `plugins.json`:

```sh
neuralosd ask --instance-dir ./sales --model-provider deterministic "…"
neuralosd ask --instance-dir ./sales --model-provider ollama:llama3.1 "…"
neuralosd ask --instance-dir ./sales \
  --model-provider openai:http://127.0.0.1:8000/v1:llama3.1 "…"
neuralosd serve --instance-dir ./sales --model-provider ollama:qwen3
```

`openai:` works with vLLM, LM Studio, llama.cpp server, Ollama's
OpenAI-compatible endpoint, or a hosted gateway. An API key, when needed, comes
from `OPENAI_API_KEY`; it is never written to the manifest or the audit row.

## Out-of-process plugins

Set `runtime: "process"` and a command:

```json
{
  "runtime": "process",
  "command": ["python3", "plugin.py"],
  "permissions": {"timeout_seconds": 30}
}
```

The host sends one JSON object per line:

```json
{"id": 1, "method": "init", "params": {"config": {}, "permissions": {}}}
{"id": 1, "result": {"probes": [{"name": "hello", "description": "…",
                                  "triggers": ["process hello"], "args": {}}],
                     "providers": [{"name": "fixed"}]}}
{"id": 2, "method": "probe", "params": {"probe": "hello", "args": {}}}
{"id": 2, "result": {"hello": "process"}}
{"id": 3, "method": "select", "params": {"question": "…", "menu": […]}}
{"id": 3, "result": {"probe": "hello", "args": {}}}
```

The process gets a scrubbed environment, a working directory inside the
plugin, a per-call timeout and a 4 MiB line cap. A crash or timeout becomes an
execution error; the core keeps serving its own probes.


## Sources and `init`

A source plugin turns `init` into a plugin-driven scaffold. It must expose:

```python
class Tickets:
    def profile(self, spec):      # optional: validate/metadata
        return {"kind": "tickets", "rows": 7}
    def probes(self, spec):       # required: @probe functions for this spec
        return [ticket_count]

def register(ctx):
    ctx.register_source("tickets", Tickets())
```

```sh
neuralosd init --source plugin:tickets:7 --plugin-dir ./tickets \
  --name tickets --out ./tickets-inst
neuralosd ask --instance-dir ./tickets-inst "ticket count"
```

The generated instance saves `plugins.json` (no allow list, so a later
backend/sink can be added), `source.json` and a `probes.py`
that loads the plugin and calls `probes(spec)` at load time; data access stays
in the plugin.

## Backends and `deploy`

A backend plugin registers a factory whose object implements:

```python
class MyBackend:
    def deploy(self, instance_dir, *, name, host, port):
        return {"url": f"http://{host}:{port}", "name": name}
    @staticmethod
    def available():
        return True
```

```sh
neuralosd deploy --instance-dir ./sales --backend my-backend \
  --plugin-dir ./my-backend --name sales-edge --port 8501
```

`deploy` resolves the name through the registry, checks `available()`, and
calls `deploy(...)`; a returned `url`/`door` is printed. The backend owns its
isolation, lifecycle and door semantics.

## Integrity, lock and signatures

```sh
neuralosd plugin lock --instance-dir ./sales      # pin versions + digests
neuralosd plugin install ./acme                   # verify, then copy
```

`plugins.lock` stores each enabled plugin's version and a `sha256` tree digest
of its code. The loader refuses a plugin whose code changed after locking.
`install` verifies `integrity` and an optional detached signature before
replacing anything.

Signing needs only `openssl`; the signed payload is
`neuralosd-plugin:<name>@<version>:<tree-digest>`:

```sh
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out key.pem
openssl pkey -in key.pem -pubout -out plugin.pub
printf 'neuralosd-plugin:acme@1.0.0:%s' "$DIGEST" > payload.txt
openssl dgst -sha256 -sign key.pem -out plugin.sig payload.txt
```

Set `signature` and `public_key` in the manifest. A present signature that does
not verify is refused.

## Manifest fields

| Field | Required | Meaning |
|---|---|---|
| `schema` | yes | `neuralosd.plugin/1` |
| `name` | yes | Unique plugin name; probes are namespaced by it |
| `version` | yes | Semver; recorded in `plugins.lock` and audit rows |
| `plugin_api` | yes | `1` (checked at load) |
| `neuralosd` | no | Version range, e.g. `>=3.7,<4` |
| `kinds` | yes | Any of probes, source, model_provider, backend, audit_sink, policy_hook |
| `runtime` | no | `inprocess` (default) or `process` |
| `entrypoint` | inprocess | `module:attribute`; a `register(ctx)` function or Plugin |
| `command` | process | argv list for the plugin process |
| `permissions` | no | `timeout_seconds` (process), declared capabilities |
| `config_schema` | no | JSON Schema for `config` in `plugins.json` |
| `integrity` | no | `sha256:` of the code tree; verified on install |
| `signature` / `public_key` | no | Detached OpenSSL signature over the code digest |

## Plugin API reference

`register(ctx)` receives a `PluginContext`:

| Method | Adds |
|---|---|
| `register_probe(fn, name=None, golden=None, traps=None)` | A `@probe` function |
| `register_provider(name, provider)` | A `ModelProvider` |
| `register_source(name, source)` | A source with `profile(spec)` / `probes(spec)` |
| `register_backend(name, factory)` | A sandbox backend factory |
| `register_audit_sink(sink)` | A `write(row)` callable or callable |
| `register_policy_hook(hook)` | `hook(question, probe, args) -> reason or None` |

`ctx` also exposes `manifest`, `instance_dir`, `config`, `read_only` and a
logger. It does not expose the router, the gate or the audit chain.

**Provider contract**

```python
class ModelProvider:
    name = "my-provider"
    def available(self) -> bool: ...
    def select(self, question, menu, k=8):
        return {"probe": "...", "args": {...}}   # or None to abstain
    def complete(self, messages, **opts) -> str | None: ...
```

The menu entries are `{name, description, args, triggers}`. The returned probe
must be one of those names, and the arguments must satisfy the probe's spec;
otherwise the fallback abstains and the router refuses.

**Source contract**

```python
class MySource:
    def profile(self, spec) -> dict: ...      # optional validation/metadata
    def probes(self, spec) -> list[callable]: ...  # required
```

**Backend contract**

```python
class MyBackend:
    @staticmethod
    def available() -> bool: ...
    def deploy(self, instance_dir, *, name, host, port) -> dict: ...
```

**Sink / hook contract**

```python
def sink(row: dict) -> None: ...                     # masked audit row
def hook(question: str, probe: str, args: dict) -> str | None: ...
```

## Recipes

**Ollama routing fallback**

```sh
neuralosd ask --instance-dir ./sales --model-provider ollama:llama3.1 \
  "which region had the most incidents"
```

Ollama receives the closed menu and must reply with a probe name; the core
executes it. If Ollama is unreachable the ask fails loudly rather than
silently falling back to a guess.

**OpenAI-compatible (vLLM, LM Studio, llama.cpp)**

```sh
export OPENAI_API_KEY=...        # only if your server needs it
neuralosd serve --instance-dir ./sales \
  --model-provider openai:http://127.0.0.1:8000/v1:qwen2.5-7b
```

**A probe pack**

```python
from neuralosd import probe

@probe(description="Refund count", triggers=["refund count"])
def refunds():
    return {"refunds": 4}

def register(ctx):
    ctx.register_probe(refunds)
```

**A source-backed instance**

```sh
neuralosd init --source plugin:tickets:7 --plugin-dir ./tickets \
  --name tickets --out ./tickets-inst
```

**A backend**

```sh
neuralosd deploy --instance-dir ./sales --backend my-backend \
  --plugin-dir ./my-backend --name sales-edge --port 8501
```

**An audit sink + refusal hook**

```python
def register(ctx):
    ctx.register_audit_sink(lambda row: open("audit.jsonl", "a").write(
        __import__("json").dumps(row) + "\n"))
    ctx.register_policy_hook(
        lambda q, probe, args: "off_hours" if probe == "refunds" else None)
```

## Publishing checklist

1. `neuralosd plugin test DIR` passes.
2. Manifest has `name`, `version`, `plugin_api`, `kinds`, `neuralosd`.
3. Probe names are unique and meaningful after namespacing.
4. `neuralosd plugin lock --instance-dir INST` pins the code digest.
5. Optional: sign the digest with `openssl`; set `signature`/`public_key`.
6. `neuralosd plugin install DIR` verifies before copying.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `not in plugins.json allow list` | Add the name to `allow`, or remove the list |
| `locked version … does not match` | Re-run `plugin lock` after a deliberate upgrade |
| `integrity does not match plugins.lock` | Code changed after locking; re-lock |
| `signature verification failed` | Re-sign the code digest or check `public_key` |
| `plugin call timed out` | Raise `permissions.timeout_seconds` or fix the plugin |
| A provider always abstains | It returned a probe not in the menu or invalid args |
| Source init says “no plugin source” | Pass `--plugin-dir`, and check `plugin sources` |

## Limits

- In-process plugins share the runtime's privileges.
- Out-of-process isolation is process-level (scrubbed env, timeout, line cap),
  not a VM; use a sandbox backend for hostile code.
- Source-generated probes are not auto-namespaced; give them unique names.
- Policy hooks cannot force an answer; only the core gate can.
- A plugin cannot alter the signed envelope or the audit hash chain.

## Security model

- Plugins are code with the privileges of the runtime; enable only what you
  reviewed. Out-of-process plugins are the lighter-trust option.
- A provider cannot invent a probe or arguments; the results gate, masking and
  audit still run.
- Policy hooks are refusal-only: they can add a refusal, never remove one.
- `--read-only` serving does not install or enable plugins.
- The model is never in the action path.

## CLI

```sh
neuralosd plugin list [--instance-dir DIR] [--json]
neuralosd plugin inspect PATH
neuralosd plugin test PATH
neuralosd plugin new NAME --kind probes|model_provider --out DIR
neuralosd plugin enable NAME --instance-dir DIR --path PLUGIN_DIR
neuralosd plugin disable NAME --instance-dir DIR
neuralosd plugin sources|providers
neuralosd plugin doctor --instance-dir DIR
neuralosd plugin lock --instance-dir DIR
neuralosd plugin install PLUGIN_DIR
```

See [CLI reference](cli.md) for every flag and example.


---

## Plugin API v2 (3.11.45)

### Manifest v2

```json
{
  "schema": "neuralosd.plugin/2",
  "name": "enterprise-suite",
  "version": "1.0.0",
  "plugin_api": "2",
  "neuralosd": ">=3.11.43,<4",
  "kinds": ["auth_provider", "tenant_resolver", "policy_engine",
            "exporter", "transformer"],
  "runtime": "inprocess",
  "entrypoint": "plugin:register",
  "permissions": {
    "timeout_seconds": 30,
    "secrets": ["env:ENTERPRISE_TOKEN"],
    "env_read": ["ENTERPRISE_TOKEN"],
    "fs_read": ["/var/lib/acme"], "fs_write": [],
    "net_connect": ["vault.internal:8200"], "state": ["*"],
    "spawn": false
  },
  "config_schema": {
    "type": "object",
    "required": ["tokens"],
    "properties": {
      "tokens": {"type": "object"},
      "trusted_proxy": {"type": "boolean"}
    },
    "additionalProperties": false
  },
  "depends_on": ["base-auth"],
  "scopes": ["instance", "tenant", "role"],
  "tags": ["enterprise"],
  "sandbox": "process"
}
```

Additional manifest fields: `depends_on` (topologically ordered; missing
dependencies and cycles fail loudly), `scopes`, `tags`, `sandbox`
(`none|process|restricted`). `config_schema` is validated before registration
using a stdlib JSON-Schema subset (`type`, `required`, `properties`, `enum`,
`pattern`, `minimum`, `maximum`, `items`, `additionalProperties`), with clear
`config.path: reason` errors.

### Configuration layers

`plugins.json` supports layered config (lowest → highest precedence):

1. `plugin_defaults.config` (all plugins) and `plugin_defaults.<name>`
2. the plugin entry's `config`
3. environment `NEURALOSD_PLUGIN_<NAME>_<KEY>` (JSON/scalar parsed)
4. per-tenant `config_by_tenant.<tenant>` and per-role `config_by_role.<role>`
   via `ctx.config_for(tenant=..., role=...)`

Explicit secret references in config are written `{"$secret": "env:TOKEN"}` or
`{"$secret": "vault:path"}` and are resolved before schema validation only
when the manifest grants `permissions.secrets` for that reference.

`plugins.json` also supports:

- `disabled`: list of plugin names skipped by the loader (kill switch).
- `bundles` / `profiles`: named lists of plugin names; set `profile` (or
  `bundle`) to load only that curated stack.
- per-entry `quarantined: true`: skip without deleting configuration.
- `cache_store` / `state_store`: select a named cache/state store plugin.

### PluginContext v2 capabilities

| Method | Adds |
|---|---|
| `register_transformer(name, fn_or_obj)` | `transform(value, context)` result post-processor |
| `register_validator(name, fn_or_obj)` | `validate(question, probe, args, context)` → reason or None |
| `register_retriever(name, fn_or_obj)` | `rerank(question, metas, k, context)` within the closed menu |
| `register_auth_provider(name, obj)` | `authenticate(headers, token)` → identity dict or None |
| `register_secret_provider(name, obj)` | `resolve(ref)` → value or None |
| `register_cache_store(name, obj)` | `read()/write()` or `load()/store()` cache document |
| `register_state_store(name, obj)` | `get/set/delete` key/value store |
| `register_notifier(name, obj)` | `notify(event, payload)` |
| `register_approval_channel(name, obj)` | `request(payload)` on write pending |
| `register_exporter(name, obj)` | `export(row)` / `write(row)` for every audit row |
| `register_tenant_resolver(name, obj)` | `resolve(headers, identity)` → tenant or None |
| `register_widget(widget)` | catalog/UI widget metadata dict |
| `register_adapter(name, obj)` | low-code connector adapter contract |
| `register_policy_engine(name, obj)` | `evaluate(request)` → allow/deny decision |
| `register_middleware(stage, fn, priority=100, scope="instance", mode="observe", name=None)` | middleware at a pipeline stage |
| `on(event, fn)` | observe hook registered as `event:<event>` middleware |

Context helpers: `ctx.permissions` / `has_permission(cap, target)` /
`require_permission(...)`, `ctx.config_for(tenant, role)`,
`ctx.resolve_secret(ref)` (permission-checked; consults plugin secret
providers first, then core `env:`/`scrt:`/`op:` resolution),
`ctx.state_get/state_set` (permission- and namespace-checked),
`ctx.emit_event(event, payload)`.

### Middleware pipeline and invariants

Stages: `authenticate`, `resolve_tenant`, `retrieve`, `route`,
`validate_args`, `policy`, `execute`, `transform_result`, `verify`, `cache`,
`audit`, `respond` (and `event:<name>` for `ctx.on`).

- Middleware is sorted by `priority` then name and has a mode: `observe`
  (records effects), `transform` (returns a replacement of the same container
  type), or `veto` (returns a refusal reason string/dict).
- Transformers registered via `register_transformer` run at
  `transform_result` before masking/caps; validators and policy engines run at
  `validate_args`/`policy` before execution (including write probes before a
  plan/confirmation is minted); retrievers can reorder or drop only candidates
  already returned by core retrieval, never add a probe.
- **Hard invariants:** a veto only ADDS a refusal; a transformer can never turn
  a refusal into an answer, never create results from an empty/failed probe,
  and cannot alter the core gate decision, discarded ledger, signed envelope
  or audit hash chain. Every applied effect is recorded additively in
  `plugin_effects` (`{plugin, stage, name, action}`) and summarized in
  `lineage.effects`; `lineage` also carries probe, plugin version/digest,
  menu_version, code_hash, role and tenant.

### Out-of-process protocol v2

`runtime: "process"` plugins use the same newline-delimited JSON-RPC transport
with protocol negotiation:

```json
{"id":1,"method":"init","params":{"config":{},"permissions":{},"protocol":"2"}}
{"id":1,"result":{"protocol":"2","probes":[...],"providers":[...],"capabilities":{}}}
{"id":2,"method":"probe","params":{"probe":"hello","args":{}}}
{"id":3,"method":"health"}
{"id":4,"method":"reload_config","params":{"config":{...},"permissions":{...}}}
{"id":5,"method":"event","params":{"event":"write_pending","payload":{...}}}
{"id":6,"method":"shutdown"}
```

Requests are served under a per-plugin timeout; a plugin that exits, emits
non-JSON or times out is marked failed and surfaces as an error, never a guess.
`permissions.env_read` is the allowlist of host environment variables passed to
the process (default remains a scrubbed environment). Protocol v1 plugins still
work (they simply do not advertise protocol 2 and reload_config is local).

### First-party enterprise helpers (`neuralosd.plugins.enterprise`)

Stdlib-only implementations of the contracts, usable directly or composably:

- `StaticAuthProvider`, `HashedKeyAuthProvider`, `TrustedHeaderAuthProvider`
  (SSO gateway headers), `HeaderTenantResolver`
- `JsonPolicyEngine` (rules: `effect`, `probe` glob, `role`, `tenant`,
  `question_contains`, `args`, `kind`, `reason`, `default_deny`)
- `EnvSecretProvider`, `MappingSecretProvider`
- `MemoryCacheStore`, `FileCacheStore`, `MemoryStateStore`, `FileStateStore`
- `RecordingNotifier`, `WebhookNotifier`, `ApprovalWebhookChannel`
- `JsonlExporter`, `WormExporter` (write-once chmod-444 hash-chained files),
  `HttpExporter` (SIEM/OTLP collector POST)
- `RedactTransformer`, `RequiredFieldValidator`, `WeightedRetriever`

`examples/plugins/enterprise-suite/` is a reference plugin combining auth,
tenant resolution, policy-as-code, WORM audit export and redaction.

### Lifecycle, lockfile v2, SBOM, verification and quarantine

- `neuralosd plugin reload --instance-dir DIR` validates/reloads the bundle;
  over HTTP use `POST /v1/instances/{instance}/reload` or
  `POST /v1/instances/{instance}/plugins/{plugin}/reload`, or
  `PATCH /v1/instances/{instance}/plugins/{plugin}` to update
  `enabled`/`quarantined`/`config` (config schema validated) and reload.
- `neuralosd plugin quarantine|unquarantine NAME --instance-dir DIR` toggles
  the kill switch; `disable` sets `enabled: false`.
- `neuralosd plugin lock` writes lockfile v2 (`neuralosd.plugins.lock/2`)
  with version, tree integrity, plugin API, kinds, runtime, sandbox,
  permissions, dependencies, manifest digest and per-file hashes. Old locks
  still load.
- `neuralosd plugin verify` checks manifests, lock version/integrity,
  signatures, config schemas and dependency graph.
- `neuralosd plugin sbom` emits a CycloneDX-style SBOM (components, hashes,
  file inventory, properties, dependency edges).
- `neuralosd plugin conformance` / `plugin test` verifies declared kinds
  registered capabilities, probe namespacing, middleware stages and prints the
  capability inventory.

### Enterprise controls in core

- **Auth & tenancy:** `auth_provider` plugins extend HTTP API authentication
  (static keys still work; providers can authenticate with trusted proxy
  headers without a bearer token). `tenant_resolver` plugins set the request
  tenant; tenants scope ask/result cache keys and appear on audit rows along
  with `subject` and `role`. Identity roles bind the existing RBAC/ABAC ACL.
- **Policy:** JSON/policy engines and validators run on read and write probes;
  policy hooks remain refusal-only.
- **Quotas & rate limits:** `serve --rate-limit N --rate-window S` enforces
  per-key/tenant sliding windows (`429 rate_limited`, `Retry-After`,
  `X-RateLimit-Limit/Remaining`); `/healthz` stays open.
- **Audit & compliance:** exporters receive every masked audit row after the
  ledger append; `neuralosd compliance --instance-dir DIR [--json]` and
  `GET /v1/instances/{instance}/compliance` report plugin verification, SBOM
  summary, ask/API audit-chain integrity, retention archives, refusal stats
  and legal-hold state. `POST /v1/instances/{instance}/legal-hold` (CLI
  `compliance --legal-hold on|off`) sets a retention marker that makes
  `audit_bundle.prune` skip pruning/archiving.
- **Shared cache/state:** a plugin `cache_store` backs the Router ask cache
  (`read/write` whole document) and a `state_store` backs `ctx.state_get/set`
  and is exposed on the router.
- **Notifiers/approval:** write probes emit `write_pending` to notifiers and
  approval channels before confirmation, and `write_applied` after apply.

### Plugin REST API

- `GET /v1/plugins` — inventory across instances
- `GET /v1/instances/{instance}/plugins[?kind=&enabled=]`
- `GET /v1/instances/{instance}/plugins/{plugin}` and `/health`
- `POST /v1/instances/{instance}/plugins/{plugin}/reload`
- `PATCH /v1/instances/{instance}/plugins/{plugin}` — `enabled`, `quarantined`,
  `config` (all mutating routes require non-read-only mode)
- `DELETE /v1/instances/{instance}/plugins/{plugin}` — disable
- `GET /v1/instances/{instance}/sbom` and `/compliance`
- `POST /v1/instances/{instance}/legal-hold`

### REST correctness improvements

- Methods: GET, POST, PATCH, PUT, DELETE, HEAD, OPTIONS. Wrong method on an
  existing path returns `405 method_not_allowed` with an `Allow` header;
  `OPTIONS` returns `204` with `Allow`.
- Strong `ETag` on `/v1/instances`, `/v1/instances/{instance}`, `/menu`,
  `/plugins`, `/plugins/{plugin}` with `If-None-Match` → `304`. `HEAD`
  returns headers without a body.
- Uniform error bodies keep legacy `ok/code/error/request_id` and add
  RFC 7807-style `type`, `title`, `status`, `detail`; `401` carries
  `WWW-Authenticate: Bearer`, `429` carries `Retry-After`. Responses add
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
  `Cache-Control: no-store`.
- OpenAPI 3.1 documents all plugin routes, schemas (`Plugin`, `PluginList`,
  `PluginPatchRequest`, `LegalHoldRequest`, `SBOM`, `Compliance`), new error
  codes and envelope `plugin_effects`/`lineage` fields.

### Security model (updated)

- Plugins are code with the privileges of the runtime; enable only reviewed
  plugins. Out-of-process plugins are the lighter-trust option; capability
  grants are checked by every context API and `env_read` scopes the process
  environment. Process-level isolation is not a VM — use a sandbox backend
  for hostile code (WASM/container runtimes can wrap the process contract).
- A provider cannot invent a probe or arguments; the results gate, masking and
  audit still run. Transformers/vetoes are recorded and cannot bypass the gate,
  refusal semantics, discarded ledger or audit chain.
- Policy hooks/engines/validators are refusal-only: they can add a refusal,
  never remove one.
- `--read-only` serving refuses plugin PATCH/DELETE/reload and legal-hold
  mutations.
- The model is never in the action path.
