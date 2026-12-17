# Autonomous extension (autopilot)

`autopilot` turns a refused natural-language question into a working probe,
reloads the menu, and answers the original question — without a human
approval step. It is the opt-in autonomous form of the [gap loop](gaps.md).

It is deliberately bounded:

- **Read capabilities by default.** Write probes require `--auto-write` and
  still return a confirmation plan (the write gate is never bypassed).
- **Per-question cooldown** (300 s) and an **hourly build budget**
  (`--auto-max-per-hour`, default 6; `0` = unlimited).
- **Per-instance lock** so concurrent requests cannot run two builds at once.
- **Evidence ledger** at `<instance>/auto_extend.jsonl` (question hashes,
  proposal IDs, status, latency — never raw questions).
- **Verified build**: pi's build must leave the banks green and the instance
  loadable; failure restores the pre-build state.

## Enable it

```bash
neuralosd ask --instance-dir ./inst --auto-extend "weather today"
neuralosd serve --instance-dir ./inst --auto-extend --port 9998 --api-key "$KEY"
NEURALOSD_AUTO_EXTEND=1 neuralosd ask --instance-dir ./inst "weather today"
neuralosd autopilot --instance-dir ./inst --once
neuralosd autopilot --instance-dir ./inst --interval 60
```

| Flag | Meaning |
|---|---|
| `--auto-extend` | Enable autonomous ask → build → reload → answer |
| `--auto-write` | Permit building write probes (still confirmation-gated) |
| `--auto-model`, `--auto-provider` | pi model/provider for builds |
| `--auto-timeout` | Seconds allowed for one build (default 900) |
| `--auto-max-per-hour` | Hourly build budget (default 6; 0 = unlimited) |

Environment equivalents: `NEURALOSD_AUTO_EXTEND=1`,
`NEURALOSD_AUTO_WRITE=1`, `NEURALOSD_AUTO_MODEL`,
`NEURALOSD_AUTO_PROVIDER`, `NEURALOSD_AUTO_TIMEOUT`,
`NEURALOSD_AUTO_MAX_PER_HOUR`.

## What happens on one question

```
raises NoResults (no_probe_matches / below_floor / ...)
  → one-question gap proposal (reason-classified, score evidence kept)
  → pi build (read probe; or trigger/fix for an owner)
  → reload the same Instance in place
  → re-ask the original question
  → return the new answer with an `auto_extend` receipt
```

The answer envelope gains:

```json
{
  "probe": "weather_today",
  "results": [{"weather": "sun", "_tool": "weather_today"}],
  "auto_extend": {
    "performed": true,
    "status": "answered",
    "proposal_id": "gap-…",
    "kind": "add_read_probe",
    "method": "pi",
    "built_probe": "weather_today",
    "probe": "weather_today",
    "menu_version": "…",
    "latency_ms": 42
  }
}
```

If the build fails, the original refusal is returned with
`auto_extend.status = "build_failed"` and the error; the instance is restored.
If the question repeats within the cooldown, the runtime returns
`auto_extend.reason = "cooldown"` instead of paying for another build.

## Status values

| `auto_extend.status` | Meaning |
|---|---|
| `answered` | The new capability answered the original question |
| `not_closed` | The build succeeded but the question still refuses |
| `build_failed` | pi failed, or the instance was restored |
| `pending_confirmation` | The built probe is a write (or confirm) probe |
| `blocked_write_policy` | An action question without `--auto-write` |

Non-performed reasons include `cooldown`, `budget_exhausted`,
`no_proposal`, `answered_in_flight` and `not_buildable:<kind>`.

## HTTP, MCP and multi-instance

- `neuralosd serve --auto-extend` applies the loop to `/v1/instances/{name}/ask`.
  The served instance object is reloaded in place, so later requests see the
  new probe immediately.
- `serve --instances-dir ... --auto-extend` does the same per multi-instance
  route; a write confirmation is returned as `409` like the single server.
- MCP: run with `--auto-extend` on the MCP process (or set the env var); the
  `ask` tool uses the same loop.

## Autonomous worker — `neuralosd autopilot`

```bash
neuralosd autopilot --instance-dir ./inst --once
neuralosd autopilot --instance-dir ./inst --interval 60 --limit 20
```

Scans `ask_audit.jsonl` for refused questions not yet processed, runs each
through the autopilot, and appends results to `autopilot_results.jsonl`
(question, status, probe, results, `auto_extend` receipt). Processed question
hashes live in `autopilot_state.json`, so a watch loop does not repeat work.
`--once` is safe in cron/CI.

## What the worker does not do

- It does not invent a probe for `no_results` (a data problem) or for a
  question that does not match any buildable gap class.
- It does not silently apply a write: `--auto-write` builds the declaration,
  but `ask` still returns a confirmation plan.
- It does not bypass the build verifier: bank regressions restore the
  pre-build instance and surface `build_failed`.

## Relationship to the review loop

`gaps` → `extend --verify` remains the auditable, human-approved path for
sensitive estate changes. `autopilot` is the same engine without the approval
step, for a sandbox, a demo, or a verified read-only fleet where the operator
has explicitly opted in and set a budget.
