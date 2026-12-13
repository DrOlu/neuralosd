# Write risk and approval

A write probe declares its risk in code, not in a prompt:

```python
@probe(..., write=True, undo=revoke,
       risk_class="payment", amount_arg="amount",
       max_amount="400000", daily_amount="2000000",
       preflight=check_invoice)
```

## What the policy enforces

| Control | Behaviour |
|---|---|
| Amount ceiling | `amount > max_amount` refuses `write_amount` |
| Daily amount | APPLIED amounts for the class are summed; over `daily_amount` refuses `write_amount` |
| Daily volume | `NEURALOSD_MAX_WRITES_PER_DAY` (default 25) |
| Preflight | a READ-ONLY `preflight(args)` runs before the plan |
| Change freeze | `write_freeze` file or `NEURALOSD_WRITE_FREEZE` |
| Target rate | `target_rate`/`target_burst` token bucket — refuses instead of hammering |

A failed preflight returns `{"ok": False, "reason": "..."}` and refuses
`preflight_failed`. A refused transition is queued to `write_exceptions.jsonl`,
never retried.

## Preflight returns a diff

```python
def check_invoice(args):
    period = erp.period(args["date"])
    if period["closed"]:
        return {"ok": False, "reason": "period 2026-11 is closed"}
    vendor = erp.vendor(args["vendor"])
    return {"ok": True, "checks": ["period open", "vendor bank verified"],
            "before": {"amount": vendor["balance"]},
            "after": {"amount": vendor["balance"] - args["amount"]}}
```

The plan records the checks and a MASKED before/after; `neuralosd plan` prints the
same diff a human approves.

## Plan expiry

`NEURALOSD_PLAN_TTL` (seconds, default 0 = never) turns a stale PLANNED plan
into EXPIRED: a plan is a promise about a change at a point in time. An expired plan
must be re-planned; `neuralosd writes --gc` marks stale plans expired.

## Per-agent data identity

A role may name its own database user in `acl.json`:

```json
{"roles": {"analyst": {"data_identity": {
  "user": "svc_analyst", "secret_ref": "scrt:connectors:analyst",
  "tenant": "acme", "row_filter": {"region": ["EMEA"]}}}}}
```

```sh
neuralosd roles --instance-dir ./fin --op set --role analyst \
  --data-user svc_analyst --data-secret-ref scrt:connectors:analyst \
  --tenant acme
```

`ask --role analyst` binds the role for the duration of the ask; a bridge calls
`identity.credentials(instance_dir)` and opens the connection as that user. The secret
is a vault REFERENCE, resolved at call time, never model-facing.

## Human shadow and overrides

```sh
neuralosd shadow --instance-dir ./fin --compare-humans human_actions.jsonl
neuralosd shadow --instance-dir ./fin --candidates
```

`compare_humans` matches proposed plans to what humans actually did by plan id and
reports the differences. An undo or a `feedback bad` is captured as a bank candidate
with its before/after; `feedback --apply` still reviews it.
