# Probe format — nsp/1

**Status:** stable · **Version:** `nsp/1` · **Schema:**
[`probe.schema.json`](https://drolu.github.io/neuralOS/probe-format/probe.schema.json)
· **Canonical specification:**
<https://drolu.github.io/neuralOS/probe-format/>

A probe is the unit of capability in neuralOSd. The **neuralOS Probe Format**
(`nsp/1`) is the portable JSON form of that declaration: everything a reviewer,
a CI job, a signing workflow or a non-Python runtime needs to know about a
probe — without importing its data layer.

The format is a strict superset of the classic `needle_menu.json` entry. Every
existing menu validates as `nsp/1`; the governance fields that used to exist
only in `@probe(...)` metadata (`pii`, confidence gates, writes, risk and rate
limits) are now first-class.

---

## The document

```json
{
  "$schema": "https://drolu.github.io/neuralOS/probe-format/probe.schema.json",
  "probe_format": "nsp/1",
  "name": "global-sales",
  "generator": "neuralosd/3.11.27",
  "probe_count": 1,
  "instance_digest": "sha256:…",
  "probes": [
    {
      "name": "sales_by_region",
      "description": "Total sales for one region",
      "triggers": ["sales by region", "revenue by region"],
      "parameters": {
        "type": "object",
        "properties": {
          "region": {"type": "string", "enum": ["north", "south"]},
          "year": {"type": "integer", "minimum": 2024, "maximum": 2030}
        },
        "required": ["region"]
      },
      "conf_gate": 0.35,
      "confirm": false,
      "write": false,
      "digest": "sha256:…"
    }
  ]
}
```

A **bare probe** is the same object without `probe_format` and `probes`. A
**menu** is the array of probes. All three are accepted by the validator; only
the wrapped instance document is emitted by `spec export`.

## Probe fields

| Field | Type | Required | Meaning |
|---|---|---|---|
| `name` | string | yes | Identifier; must be a Python identifier because it binds a callable |
| `description` | string | yes | What the probe answers — this is model-facing routing text |
| `triggers` | string[] | yes | Phrases that route to this probe; non-empty, ideally under 40 |
| `parameters` | object | yes | Argument cage, JSON-Schema style (see below) |
| `pii` | string[] | no | Field names masked in results |
| `conf_gate` | number 0..1 | no | Per-probe confidence floor |
| `min_coverage` | number 0..1 | no | How much of the best trigger the question must contain |
| `tier` | string | no | Execution tier, e.g. `sidecar` or `sandbox:boxlite:box` |
| `confirm` | boolean | no | Require a human confirmation before the probe runs |
| `write` | boolean | no | A mutating probe; `ask` mints a plan, never executes it |
| `undo` | string | with writes | Callable name that reverses one applied target |
| `preflight` | string | no | Read-only callable that previews a write |
| `verify` | string | no | Outcome-verification callable run after apply/undo; journals + queues failures |
| `risk_class` | string | no | Declared risk class (e.g. `master_data`, `payments`) |
| `amount_arg` | string | no | The parameter holding the money amount |
| `max_amount` | decimal string | no | Per-plan ceiling, as a string so no float touches money |
| `daily_amount` | decimal string | no | Per-day ceiling for the target |
| `require_ticket` | boolean | no | Refuse a write without a change/incident reference |
| `target_rate` | number | no | Token-bucket refill rate for the target system |
| `target_burst` | integer | no | Bucket size for the target system |
| `digest` | string | no | `sha256:<64 hex>` over the declaration; export-computed |

Defaults: `confirm=false`, `write=false`, `tier="in-process"`.

### Parameters and argument types

`parameters` is a JSON Schema object whose `properties` use the standard JSON
types (`string`, `integer`, `number`, `boolean`) plus two constraints the
router understands natively:

| Engine type | Wire form | Extraction |
|---|---|---|
| enum | `{"type":"string","enum":[…]}` (or `integer`) | Value must be one of the listed values |
| pattern | `{"type":"string","pattern":"…"}` | First capture group, or the whole match |
| integer | `{"type":"integer","minimum":n,"maximum":m}` | A number in range; never clamped |
| number | `{"type":"number",…}` | A numeric value |
| string | `{"type":"string","minLength":…}` | Free text |
| boolean | `{"type":"boolean"}` | Boolean |

An argument listed in `parameters.required` must be extractable from the
question or the probe is unroutable for that question. Optional arguments fall
back to `default` (or are omitted). A value outside the cage is a refusal
(`invalid_arguments` or `out_of_range`) — **never a clamp**.

## Governance semantics

- **Writes never run on `ask`.** The router mints a deterministic plan
  (`plan_id` = sha1 of probe + arguments), returns a pending confirmation, and
  only an explicit confirm applies it. The journal records plan, apply, verify
  and undo; a declared `verify` callable checks the real end state after
  apply/undo and failures are queued as exceptions (never silently ignored).
- **Limits are code, not prompts.** `max_amount`, `daily_amount`, freezes,
  daily write caps and target throttles are checked by the runtime. `amount_arg`
  must name a numeric parameter; a string amount is rejected at validation time.
- **An irreversible write must be explicit.** A `write` without `undo` is
  journaled but cannot be reversed; `spec validate` reports that as a warning.
  With `--strict`, a CI gate can refuse it.
- **Security-sensitive fields belong in the declaration**, never in a prompt:
  `risk_class`, ceilings, ticket requirement and rate limits.

## Digests and versioning

`spec export` adds a `digest` to every probe and an `instance_digest` over the
sorted `(name, digest)` pairs. Digests are:

- stable across formatting and key order;
- sensitive to any semantic edit (a trigger, a bound, an undo name);
- recomputed and checked by `spec validate` — a declaration edited after
  export fails `digest_mismatch`.

The format itself is versioned in-band. A consumer must reject a
`probe_format` it does not know, rather than interpret it optimistically.
This document defines `nsp/1` only.

## Validation

```bash
neuralosd spec validate ./global-sales          # errors only
neuralosd spec validate ./global-sales --strict # warnings fail too (CI)
neuralosd spec validate ./global-sales --json   # machine-readable report
neuralosd spec export ./global-sales --out probe_spec.json
neuralosd spec schema --out probe.schema.json
```

The validator checks structure (names, triggers, parameter objects), every
argument cage (types, enum values, regex compilation, bounds, defaults inside
their own cage, string lengths), governance consistency (write references,
amount arguments, rate limits) and digests. Errors exit 1; warnings do not,
unless `--strict`. A directory with `needle_menu.json` is validated **without
importing its bridge**, so a broken driver cannot masquerade as a broken
declaration; a `probes.py`-only instance is loaded to recover its decorator
metadata.

## Relationship to the other surfaces

| Surface | Spelling | Purpose |
|---|---|---|
| `@probe(...)` | Python `args`, `type: enum/pattern` | Authoring inside an instance |
| `needle_menu.json` | `parameters`, JSON Schema types | Engine/menu compatibility |
| **nsp/1 export** | canonical `parameters` + governance | Review, CI, signing, external tools |
| OpenAPI / MCP | canonical `parameters` | Typed clients and tool hosts |

The runtime accepts all of them; `normalize_probe()` is the single conversion
point. OpenAPI and MCP manifests are generated from the canonical spelling, so
`type: enum` never leaks into a client tool schema.

## Conformance

An implementation of `nsp/1` conforms when it can:

1. parse a canonical instance document and reject an unsupported
   `probe_format`;
2. validate every field and argument rule in this page;
3. verify per-probe and instance digests;
4. route a question only to a declared probe and return a refusal envelope
   (`refusal_reason` is a bare token such as `no_probe_matches`,
   `action_intent`, `dropped_filter` or `low_coverage`) when no probe owns it;
5. never execute a `write` probe on `ask`.

The runtime's own conformance is pinned by `tests/test_probe_format.py` and
the refusal-gate suite. The published JSON Schema is generated by
`neuralosd spec schema`; the prose specification lives at
<https://drolu.github.io/neuralOS/probe-format/>.
