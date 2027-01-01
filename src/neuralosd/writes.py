"""Write probes (v3.11.14) — named, journaled, reversible side effects.

A probe declared `write=True` changes a system. `ask` never executes it: the
router mints a deterministic PLAN and returns a pending confirmation. The
confirmation APPLIES the plan once, inside a daily cap, and journals every
transition. A write probe may declare `undo=` — the callable that reverses one
applied target — so an operator can undo a specific apply, never "the last
write".

The journal is the durable state machine (one JSONL row per transition), so
every decision below is derived from it, never from process memory:

    (none) --plan--> PLANNED --apply--> APPLIED --undo--> UNDONE
                                              |
                                              +---- apply ---+

Illegal transitions are refused BY NAME. A plan is one-shot: a replayed apply
is refused while it is APPLIED. An UNDONE plan may be applied again — that is a
deliberate re-grant after a rollback, not a duplicate.

What the journal stores, and what it must never store:

* the plan row carries the probe, a digest of the arguments and a MASKED copy
  (an email in a provisioning plan is PII, and a journal is not a response);
* the raw arguments never leave the pending confirmation, which lives for at
  most the confirmation TTL and never touches disk;
* the apply row carries the returned `_target` and a MASKED result — enough to
  undo a specific object, never a credential or a payload.

Concurrency: one in-process lock per instance directory makes plan/apply/undo
serial within one process. The journal append is fsynced, and a torn trailing
line (a crash mid-append) is tolerated on read; damage anywhere else refuses
rather than deriving state from a partial history.
"""
import hashlib
import inspect
import json
import os
import re
import threading
import time
from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import risk as _risk
from . import throttle as _throttle

# The legal transitions, one table shared by the guard and the error text.
LEGAL: Dict[Optional[str], Tuple[str, ...]] = {
    None: ("plan",),
    "planned": ("apply",),
    "applied": ("undo",),
    "undone": ("apply",),
}

STATE_OF = {"plan": "planned", "apply": "applied", "undo": "undone",
             "expire": "expired"}

# Exception rows are sinks: a file by default, plus any registered sink
# (ServiceNow, Jira, Slack, a webhook). A sink never breaks the write path.
_SINKS: List[Callable] = []


def add_sink(sink: Callable) -> None:
    _SINKS.append(sink)


def set_sinks(sinks: Iterable[Callable]) -> None:
    _SINKS[:] = list(sinks)

_LOCKS: Dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class WriteRefused(Exception):
    """A write transition the journal does not allow.

    `reason` is a bare token a client can branch on; the message is prose.
    """

    def __init__(self, message: str, reason: str = "write_refused"):
        self.reason = reason
        super().__init__(message)


def _lock_for(instance_dir: str) -> threading.Lock:
    key = os.path.normcase(os.path.realpath(os.path.abspath(instance_dir)))
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


def journal_path(instance_dir: str) -> str:
    return os.path.join(instance_dir, "write_journal.jsonl")


def exceptions_path(instance_dir: str) -> str:
    return os.path.join(instance_dir, "write_exceptions.jsonl")


def freeze_path(instance_dir: str) -> str:
    return os.path.join(instance_dir, "write_freeze")


def max_per_day() -> int:
    """The daily apply ceiling, in code. 0 disables the cap."""
    try:
        return max(0, int(os.environ.get("NEURALOSD_MAX_WRITES_PER_DAY", "25")))
    except ValueError:
        return 25


def plan_ttl() -> int:
    """Seconds a PLANNED plan stays approvable. 0 disables expiry."""
    try:
        return max(0, int(os.environ.get("NEURALOSD_PLAN_TTL", "0")))
    except ValueError:
        return 0


def plan_expires_at(rows: Iterable[Dict[str, Any]],
                    plan_id: str) -> Optional[float]:
    ttl = plan_ttl()
    if not ttl:
        return None
    expiry = None
    for row in rows:
        if row.get("plan_id") == plan_id and row.get("op") == "plan":
            expiry = float(row.get("ts") or 0) + ttl
    return expiry


