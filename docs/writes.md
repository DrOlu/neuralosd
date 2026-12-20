# Write probes

A read probe answers a question. A **write probe** changes a system — grants an
app, creates an account, opens a ticket. neuralosd treats it as a different
kind of capability: `ask` never executes one. It mints a **plan** and returns a
pending confirmation. The confirmation applies the plan **once**, inside a daily
cap, and every transition is journaled.

There is no generic write tool and no free-form SQL/shell. A write is always a
named probe with caged arguments. That is the feature, not a limitation.

## Declaring one

```python
from neuralosd import probe
from neuralosd.probe import enum_arg, pattern_arg

@probe(
    description="Plan a user's app access. Validates, detects existing access "
                "and returns the exact change. Writes nothing.",
    triggers=["plan app access", "check access before provisioning"],
    args={"email": pattern_arg(r"^([^@\s]+@[^@\s]+\.[a-z]{2,})$"),
          "app": enum_arg(["crm", "finance", "email"]),
          "role": enum_arg(["reader", "editor", "user"])})
def plan_user_access(email, app, role):
    return provisioning.plan_user(email, app, role)

@probe(
    description="Provision access from an approved change ticket. Requires "
                "human confirmation.",
    triggers=["provision app access", "grant app access"],
    args={"plan_id": pattern_arg(r"^(plan-[0-9a-f]{12})$"),
          "change_ticket": pattern_arg(r"^(CHG[0-9]{7})$")},
    confirm=True,
    write=True,
    undo=provisioning.revoke_access,
    verify=provisioning.check_access_state)
def apply_user_access(plan_id, change_ticket):
    return provisioning.apply_plan(plan_id, change_ticket)
```

* `write=True` — the router never executes it on `ask`.
* `confirm=True` — the pending confirmation is a first-class HITL token.
* `undo=` — the callable that reverses one applied target. A write without
  one is journaled but reported as not reversible.
* `verify=` — optional **outcome verification** callable. It runs after apply
  and after undo with the declared args plus `target`, `result`, `phase`
  (`"apply"`/`"undo"`) and `expected` (`"applied"`/`"reverted"`); only
  parameters it accepts are passed. Return truthy / `{"ok": bool, "reason": str}`.
  The receipt is journaled as a `verify` row; a false/exception result does not
  undo the already-fired side effect but is queued in `write_exceptions.jsonl`
  and exposed under `write.verification` (text is PII/credential masked).

The probe function returns a dict. Include `"_target"` (an id string) so the
journal can reverse **that specific object** later, never "the last write".

## Classic `needle_menu.json` instances

A pre-neuralosd instance can declare the same capability in its menu entry:

```json
{
  "name": "create_user",
  "triggers": ["create user"],
  "parameters": {"type": "object", "properties": {}},
  "write": true,
  "undo": "revoke_user",
  "verify": "verify_user_disabled",
  "preflight": "check_user",
  "risk_class": "master_data"
}
```

`undo`, `verify` and `preflight` name functions in the instance's
`bridge.py`/`instance.py`. The adapter lifts `write`, `undo`, `verify`,
`preflight`, `risk_class`, `amount_arg`, `max_amount`, `daily_amount`,
`require_ticket`, `target_rate` and `target_burst` into the probe, so a classic
create-user probe stops running on a plain question.

## Read questions cannot reach a write probe

A write capability is a candidate only when the question is **action-shaped**: a
wh-word, `find`, `list`, `show` or `count` opening makes it a read, and an action
verb in the first five words makes it an action. "Health check" and "find user"
cannot hit `create_user` by trigger overlap.

## The journal

`write_journal.jsonl` in the instance directory is the durable state machine:

```
(none) --plan--> PLANNED --apply--> APPLIED --undo--> UNDONE
                                           |
                                           +---- apply ---+
```

* A plan is **deterministic**: the same probe and arguments name the same
  `plan-…` id, so asking twice returns the same plan, not a second one.
* Apply is **one-shot**. A replayed apply is refused while the plan is
  APPLIED, and `ask` itself refuses `write_duplicate` for an applied plan —
  a confirmation that could only end in a refusal is never minted.
* An UNDONE plan may be applied again — a deliberate re-grant after rollback.
  Undo reverses the **newest** apply's target, and is allowed during a change
  freeze: remediation is not a new change.

