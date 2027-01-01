# Start here: documentation map

neuralOSd is an offline, deterministic-first runtime that answers questions
only through declared probes, refuses what it cannot verify, and records every
answer in a signed/audited envelope. Pick the path that matches your role.

## Choose your path

| I am... | Read first | Then |
|---|---|---|
| New and want to see it work | [Quick Start](usage.md) | Build a probe, run `neuralosd ask`, inspect the envelope |
| Turning a data source into an instance | [Instances](instances.md) | [Probe Format](spec.md), [Connectors](connectors.md), [Gap Loop](gaps.md) |
| Running it in production | [Operations](operations.md) | [HTTP API](api.md), [Security](security.md), [Risk & Approval](risk.md) |
| Evaluating or gating a deployment | [Build Evals](evals.md) | [Agent Loops](agent-loops.md), [Freshness & Envelope](freshness.md) |
| Adding writes or actions | [Write Probes](writes.md) | [Risk & Approval](risk.md), [Agent Loops](agent-loops.md) |
| Writing plugins or enterprise controls | [Plugins](plugins.md) | [HTTP API](api.md), [SDK](sdk.md) |
| Embedding the engine | [Embedding](embedding.md) | [Embed Blueprint](embed-blueprint.md) |
| Auditing or reviewing the design | [Architecture](architecture.md) | [Security](security.md), [API Reference](reference.md) |

## The 60-second mental model

1. **Probes** are small Python functions with declared names, triggers,
   argument constraints and (optionally) `write=True` / `confirm=True`.
2. **The router** picks a probe, checks the refusal gate and argument schema,
   runs the probe through timeouts/row caps/PII masking, and returns an
   **envelope**: `mode`, `probe`, `results`, `refusal_reason` (when refused),
   `menu_version`, `code_hash`, freshness metadata and optional
   `plugin_effects` / `lineage`.
3. **Refusals are results**, not crashes. Exit code `2` / HTTP `422` carries a
   machine-readable `refusal_reason` instead of a guess.
4. **Writes never execute on ask.** They mint a plan; a human confirms the
   plan; apply is one-shot and undoable; everything is journaled.
5. **The cache is keyed by instance code, menu, tenant and plugin
   fingerprint.** Editing probes or plugin config invalidates stale answers.

## Verify an install

```bash
neuralosd --version
neuralosd doctor
neuralosd ask --instance <instance-dir> "your question"
neuralosd eval <instance-dir>          # routing/trap bank
neuralosd plugin conformance <plugin-dir>
```

## Where to find current behavior

- Release-by-release changes: [Changelog](changelog.md)
- Every CLI command and flag: [CLI Reference](cli.md)
- Python API and refusal tokens: [API Reference](reference.md)
- HTTP routes, status codes and plugin endpoints: [HTTP API](api.md)
- Threat model and hardening notes: [Security](security.md)
