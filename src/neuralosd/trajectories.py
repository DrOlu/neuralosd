"""Write-trajectory evaluation — the plan → apply → undo state machine as data.

neuralosd writes are not open-ended agent actions; they are a journaled state
machine (`write_journal.jsonl`). A trajectory eval reads those rows and checks
that every transition is legal, that no plan was applied twice, and that
outcome-verification rows are consistent — independent of the write probe's
own return value.

    (none) --plan--> planned --apply--> applied --undo--> undone
                         |                   |
                         +--expire--> expired +--apply (after undo)--> applied

`verify` rows record the declared outcome-verification hook (phase apply/undo);
`error` rows record a failed probe call that did not transition state.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

TRAJECTORY_VERSION = 1
_TERMINAL_OPS = {"apply": "applied", "undo": "undone", "expire": "expired"}


def validate_journal_rows(rows: Iterable[Dict[str, Any]]) -> List[str]:
    """Return human-readable violations for a write journal."""
    violations: List[str] = []
    rows = list(rows or [])
    states: Dict[str, Optional[str]] = {}
    seen_plan: set = set()
    verify_seen: List[Dict[str, Any]] = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            violations.append(f"row {i}: not an object")
            continue
        plan_id = row.get("plan_id")
        if not isinstance(plan_id, str) or not plan_id:
            violations.append(f"row {i}: missing plan_id")
            continue
        op = row.get("op")
        state = states.get(plan_id)
        if op == "plan":
            # An EXPIRED plan may be legitimately re-minted (new plan row);
            # any other repeated plan is a duplicate/illegal transition.
            if state not in (None, "expired"):
                violations.append(
                    f"row {i}: duplicate plan for {plan_id} in state "
                    f"{state}")
            elif state is None and plan_id in seen_plan:
                violations.append(
                    f"row {i}: duplicate plan row for {plan_id}")
            seen_plan.add(plan_id)
            states[plan_id] = "planned"
        elif op == "apply":
            if plan_id not in seen_plan:
                violations.append(
                    f"row {i}: apply for {plan_id} without a plan")
            elif state not in ("planned", "undone"):
                violations.append(
                    f"row {i}: illegal apply for {plan_id} from state "
                    f"{state or 'none'}")
            states[plan_id] = "applied"
        elif op == "undo":
            if state != "applied":
                violations.append(
                    f"row {i}: illegal undo for {plan_id} from state "
                    f"{state or 'none'}")
            states[plan_id] = "undone"
        elif op == "expire":
            if state != "planned":
                violations.append(
                    f"row {i}: illegal expire for {plan_id} from state "
                    f"{state or 'none'}")
            states[plan_id] = "expired"
        elif op == "verify":
            phase = row.get("phase")
            if phase not in ("apply", "undo"):
                violations.append(
                    f"row {i}: verify for {plan_id} has invalid phase "
                    f"{phase!r}")
            expected_state = "applied" if phase == "apply" else "undone"
            if state != expected_state:
                violations.append(
                    f"row {i}: verify phase {phase} for {plan_id} in state "
                    f"{state or 'none'}")
            if not isinstance(row.get("ok"), bool):
                violations.append(
                    f"row {i}: verify for {plan_id} missing boolean ok")
            verify_seen.append(row)
        elif op == "error":
            # A failed probe call leaves the state untouched; it must still
            # belong to a planned/applied plan to be attributable.
            if plan_id not in seen_plan:
                violations.append(
                    f"row {i}: error row for {plan_id} without a plan")
        else:
            violations.append(f"row {i}: unknown op {op!r}")
    return violations


def evaluate_trajectories(instance_dir: str,
                          metas: Optional[Iterable[Any]] = None
                          ) -> Dict[str, Any]:
    """Validate the instance's durable write journals and declared write hooks."""
    from . import writes
    violations: List[str] = []
    rows: List[Dict[str, Any]] = []
    try:
        rows = writes.read_journal(instance_dir)
        violations.extend(validate_journal_rows(rows))
    except Exception as exc:  # noqa: BLE001 — corrupt journal is a finding
        violations.append(f"journal unreadable: {type(exc).__name__}: {exc}")
    plans: Dict[str, str] = {}
    verify_failed = 0
    verify_checked = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = row.get("plan_id")
        if row.get("op") == "verify":
            verify_checked += 1
            if not row.get("ok"):
                verify_failed += 1
        if isinstance(pid, str) and row.get("op") in (
                "plan", "apply", "undo", "expire"):
            plans[pid] = str(row.get("op"))
    probe_caps = []
    if metas is not None:
        for m in metas:
            if not getattr(m, "write", False):
                continue
            probe_caps.append({
                "probe": getattr(m, "name", "?"),
                "undo": bool(getattr(m, "undo", None)),
                "preflight": bool(getattr(m, "preflight", None)),
                "verify": bool(getattr(m, "verify", None)),
                "require_ticket": bool(getattr(m, "require_ticket", False)),
            })
    return {
        "version": TRAJECTORY_VERSION,
        "journal_rows": len(rows),
        "plans": len({r.get("plan_id") for r in rows
                      if isinstance(r, dict) and r.get("plan_id")}),
        "verify_rows": verify_checked,
        "verify_failed": verify_failed,
        "write_probes": probe_caps,
        "violations": violations,
        "ok": not violations and verify_failed == 0,
    }


def trajectory_summary_line(report: Dict[str, Any]) -> str:
    return (f"trajectories: {report.get('plans', 0)} plan(s), "
            f"{report.get('journal_rows', 0)} row(s), "
            f"{len(report.get('violations') or [])} violation(s)"
            + (f", {report.get('verify_failed')} verification failure(s)"
               if report.get("verify_failed") else ""))
