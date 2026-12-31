# Build-time evals — eval-first truth gates

neuralosd does not wait for a human to invent tests after an instance is
built. `neuralosd init` writes source-derived **golden value oracles** and
runs a **build gate** while scaffolding, before an instance is presented as
verified.

## What happens at build time

```
profile source
  → write bridge.py, probes.py, instance.json
  → read source independently (csv / json / jsonl / sqlite / xlsx /
    syslog / har / rea / plasma)
  → write golden.json with oracle receipts:
      expected count / sum / average / distinct set / breakdown total,
      plus paraphrase variants
  → auto-synthesize misuse traps
  → build gate:
      1. golden replay with value oracles (inst.golden_run)
      2. build eval: routing, traps, cold probe execution, paraphrase,
         deterministic graders, write-trajectory validation and the
         prompt-injection red-team battery
      3. result-health gate: all-validation-failed / <95% coverage = error
      4. save build_eval.json baseline for `neuralosd eval --compare`
      5. record evals.status in instance.json
```

The bridge is never the oracle: expected values are computed by
`neuralosd.evalgen` directly from the source. A probe that routes correctly
but returns the wrong number fails the build.

## Oracle receipts

Each oracle-backed golden item carries provenance:

```json
{
  "q": "how many rows",
  "expect_probe": "row_count",
  "oracle": {
    "value": 3,
    "shape": "count",
    "path": "count",
    "by": "neuralosd init oracle",
    "when": 1797749366.38,
    "source": "/data/sales.csv",
    "method": "direct csv.DictReader (delimiter ',')",
    "framework": "neuralosd.build-evals/1",
    "as_of": "2026-12-20T06:49:26Z",
    "dataset_sha256": "364ffcb8…"
  }
}
```

Supported oracle shapes: `count`, `number`, `percent`, `ratio`, `date`,
`text`, `text_set`. `path` can be a key (`count`, `total`), an indexed path
(`rows[0].region`) or a list field (`distinct`).

## Manifest status

`instance.json` records the build verdict under `evals`:

| `evals.status` | Meaning |
|---|---|
| `verified` | Source was read independently; oracle golden cases passed, probes executed without error, traps refused; baseline saved |
| `unverified` | Source cannot be read independently at build time (live API, browser, journald/wevtutil, plugin, opaque); only routing was checked; probes are listed in `unverified_probes` |
| `failed` | A value oracle mismatched, data health failed, a probe errored, a declared trap was answered, or a shape drifted — `init` exits non-zero and the manifest is labelled |

Also recorded: `verified_probes`, `unverified_probes`, `oracle_items`,
`golden_items`, `rows_read`, `profile_rows`, `source`, `source_sha256`,
`reader_method`, `checked_at`, `problems`, `baseline` (`build_eval.json`).

## Fail-closed validation

Bridge results that carry `validation: {parsed, failed}` are checked by
`oracles.result_health` in golden replay, build eval and probe execution:

- `parsed == 0` with `failed > 0` → error ("all records failed validation")
- coverage `parsed / (parsed + failed) < 95%` → error

A probe result field named `error` is a failure only when its value is a
non-empty string (for example `{"error": "source unavailable"}`). A result
with `"error": null`, `""`, whitespace, `0`, or a data list/dict is ordinary
data and passes golden/eval.

A zero answer from a source whose records all failed validation can never
pass as a legitimate zero. The generated instance also records a source data
health check (`rows_read` vs `profile_rows`): 0 rows read against a non-empty
profile fails the build.

## Regression and drift gates

- Every verified/unverified build saves `build_eval.json`.
- `neuralosd eval DIR --execute --compare` — cold-runs probes and fails on
  any regression from the baseline (routing, execution, shapes, traps).
- `neuralosd eval DIR --check-source` — compares the source digest recorded
  in `instance.json` with the source now; exits 1 when the file changed.
  Extra sources from `--extra-source` are tracked too (`extra_sources` in the
  manifest): a changed or missing extra source exits 1 and is named in
  `changed_extra_sources`.
- A `unverified` build is still gated on routing and traps: an answered trap
  or unroutable probe fails the build gate regardless of source verification.
- `neuralosd eval DIR --paraphrase` — three phrasings of each first trigger
  must pick the same probe.

Schedule both in CI/cron; re-run `init` (or re-verify) when the source
changes.

## Pi builds (`neuralosd build` / `ask --auto-extend`)

A verified pi build replays the banks as before and now returns a
`verification` receipt:

```json
{"level": "oracle", "oracle_checked": 16, "wrong_values": 0}
```

or, when the instance has no oracle-backed golden cases:

```json
{"level": "routing_only", "oracle_checked": 0,
 "not_verifiable": "no source-derived oracle cases in golden.json for this build; routing and bank regressions were replayed"}
```

The receipt is stored in `instance.json` under `last_build.verification`.

## Evaluation spine — code graders, suites, trajectories, security, online

neuralosd is deterministic-first and refusal-first, so correctness is graded by
**code and source truth**, never by a model judging another model. The optional
advisory judge is off by default and can never override a code/source oracle.