def is_frozen(instance_dir: str) -> bool:
    """A change freeze is a FILE (ops controls it) or an env flag."""
    if os.path.exists(freeze_path(instance_dir)):
        return True
    return os.environ.get("NEURALOSD_WRITE_FREEZE", "").strip().lower() in (
        "1", "true", "yes", "on")


def plan_id_for(probe_name: str, args: Dict[str, Any]) -> str:
    """Deterministic: the same request names the same plan, never a second."""
    blob = json.dumps({"probe": probe_name, "args": args}, sort_keys=True,
                      default=str, ensure_ascii=False)
    return "plan-" + hashlib.sha1(blob.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]


def _mask(value: Any) -> Any:
    """Journal rows are storage, so they are masked at write time.

    Imported lazily: router imports this module, and a module-level import
    would close the cycle.
    """
    try:
        from .router import mask_pii
        return mask_pii(value)
    except Exception:      # masking must never break a journal write
        return value


def _append(path: str, row: Dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def read_journal(instance_dir: str) -> List[Dict[str, Any]]:
    """Every committed row; a torn trailing line (a crash) is ignored."""
    path = journal_path(instance_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return []
    rows: List[Dict[str, Any]] = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            # Torn tail is normal; damage in the middle means lost state.
            if any(l.strip() for l in lines[i + 1:]):
                raise WriteRefused(
                    f"write journal is corrupt at line {i + 1} and more "
                    f"rows follow it — refusing to derive state from a "
                    f"partial history", "write_journal_corrupt")
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def state_of(rows: Iterable[Dict[str, Any]], plan_id: str,
             now: Optional[float] = None,
             ttl: Optional[int] = None) -> Optional[str]:
    """The plan's last transition; an old PLANNED plan reads as EXPIRED.

    A plan is a human promise about a change at a point in time. One that sat
    unapproved past `NEURALOSD_PLAN_TTL` is no longer the plan anyone reviewed.
    """
    state = None
    last_ts = None
    for row in rows:
        if row.get("plan_id") != plan_id:
            continue
        op = str(row.get("op"))
        if op in STATE_OF:
            state = STATE_OF[op]
            last_ts = row.get("ts")
    if state == "planned":
        ttl = plan_ttl() if ttl is None else ttl
        if ttl and last_ts is not None \
                and (now if now is not None else time.time()) - last_ts > ttl:
            return "expired"
    return state


def amount_used(rows: Iterable[Dict[str, Any]],
                risk_class: Optional[str] = None):
    """The APPLIED money total, per risk class when one is named."""
    total = _risk.money(0)
    for row in rows:
        if row.get("op") != "apply":
            continue
        if risk_class is not None and row.get("risk_class") != risk_class:
            continue
        amount = _risk.money(row.get("amount"))
        if amount is not None:
            total += amount
    return total


def _count_today(rows: Iterable[Dict[str, Any]]) -> int:
    today = date.today().isoformat()
    return sum(1 for r in rows
               if r.get("op") == "apply" and r.get("day") == today)


def _mask_text(text: str) -> str:
    """Mask credentials AND PII shapes in a free-text journal/response field."""
    try:
        from .router import _mask_storage_value
        return _mask_storage_value(str(text))
    except Exception:  # noqa: BLE001 — masking cannot break verification
        return str(text)


def _verify_outcome(meta, args: Dict[str, Any], target: Any, result: Any,
                    phase: str):
    """Run the probe's declared outcome verifier, if any.

    The verifier checks the REAL end state after an apply or undo — it is
    independent evidence about the side effect, not a re-read of the probe's
    return value. Only parameters the callable actually accepts are passed:
    declared args plus `target`, `result`, `phase` ("apply"|"undo") and
    `expected` ("applied"|"reverted"). Returns None when no verifier is
    declared, else {checked, ok, phase, reason?}.
    """
    fn = getattr(meta, "verify", None)
    if fn is None:
        return None
    payload = dict(args or {})
    payload.update({
        "target": target,
        "result": result,
        "phase": phase,
        "expected": "reverted" if phase == "undo" else "applied",
    })
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is None:
        kwargs = payload
    elif any(p.kind == inspect.Parameter.VAR_KEYWORD
             for p in sig.parameters.values()):
        kwargs = payload
    else:
        kwargs = {k: v for k, v in payload.items()
                  if k in sig.parameters}
    try:
        out = fn(**kwargs)
    except Exception as exc:  # noqa: BLE001 — verification failure is data
        return {"checked": True, "ok": False, "phase": phase,
                "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
    reason = None
    if isinstance(out, dict):
        from .oracles import error_message
        if "ok" in out:
            ok = bool(out.get("ok"))
        elif "verified" in out:
            ok = bool(out.get("verified"))
        else:
            ok = not bool(error_message(out.get("error")))
        reason = out.get("reason") or out.get("detail") or out.get("error")
    else:
        ok = bool(out)
    res = {"checked": True, "ok": bool(ok), "phase": phase}
    if reason:
        res["reason"] = _mask_text(str(reason)[:300])
    elif not ok:
        res["reason"] = "outcome verifier returned false"
    return res


def _record_verification(instance_dir: str, plan_id: str, meta,
                         args: Dict[str, Any], target: Any, phase: str,
                         verification: Optional[Dict[str, Any]]) -> None:
    if verification is None:
        return
    _append(journal_path(instance_dir),
            {"op": "verify", "plan_id": plan_id, "probe": meta.name,
             "phase": phase, "ok": bool(verification.get("ok")),
             "reason": verification.get("reason"),
             "target": _mask(target), "ts": time.time()})
    if not verification.get("ok"):
        record_exception(
            instance_dir, plan_id, meta.name,
            _mask_text(f"outcome verification failed after {phase}: "
                       f"{verification.get('reason') or 'no detail'}"),
            phase=phase, args=_mask(dict(args or {})),
            verification={k: v for k, v in verification.items()
                          if k != "target"})


def _policy(question: str, probe_name: str, args: Dict[str, Any],
            hooks: Iterable[Callable]) -> Optional[str]:
    for hook in hooks or ():
        try:
            verdict = hook(question, probe_name, dict(args))
        except Exception:      # fail CLOSED: a broken hook refuses the write
            return "policy_error"
        if verdict:
            return str(verdict)
    return None


def _ticket_reference(args: Dict[str, Any], question: str) -> Optional[str]:
    """The change/incident reference for a require_ticket write.

    Accepted from an argument whose name names a ticket/change/incident
    (ticket, ticket_id, change_id, incident, ...) or from the question text
    (CHG-1234, INC0123456, REQ-..., TKT-..., RITM...).
    """
    for key, value in (args or {}).items():
        low = str(key).lower()
        if any(w in low for w in ("ticket", "change", "incident")) and \
                value not in (None, ""):
            return str(value)
    m = re.search(r"\b(?:CHG|INC|REQ|TKT|RITM|PRJ|CR)[- ]?\d+\b",
                  str(question or ""), re.I)
    return m.group(0) if m else None


def record_exception(instance_dir: str, plan_id: str, probe_name: str,
                     reason: str, **extra: Any) -> Dict[str, Any]:
    """A refused transition is QUEUED, never retried.

    The row is what an exception queue (ServiceNow, Jira, a file tail) picks
    up: why it was refused and what was proposed, with no payload executed.
    """
    row = {"op": "exception", "plan_id": plan_id, "probe": probe_name,
           "reason": reason, "ts": time.time()}
    row.update(extra)
    _append(exceptions_path(instance_dir), row)
    for sink in list(_SINKS):
        try:
            sink(dict(row))
        except Exception:      # a sink cannot break the write path
            pass
    return row


def ack_exception(instance_dir: str, plan_id: str, by: str = "",
                  note: str = "") -> Dict[str, Any]:
    """Acknowledge one exception row; `--exceptions` then shows it closed."""
    row = {"op": "ack", "plan_id": plan_id, "by": by, "note": note,
           "ts": time.time()}
    _append(exceptions_path(instance_dir), row)
    return row


def open_exceptions(instance_dir: str) -> List[Dict[str, Any]]:
    """Unacknowledged exception rows: what a team still has to handle.

    An ack only covers exceptions recorded up to the ack's timestamp, so a
    later refusal for the same plan_id reopens the queue instead of being
    hidden by an old acknowledgement.
    """
    rows = exceptions(instance_dir)
    acked: Dict[str, float] = {}
    for r in rows:
        if r.get("op") == "ack":
            pid = r.get("plan_id")
            acked[pid] = max(acked.get(pid, 0.0), float(r.get("ts") or 0.0))
    out = []
    for r in rows:
        if r.get("op") == "ack":
            continue
        pid = r.get("plan_id")
        if pid in acked and float(r.get("ts") or 0.0) <= acked[pid]:
            continue
        out.append(r)
    return out


def gc_plans(instance_dir: str, now: Optional[float] = None) -> int:
    """Mark stale PLANNED plans EXPIRED. A plan is a promise with a date."""
    ttl = plan_ttl()
    if not ttl:
        return 0
    now = now if now is not None else time.time()
    with _lock_for(instance_dir):
        rows = read_journal(instance_dir)
        expired = 0
        for plan_id in {r.get("plan_id") for r in rows if r.get("plan_id")}:
            if state_of(rows, plan_id, now=now, ttl=ttl) != "expired":
                continue
            last_op = None
            plan = None
            for r in rows:
                if r.get("plan_id") != plan_id:
                    continue
                last_op = r.get("op")
                if r.get("op") == "plan":
                    plan = r
            # Already journalled as expired: emitting another expire row on
            # every gc call duplicated the transition forever.
            if last_op == "expire" or plan is None:
                continue
            if float(plan.get("ts") or 0) + ttl <= now:
                _append(journal_path(instance_dir),
                        {"op": "expire", "plan_id": plan_id,
                         "probe": plan.get("probe"), "ts": now})
                expired += 1
        return expired


def plan_diff(instance_dir: str, plan_id: str) -> Dict[str, Any]:
    """One plan's risk class, amount, checks and masked before/after."""
    rows = read_journal(instance_dir)
    plan = None
    for r in rows:
        if r.get("plan_id") == plan_id and r.get("op") == "plan":
            plan = r
    if plan is None:
        raise WriteRefused(f"no plan {plan_id!r}", "write_unplanned")
    return {"plan_id": plan_id, "probe": plan.get("probe"),
            "state": state_of(rows, plan_id),
            "risk_class": plan.get("risk_class"),
            "amount": plan.get("amount"),
            "checks": plan.get("checks") or [],
            "diff": plan.get("diff") or []}


def plan(meta, args: Dict[str, Any], instance_dir: str, question: str = "",
         policy_hooks: Iterable[Callable] = ()) -> Dict[str, Any]:
    """Mint (or re-mint) the plan for one write probe. Nothing fires.

    The per-instance lock makes the state check and the plan append one step:
    two threads planning the same request used to both read "no plan" and append
    two plan rows.
    """
    from .probe import normalize_args

    if not getattr(meta, "write", False):
        raise WriteRefused(f"probe {meta.name!r} is not a write probe",
                           "write_illegal")
    args, errors = normalize_args(meta, args)
    if errors:
        raise WriteRefused("; ".join(errors), "invalid_arguments")
    masked_args = _mask(dict(args))
    if _risk.requires_ticket(meta) and not _ticket_reference(args, question):
        record_exception(instance_dir, plan_id_for(meta.name, args),
                         meta.name, "ticket reference required",
                         args=masked_args)
        raise WriteRefused(
            "this write requires a change/incident ticket reference — pass "
            "a ticket argument or name a CHG/INC/REQ/TKT id in the question",
            "write_ticket_required")

    with _lock_for(instance_dir):
        plan_id = plan_id_for(meta.name, args)
        rows = read_journal(instance_dir)
        state = state_of(rows, plan_id)
        masked = _mask(dict(args))
        if state in ("planned", "applied", "undone"):
            # Re-minting an existing plan must return the SAME risk metadata;
            # an early return without it made a re-plan look unclassified.
            row = {}
            for r in rows:
                if r.get("plan_id") == plan_id and r.get("op") == "plan":
                    row = r
            return {"plan_id": plan_id, "state": state, "probe": meta.name,
                    "args": masked,
                    "risk_class": row.get("risk_class"),
                    "amount": row.get("amount"),
                    "checks": row.get("checks") or [],
                    "diff": row.get("diff") or []}
        if is_frozen(instance_dir):
            record_exception(instance_dir, plan_id, meta.name,
                             "change freeze", args=masked)
            raise WriteRefused(
                "change freeze is on — planning new writes is refused",
                "write_frozen")
        verdict = _policy(question, meta.name, args, policy_hooks)
        if verdict:
            record_exception(instance_dir, plan_id, meta.name, verdict,
                             args=masked)
            raise WriteRefused(verdict, "write_refused")

        # Risk policy: a read-only preflight, an amount ceiling and a
        # before/after diff. A refused preflight is queued, never retried.
        try:
            checks = _risk.preflight(meta, args)
            amount = _risk.amount_of(meta, args)
            _risk.assert_within(
                meta, amount,
                amount_used(rows, getattr(meta, "risk_class", None)))
        except _risk.RiskRefused as exc:
            record_exception(instance_dir, plan_id, meta.name, str(exc),
                             args=masked, risk_class=getattr(
                                 meta, "risk_class", None))
            raise WriteRefused(str(exc), exc.reason)

        _append(journal_path(instance_dir),
                {"op": "plan", "plan_id": plan_id, "probe": meta.name,
                 "args": masked, "ts": time.time(),
                 "risk_class": getattr(meta, "risk_class", None),
                 "amount": None if amount is None else str(amount),
                 "checks": checks.get("checks") or [],
                 "before": _risk._clean(meta, checks.get("before")),
                 "after": _risk._clean(meta, checks.get("after")),
                 "diff": _risk.diff(checks.get("before"),
                                    checks.get("after"))})
        return {"plan_id": plan_id, "state": "planned", "probe": meta.name,
                "args": masked, "risk_class": getattr(meta, "risk_class",
                                                     None),
                "amount": None if amount is None else str(amount),
                "checks": checks.get("checks") or [],
                "diff": _risk.diff(checks.get("before"),
                                   checks.get("after"))}


def apply(meta, args: Dict[str, Any], instance_dir: str,
          plan_id: Optional[str] = None, question: str = "",
          policy_hooks: Iterable[Callable] = (),
          operator: str = "agent") -> Dict[str, Any]:
    """Apply a PLANNED plan once. The effect fires before the claim."""
    if not getattr(meta, "write", False):
        raise WriteRefused(f"probe {meta.name!r} is not a write probe",
                           "write_illegal")
    from .probe import normalize_args
    args, errors = normalize_args(meta, args)
    if errors:
        raise WriteRefused("; ".join(errors), "invalid_arguments")
    with _lock_for(instance_dir):
        computed = plan_id_for(meta.name, args)
        if plan_id and plan_id != computed:
            # The arguments changed between the plan and the confirmation:
            # applying them would fire an action no human ever reviewed.
            raise WriteRefused(
                f"plan {plan_id!r} does not match the confirmed arguments",
                "write_illegal")
        plan_id = computed
        rows = read_journal(instance_dir)
        state = state_of(rows, plan_id)
        if state is None:
            raise WriteRefused(
                f"no plan {plan_id!r} — run the plan first", "write_unplanned")
        if state == "applied":
            raise WriteRefused(
                f"plan {plan_id!r} is APPLIED — re-applying would fire "
                f"the action twice", "write_duplicate")
        if state == "expired":
            record_exception(instance_dir, plan_id, meta.name,
                             "plan expired before approval",
                             args=_mask(dict(args)))
            raise WriteRefused(
                f"plan {plan_id!r} EXPIRED — plan it again", "write_expired")
        if state not in ("planned", "undone"):
            raise WriteRefused(
                f"plan {plan_id!r} is {state.upper()} — apply refused",
                "write_illegal")
        if _risk.requires_ticket(meta) and not _ticket_reference(
                args, question):
            record_exception(instance_dir, plan_id, meta.name,
                             "ticket reference required",
                             args=_mask(dict(args)))
            raise WriteRefused(
                "this write requires a change/incident ticket reference",
                "write_ticket_required")
        if is_frozen(instance_dir):
            record_exception(instance_dir, plan_id, meta.name, "change freeze",
                             args=_mask(dict(args)))
            raise WriteRefused(
                "change freeze is on — applying is refused", "write_frozen")
        cap = max_per_day()
        if cap and _count_today(rows) >= cap:
            record_exception(instance_dir, plan_id, meta.name,
                             "daily apply cap reached", args=_mask(dict(args)))
            raise WriteRefused(
                f"daily apply cap reached ({cap}) — queued, not retried",
                "write_capped")
        amount = _risk.amount_of(meta, args)
        try:
            _risk.assert_within(
                meta, amount,
                amount_used(rows, getattr(meta, "risk_class", None)))
        except _risk.RiskRefused as exc:
            record_exception(instance_dir, plan_id, meta.name, str(exc),
                             args=_mask(dict(args)),
                             risk_class=getattr(meta, "risk_class", None))
            raise WriteRefused(str(exc), exc.reason)
        if getattr(meta, "target_rate", None):
            try:
                _throttle.guard(
                    instance_dir,
                    getattr(meta, "target_name", None) or meta.name,
                    meta.target_rate, getattr(meta, "target_burst", None),
                    max_wait=0.0)
            except _throttle.ThrottleRefused as exc:
                record_exception(instance_dir, plan_id, meta.name, str(exc),
                                 args=_mask(dict(args)))
                raise WriteRefused(str(exc), exc.reason)
        verdict = _policy(question, meta.name, args, policy_hooks)
        if verdict:
            record_exception(instance_dir, plan_id, meta.name, verdict,
                             args=_mask(dict(args)))
            raise WriteRefused(verdict, "write_refused")

        try:
            result = meta.function(**args)
        except Exception as exc:  # noqa: BLE001 — journaled, retryable
            _append(journal_path(instance_dir),
                    {"op": "error", "plan_id": plan_id, "probe": meta.name,
                     "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                     "ts": time.time()})
            return {"error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    "plan_id": plan_id, "state": state, "probe": meta.name}

        from .oracles import result_error_message
        result_err = result_error_message(result)
        if result_err:
            err = result_err[:300]
            _append(journal_path(instance_dir),
                    {"op": "error", "plan_id": plan_id, "probe": meta.name,
                     "error": err, "ts": time.time()})
            return {"error": err, "plan_id": plan_id, "state": state,
                    "probe": meta.name}
        target = result.get("_target") if isinstance(result, dict) else None
        _append(journal_path(instance_dir),
                {"op": "apply", "plan_id": plan_id, "probe": meta.name,
                 "target": target, "args": _mask(dict(args)),
                 "result": _mask(result),
                 "operator": operator, "ts": time.time(),
                 "day": date.today().isoformat(),
                 "risk_class": getattr(meta, "risk_class", None),
                 "amount": None if amount is None else str(amount)})
        verification = _verify_outcome(meta, args, target, result, "apply")
        _record_verification(instance_dir, plan_id, meta, args, target,
                             "apply", verification)
        out = {"applied": True, "plan_id": plan_id, "state": "applied",
               "probe": meta.name, "target": target, "result": result}
        if verification is not None:
            out["verification"] = verification
        return out


def undo(meta, instance_dir: str, plan_id: str, reason: str = "",
         operator: str = "agent") -> Dict[str, Any]:
    """Reverse one APPLIED plan through the probe's declared `undo` callable."""
    if not getattr(meta, "write", False):
        raise WriteRefused(f"probe {meta.name!r} is not a write probe",
                           "write_illegal")
    with _lock_for(instance_dir):
        rows = read_journal(instance_dir)
        state = state_of(rows, plan_id)
        if state != "applied":
            raise WriteRefused(
                f"plan {plan_id!r} is {(state or 'unknown').upper()} — "
                f"only an APPLIED plan can be undone", "write_illegal")
        applied = None
        for row in rows:
            if row.get("plan_id") == plan_id and row.get("op") == "apply":
                applied = row
        if applied is None:          # defensive: state says applied
            raise WriteRefused(f"no apply row for {plan_id!r}", "write_illegal")
        undo_fn = getattr(meta, "undo", None)
        if undo_fn is None:
            raise WriteRefused(
                f"probe {meta.name!r} does not declare an undo — the "
                f"target cannot be reversed", "write_not_reversible")
        target = applied.get("target")
        if not target:
            raise WriteRefused(
                f"plan {plan_id!r} recorded no target — nothing to reverse",
                "write_no_target")

        undo_args = dict(applied.get("args") or {})
        if not undo_args:
            for row in rows:
                if row.get("plan_id") == plan_id and row.get("op") == "plan":
                    undo_args = dict(row.get("args") or {})
        try:
            undo_fn(target, reason)
        except Exception as exc:  # noqa: BLE001 — journaled, state stays applied
            _append(journal_path(instance_dir),
                    {"op": "error", "phase": "undo", "plan_id": plan_id,
                     "probe": meta.name,
                     "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                     "ts": time.time()})
            return {"error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    "undone": False, "plan_id": plan_id, "state": state,
                    "probe": meta.name}
        _append(journal_path(instance_dir),
                {"op": "undo", "plan_id": plan_id, "probe": meta.name,
                 "target": target, "reason": reason, "operator": operator,
                 "ts": time.time()})
        verification = _verify_outcome(meta, undo_args, target, None, "undo")
        _record_verification(instance_dir, plan_id, meta, undo_args, target,
                             "undo", verification)
        # A human override is a bank candidate with the before/after. It is
        # captured, never promoted here: `feedback --apply` still reviews it.
        try:
            from . import shadows
            shadows.capture_override(
                instance_dir, plan_id=plan_id, probe=meta.name,
                before={"target": target}, after=None, by=operator,
                reason=reason)
        except Exception:      # capture cannot break the undo
            pass
        out = {"undone": True, "plan_id": plan_id, "state": "undone",
               "probe": meta.name, "target": target}
        if verification is not None:
            out["verification"] = verification
        return out


def list_plans(instance_dir: str) -> List[Dict[str, Any]]:
    """One row per plan: its last state and its recorded target."""
    rows = read_journal(instance_dir)
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        plan_id = row.get("plan_id")
        if not plan_id:
            continue
        entry = out.setdefault(plan_id, {"plan_id": plan_id,
                                        "probe": row.get("probe"),
                                        "state": None, "target": None,
                                        "risk_class": None, "amount": None})
        state = STATE_OF.get(str(row.get("op")))
        if state:
            entry["state"] = state
        if row.get("target"):
            entry["target"] = row["target"]
        if row.get("risk_class") is not None:
            entry["risk_class"] = row["risk_class"]
        if row.get("amount") is not None:
            entry["amount"] = row["amount"]
    # Reflect TTL expiry exactly as state_of/apply do, rather than showing
    # a stale "planned" for a plan that can no longer be applied.
    for plan_id, entry in out.items():
        entry["state"] = state_of(rows, plan_id)
    return list(out.values())


def exceptions(instance_dir: str) -> List[Dict[str, Any]]:
    """Refused transitions, tolerating a torn trailing append."""
    path = exceptions_path(instance_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return []
    rows: List[Dict[str, Any]] = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            # A torn tail is a crash mid-append; damage elsewhere is not
            # something a "list the exceptions" command may silently drop.
            if any(l.strip() for l in lines[i + 1:]):
                raise WriteRefused(
                    f"exception queue is corrupt at line {i + 1}",
                    "write_journal_corrupt")
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows
