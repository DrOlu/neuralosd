# Operations

The evidence and the controls around an instance: metrics, retention, backup,
migration, CDC and bounded flows.

## Metrics

```sh
neuralosd metrics
neuralosd metrics --url http://127.0.0.1:8080 --api-key "$KEY"
```

Every ask, refusal (by reason), write plan (by state), write exception and ask
latency is counted. `GET /v1/metrics` serves the same document in Prometheus
text format; `GET /v1/instances/<instance>/metrics` serves the per-instance view.

## Retention and export

```sh
neuralosd audit --export out.jsonl --since 2026-01-01
neuralosd audit --prune --older-than 90 --apply
```

Row ledgers (`ask_audit.jsonl`, `write_journal.jsonl`,
`write_exceptions.jsonl`) are pruned by row. The hash-chained `audit.jsonl` is
never pruned row by row — that breaks the chain — it is archived **whole** into
`audit_archive/` and a `chain_break` row records the archive file.

Every exported row carries the engine version, the model version
(`NEURALOSD_MODEL_VERSION`) and the weights digest
(`NEURALOSD_WEIGHTS_SHA256`).

## Backup, restore, migrate

```sh
neuralosd backup --instance-dir ./fin --out fin.tar.gz
neuralosd backup --instance-dir ./fin --verify fin.tar.gz
neuralosd restore --file fin.tar.gz --instance-dir ./fin-restored
neuralosd migrate --instance-dir ./fin
```

The tarball carries a manifest with a SHA-256 per file; restore verifies every
file **before** writing and refuses a non-empty target unless `--force`. Migration
reads `state.json`'s schema version: a newer one is refused by name, a fresh one
is stamped with the current version.

## CDC

```sh
neuralosd cdc --instance-dir ./fin --db sqlite:///fin.db \
  --table invoices --watermark updated_at --once
```

Polls rows above a stored watermark, prints them, and advances the watermark only
after they are handed back. The table and column come from the flow definition;
values are bound.

## Bounded flows

```json
{"name": "ap_invoice", "steps": [
  {"ask": "open invoices for vendor acme"},
  {"write": "create_invoice", "args": {"amount": 400}, "apply": true}
]}
```

```sh
neuralosd flow --instance-dir ./fin --file ap_invoice.json
```

Every step is a named capability; a write is applied only when the caller's
`approve(plan_id)` returns true, and the flow stops at the first failure unless
`on_failure` says continue. Steps are capped by `max_steps`.