The journal stores a **masked** copy of the plan arguments, the apply result,
verify reasons and exception messages. The raw arguments never leave the
pending confirmation, which is in-memory and expires with its token.
`neuralosd eval` validates these rows as write-trajectory evals (`op` order,
one-shot apply, verify phases, no illegal transitions).

## Refusals, in code

| Token | When |
|---|---|
| `invalid_arguments` | the call does not match the probe's declaration |
| `write_unplanned` | apply with no plan |
| `write_duplicate` | a replayed apply |
| `write_illegal` | an illegal transition or changed arguments |
| `write_frozen` | a change freeze is on |
| `write_capped` | the daily apply cap is reached |
| `write_refused` | a policy hook refused |
| `write_failed` | the write probe returned an error or raised; the plan stays planned and no apply row is written |
| `write_ticket_required` | `require_ticket` is set and no change/incident reference was supplied |
| `write_not_reversible` | undo with no declared undo |
| `write_no_target` | undo with no recorded target |
| `write_journal_corrupt` | damage in the middle of the journal |

A refused apply is written to `write_exceptions.jsonl` with why it was refused
and what was proposed. It is **queued, never retried**.

`require_ticket` is enforced at both `plan` and `apply`: supply the reference
in an argument whose name names a ticket/change/incident (for example
`ticket`, `ticket_id`, `change_id`) or include a change/incident identifier
(`CHG-1234`, `INC0123456`, `REQ-…`, `TKT-…`, `RITM…`, `PRJ-…`, `CR-…`) in
the question. A write probe that raises or returns `{"error": ...}` is
journaled as an `error` transition and reported as `mode: refused` with
`refusal_reason: write_failed`; its plan is NOT marked applied and can be
retried after the failure is fixed. Policy hooks run before every execution
path (deterministic reads, confirmed probes, write plan/apply, and direct
HTTP `/probes/<name>/run`), so a hook refusal is a refusal, never a warning.

The journal and the exception queue both tolerate a torn trailing append — the
normal result of a crash mid-write. Damage anywhere else is reported as
`write_journal_corrupt`; `writes --list` and `writes --exceptions` exit with
a named error rather than a traceback.

## Caps and the kill switch

```sh
# a change freeze is a file the ops team controls
touch ./provisioning/write_freeze

# a daily ceiling, in code (0 disables it)
NEURALOSD_MAX_WRITES_PER_DAY=25 neuralosd serve --instance-dir ./provisioning

# the kill switch: every mutation, including a confirm, is refused
neuralosd serve --instance-dir ./provisioning --read-only
```

A change freeze blocks planning new writes and applying an existing plan. The
daily cap counts APPLIED rows for today. Both are enforced before the side
effect and both queue an exception instead of retrying.

## Approving

`ask` returns a pending envelope:

```json
{"mode": "pending_confirmation", "confirm_token": "…",
 "probe": "apply_user_access", "plan_id": "plan-8f3a1c02d4e5",
 "expires_in": 300}
```

Complete it over `POST /v1/confirm/<token>` on `neuralosd serve` (refused in
`--read-only`; the per-instance route
`/v1/instances/<instance>/confirm/<token>` is the same handler) or the MCP
`confirm` tool. The CLI has no confirm command: a shell cannot approve a
write. For SOX, make the approver an object — a change ticket the probe reads
and journals — rather than a free-text name.

## Operator commands

```sh
neuralosd writes --instance-dir ./provisioning --list
neuralosd writes --instance-dir ./provisioning --show plan-8f3a1c02d4e5
neuralosd writes --instance-dir ./provisioning --undo plan-8f3a1c02d4e5 \
  --reason "wrong role requested"
neuralosd writes --instance-dir ./provisioning --exceptions
```

## What it will not do

* Execute a write during `ask`, `eval --execute`, or `shapes --record`.
* Fire a write over the per-probe HTTP endpoint `/probes/{name}`.
* Retry a refused or failed write automatically.
* Mint a confirmation for a plan that already applied.
* Plan or apply a probe that is not declared `write=True`.
* Guess an argument or a target.
* Reverse a write the probe did not declare how to undo.

The journal lock is per process. Two processes serving the same instance
directory are not serialised by it; run one writer, or a shared store, before
scaling out.