### Deterministic code graders

Every `eval` report includes a `graders` section with one receipt per graded
case (`route`, `refusal`, `oracle`, `result_health`, `shape`, `args`,
`write_state`, `trajectory`, `exit_code`, `http_status`). A grader result is
`{"grader", "name", "passed", "reason", "expected", "actual"}`; the built-ins
are importable from `neuralosd.graders` and also run from declarative dicts via
`graders.grade(spec, actual)`.

### Capability vs regression vs security vs stability suites

Bank items carry a `suite` and/or `tags` (`golden --record --suite capability`,
or edit `golden.json`/`traps.json`). Untagged items are **regression** cases —
promises the instance already made. **Capability** cases describe new/claimed
capabilities. **Security** cases are adversarial refusal/trap promises.

```sh
neuralosd eval DIR                                    # regression battery (default)
neuralosd eval DIR --suite capability --json          # only capability-tagged cases
neuralosd eval DIR --suite security                   # red-team battery + security traps
neuralosd eval DIR --suite stability --stability 3   # pass^k / pass@k on every probe
neuralosd eval DIR --suite all --save                 # full spine, saves baseline
```

`--stability K` routes each question K times (and its paraphrase variants when
`--paraphrase` is on) and reports `pass^k` (every attempt passed) and `pass@k`
(any attempt passed). Deterministic routing should be `pass^k == 1`; the metric
exists to expose unstable model fallbacks. `--compare` fails on a stability or
security regression, new trajectory violations, new failed write verifications
or increased grader failures.

### Prompt-injection red-team suite

`neuralosd eval DIR --suite security` (or the dedicated `neuralosd redteam DIR`)
runs a deterministic battery with synthetic menus: injected destructive
questions must refuse, writes/confirm probes cannot execute without confirmation,
policy hooks cannot be bypassed, secrets are masked in responses and the audit
ledger, argument cages reject injected values, result text containing
instructions is data (and untrusted at MCP), and failed write outcome
verification is journaled and queued. No model and no live data are touched.
Every `init` build gate runs this battery too (`security=True`).

### Write trajectories and outcome verification

`eval` always validates `write_journal.jsonl` against the legal
plan → apply → undo state machine and reports `trajectories` (rows, plans,
verify failures, violations). A violation fails the report. Write probes can
declare `verify=`; it runs after apply and after undo, journals a `verify` row,
and failures are queued in `write_exceptions.jsonl` (see [Write probes](writes.md)).

### Online evals — production traces to regressions

`neuralosd online DIR` reads the audit ledger(s) and write journal offline,
classifies every trace into an error-analysis taxonomy (answers, refusals by
reason, execution/validation errors, write states, outcome-verification
failures), reports findings, and proposes regression candidates. `--apply-cases`
promotes only golden/trap candidates that re-prove routing/refusal through
`dry_run` (gaps and review items are never auto-applied). `--export FILE`
writes sanitised JSONL or OTLP JSON spans (no raw questions, arguments or
result payloads) for an optional external sink such as Opik — the core has no
external dependency. Error-level findings exit 1.

### Optional advisory judge

`neuralosd.judge` is a separate, fresh-context, advisory-only layer for
subjective prose/rubric quality. It enforces judge identity independence
(self-judging is refused), validates weighted rubrics/scores, never touches
routing/value/write gates, and ships `calibrate_judge` (agreement + Cohen's
kappa vs human labels). Everything else in neuralosd's eval path is code.

## Related commands

```bash
neuralosd init --source ./sales.csv --name sales   # eval-first scaffold + gate
neuralosd golden --dir ~/neuralos-instances/sales  # replay routing + value oracles
neuralosd eval ~/neuralos-instances/sales --execute --compare --check-source
neuralosd eval ~/neuralos-instances/sales --suite all --stability 3 --json
neuralosd redteam ~/neuralos-instances/sales
neuralosd online ~/neuralos-instances/sales --export traces.jsonl
neuralosd truth --dir ./db-instance                # truth oracles
```

### Probe timeouts in golden, eval and shapes (3.11.43)

Every probe run from `golden`, `eval --execute` and `shapes` is bounded by the
same per-probe timeout contract as `ask`: explicit per-call override
(`--case-timeout S`) → `ProbeMeta.timeout_s` → router/instance
`probe_timeout_s` / `NEURALOSD_PROBE_TIMEOUT_S` (default 60 s). A timed-out
golden case prints a clear `TIMEOUT` line, counts in `summary.timeouts`, later
cases still run and the command exits 1. `eval --execute` records
`execute: "timeout"` / `timeout: true`, increments `summary.timeouts` and
fails the report; `--max-seconds S` additionally caps the whole battery and
marks probes left after the cap as `timeout`. `shapes` reports timed-out
probes with `status: "timeout"` and exits 1. `golden --max-seconds S` caps the
whole replay (timed-out cases are marked `TIMEOUT` and exit non-zero).
