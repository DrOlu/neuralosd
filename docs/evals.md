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
      2. build eval: routing, traps, cold probe execution, paraphrase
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

## Related commands

```bash
neuralosd init --source ./sales.csv --name sales   # eval-first scaffold + gate
neuralosd golden --dir ~/neuralos-instances/sales  # replay routing + value oracles
neuralosd eval ~/neuralos-instances/sales --execute --compare --check-source
neuralosd truth --dir ./db-instance                # truth oracles
```

See [Instances](instances.md), [CLI reference](cli.md), and
[Gap loop](gaps.md).
