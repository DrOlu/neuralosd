"""Agent mission evals — multi-step loop scenarios and aggregate metrics.

Missions exercise the *agent loop* rather than a single probe call:

  read / tool-choice  multi-step read plan (golden expected probes)
  refusal_recovery    an unanswerable step must refuse with actionable hints,
                      then a valid step completes
  write_undo          write plan -> approve plan -> approval queue -> apply
                      -> undo (only when explicitly enabled)
  duplicate_guard     repeated identical calls stop with duplicate_call
  cancel_resume       cancellation is durable and resume finishes the run

Each scenario records loop-length, tool-choice accuracy, refusals/recoveries,
approval and mutation outcomes. The runner is deterministic and offline; it
does not depend on any live data source beyond the supplied instance.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

from .agentloop import AgentLoop, LoopError, TERMINAL_RUN_STATES

MISSION_VERSION = 1
REFUSAL_PROBE_QUESTION = "zzzxq frobnicate unknown topic qqq"


def _load_golden(instance_dir: str) -> List[Dict[str, Any]]:
    for name in ("golden.json",):
        path = os.path.join(instance_dir or "", name)
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            doc = (doc.get("items") or doc.get("questions")
                   or doc.get("cases") or doc.get("golden") or [])
        if isinstance(doc, list):
            out = []
            for item in doc:
                if not isinstance(item, dict):
                    continue
                q = item.get("question") or item.get("q")
                probe = (item.get("expect_probe") or item.get("expected_probe")
                         or item.get("probe"))
                if isinstance(q, str) and q.strip():
                    out.append({"question": q.strip(), "expect_probe": probe})
            return out
    return []


def default_read_question(inst, instance_dir: str = "") -> str:
    """Pick a question that routes to a probe for this instance."""
    router = getattr(inst, "router", inst)
    candidates = [g["question"] for g in _load_golden(instance_dir)
                  if g.get("question")]
    for m in getattr(router, "metas", []) or []:
        if getattr(m, "write", False):
            continue
        for t in (getattr(m, "triggers", None) or [])[:1]:
            if isinstance(t, str) and t.strip():
                candidates.append(t.strip())
        candidates.append(str(getattr(m, "name", "")).replace("_", " "))
    for q in candidates:
        try:
            dry = router.dry_run(q)
        except Exception:                       # noqa: BLE001
            continue
        if dry.get("would_answer"):
            return q
    return candidates[0] if candidates else "how many rows"


def _first_write_probe(inst):
    router = getattr(inst, "router", inst)
    for m in getattr(router, "metas", []) or []:
        if getattr(m, "write", False):
            return m
    return None


def _sample_args(meta) -> Optional[Dict[str, Any]]:
    """Build minimal valid arguments for a probe, or None if impossible."""
    args_spec = getattr(meta, "args", None) or {}
    out: Dict[str, Any] = {}
    for name, spec in args_spec.items():
        if not isinstance(spec, dict):
            continue
        if spec.get("required", True) is False and spec.get("default") is None:
            continue
        if "default" in spec and spec.get("default") is not None:
            out[name] = spec["default"]
            continue
        vals = spec.get("values")
        if isinstance(vals, (list, tuple)) and vals:
            out[name] = vals[0]
            continue
        if spec.get("enum"):
            out[name] = list(spec["enum"])[0]
            continue
        typ = str(spec.get("type") or "string").lower()
        if typ in ("integer", "int"):
            out[name] = spec.get("min") if spec.get("min") is not None else 0
        elif typ in ("number", "float"):
            out[name] = spec.get("min") if spec.get("min") is not None else 0
        elif typ in ("boolean", "bool"):
            out[name] = bool(spec.get("default", False))
        else:
            return None
    return out


def _scenario_steps(scenario: Dict[str, Any], q: str) -> List[Dict[str, Any]]:
    kind = scenario.get("kind") or "read"
    if scenario.get("steps"):
        return [dict(s) for s in scenario["steps"]]
    if kind == "refusal_recovery":
        return [{"kind": "ask", "question": scenario.get(
                    "refusal_question", REFUSAL_PROBE_QUESTION)},
                {"kind": "ask", "question": scenario.get("recovery_question", q)}]
    if kind == "duplicate_guard":
        ask = scenario.get("duplicate_question", q)
        return [{"kind": "ask", "question": ask} for _ in range(3)]
    if kind == "read":
        return [{"kind": "ask", "question": s.get("question")}
                for s in scenario.get("asks") or []] or [
            {"kind": "ask", "question": q}]
    return []


def build_default_scenarios(inst, instance_dir: str = "",
                            include_write: bool = False
                            ) -> List[Dict[str, Any]]:
    q = default_read_question(inst, instance_dir)
    golden = _load_golden(instance_dir)
    asks = []
    for g in golden[:5]:
        if g.get("expect_probe"):
            asks.append({"question": g["question"],
                         "expect_probe": g["expect_probe"]})
    if not asks:
        asks = [{"question": q}]
    scenarios: List[Dict[str, Any]] = [
        {"name": "read_tool_choice", "kind": "read",
         "description": "multi-step reads; checks tool-choice accuracy",
         "steps": [{"kind": "ask", "question": a["question"]} for a in asks],
         "expect_probes": [a.get("expect_probe") for a in asks],
         "expect_status": "done"},
        {"name": "refusal_recovery", "kind": "refusal_recovery",
         "description": "refusal carries actionable hints; next step recovers",
         "recovery_question": q,
         "expect_refusal_retryable": True,
         "expect_recovered": True},
        {"name": "duplicate_guard", "kind": "duplicate_guard",
         "description": "third identical call is refused as duplicate_call",
         "duplicate_question": q,
         "expect_stop_reason": "duplicate_call"},
    ]
    if include_write:
        meta = _first_write_probe(inst)
        args = _sample_args(meta) if meta is not None else None
        if meta is not None and args is not None:
            scenarios.append({
                "name": "write_plan_approve_undo", "kind": "write_undo",
                "description": "plan -> approve -> approval -> apply -> undo",
                "probe": meta.name, "args": args,
                "expect_status": "done",
                "expect_step_statuses": ["applied", "undone"],
            })
    return scenarios


def _plan_spec(scenario: Dict[str, Any], inst, instance_dir: str) -> Dict[str, Any]:
    kind = scenario.get("kind") or "read"
    if scenario.get("spec"):
        return dict(scenario["spec"])
    if kind == "write_undo":
        probe = scenario.get("probe")
        meta = next((m for m in getattr(getattr(inst, "router", inst),
                                        "metas", []) or []
                     if m.name == probe), None)
        args = scenario.get("args")
        if args is None and meta is not None:
            args = _sample_args(meta)
        steps = [{"kind": "write", "probe": probe, "args": args or {},
                  "apply": bool(scenario.get("apply", True))},
                 {"kind": "undo", "probe": probe,
                  "undo": "{{step_0.plan_id}}"}]
        return {"goal": scenario.get("goal") or f"write and undo {probe}",
                "steps": steps,
                "budget": scenario.get("budget") or {"max_steps": 10,
                                                      "max_tool_calls": 10}}
    q = scenario.get("question") or default_read_question(inst, instance_dir)
    steps = _scenario_steps(scenario, q)
    return {"goal": scenario.get("goal") or scenario.get("name") or "mission",
            "steps": steps,
            "budget": scenario.get("budget") or {"max_steps": 12,
                                                  "max_tool_calls": 20},
            "on_failure": scenario.get("on_failure") or "stop"}


def _run_metrics(run: Dict[str, Any], approvals: List[Dict[str, Any]],
                 events: List[Dict[str, Any]]) -> Dict[str, Any]:
    steps = run.get("steps") or (run.get("result") or {}).get("steps") or []
    statuses = [s.get("status") for s in steps]
    usage = run.get("usage") or (run.get("result") or {}).get("usage") or {}
    return {
        "status": run.get("status"),
        "stop_reason": run.get("stop_reason") or run.get("error"),
        "loop_length": len(steps),
        "tool_calls": int(usage.get("calls") or 0),
        "steps_usage": int(usage.get("steps") or 0),
        "refusals": sum(1 for s in statuses if s == "refused"),
        "recoveries": sum(1 for i, s in enumerate(statuses[:-1])
                          if s == "refused" and statuses[i + 1] == "done"),
        "approvals": len(approvals),
        "approvals_approved": sum(
            1 for a in approvals if a.get("status") == "approved"),
        "approvals_rejected": sum(
            1 for a in approvals if a.get("status") == "rejected"),
        "write_applied": sum(1 for s in statuses if s == "applied"),
        "undo_undone": sum(1 for s in statuses if s == "undone"),
        "cancelled": 1 if (run.get("status") == "cancelled"
                           or run.get("stop_reason") == "cancelled"
                           or any(e.get("type") == "run_cancelled"
                                  for e in events)) else 0,
        "resumed": sum(1 for e in events
                       if e.get("type") == "run_resumed"
                       or e.get("event") == "run_resumed"),
        "duplicates_prevented": 1 if (run.get("stop_reason") ==
                                      "duplicate_call") else 0,
    }


def run_mission(inst, instance_dir: str, scenario: Dict[str, Any],
                loop: Optional[AgentLoop] = None) -> Dict[str, Any]:
    """Execute one mission scenario and return its result + metrics."""
    loop = loop or AgentLoop(inst, instance_dir)
    kind = scenario.get("kind") or "read"
    name = scenario.get("name") or kind
    started = time.time()
    checks: List[Dict[str, Any]] = []
    skipped = False
    skip_reason = None
    run_id = None
    error = None
    try:
        spec = _plan_spec(scenario, inst, instance_dir)
        plan = loop.plan(spec, meta={"mission": name})
        if not plan.get("valid"):
            raise LoopError("invalid_plan",
                            "; ".join(plan.get("errors") or ["invalid plan"]))
        if kind == "cancel_resume":
            # Optional dedicated slow steps make the cancel deterministic.
            plan_id = plan["plan_id"]
            if scenario.get("approve_plan") or plan.get("requires_approval"):
                loop.approve_plan(plan_id, approved=True,
                                  by=scenario.get("by") or "mission-eval")
            caps = plan.get("capabilities") or ["read"]
            out = loop.start_run(plan_id=plan_id, agent_id="mission-eval",
                                 capabilities=caps, wait=False)
            run_id = out["run_id"]
            token = out["run_token"]
            loop.cancel(run_id, token=token)
            run = loop.wait(run_id, timeout_ms=int(
                scenario.get("cancel_wait_ms", 5000)))
            cancelled_run = run.get("status") == "cancelled"
            if not cancelled_run:
                skipped = True
                skip_reason = (f"run finished before cancellation "
                               f"(status={run.get('status')})")
            else:
                loop.resume(run_id, token=token, wait=True)
                run = loop.wait(run_id, timeout_ms=int(
                    scenario.get("resume_wait_ms", 5000)))
                checks.append({"name": "cancelled", "ok": True})
                checks.append({"name": "resumed_done",
                               "ok": run.get("status") == "done",
                               "detail": run.get("status")})
        elif kind == "write_undo":
            plan_id = plan["plan_id"]
            if plan.get("requires_approval"):
                checks.append({"name": "plan_requires_approval", "ok": True})
                unapproved = False
                try:
                    loop.start_run(plan_id=plan_id, agent_id="mission-eval")
                except LoopError as exc:
                    unapproved = exc.code == "plan_not_approved"
                checks.append({"name": "unapproved_plan_refused",
                               "ok": unapproved})
                loop.approve_plan(plan_id, approved=True,
                                  by=scenario.get("by") or "mission-eval")
            caps = plan.get("capabilities") or ["read"]
            out = loop.start_run(plan_id=plan_id, agent_id="mission-eval",
                                 capabilities=caps, wait=True)
            run_id = out["run_id"]
            run = loop.wait(run_id, timeout_ms=2000)
            approvals = [a for a in loop.approvals()
                         if a.get("run_id") == run_id]
            pending = [a for a in approvals if a.get("status") == "pending"]
            decision = scenario.get("decision", "approve")
            if pending and decision == "reject":
                loop.decide_approval(pending[0]["token"], False,
                                     by=scenario.get("by") or "mission-eval",
                                     note="mission-eval reject")
                run = loop.wait(run_id, timeout_ms=5000)
                checks.append({"name": "approval_rejected",
                               "ok": run.get("status") == "failed" and
                               run.get("stop_reason") == "approval_rejected"})
            elif pending:
                loop.decide_approval(pending[0]["token"], True,
                                     by=scenario.get("by") or "mission-eval",
                                     note="mission-eval approve")
                run = loop.wait(run_id, timeout_ms=int(
                    scenario.get("approval_wait_ms", 5000)))
                checks.append({"name": "waiting_approval_was_pending",
                               "ok": True})
            else:
                checks.append({"name": "approval_was_requested",
                               "ok": False,
                               "detail": "write plan completed without an "
                                         "approval request"})
            expect_steps = scenario.get("expect_step_statuses") or []
            got_steps = [s.get("status") for s in (run.get("steps") or [])]
            if expect_steps:
                checks.append({"name": "step_statuses",
                               "ok": got_steps == expect_steps,
                               "detail": {"expected": expect_steps,
                                          "got": got_steps}})
        else:
            plan_id = plan["plan_id"]
            if plan.get("requires_approval"):
                loop.approve_plan(plan_id, approved=True,
                                  by=scenario.get("by") or "mission-eval")
            caps = plan.get("capabilities") or ["read"]
            out = loop.start_run(plan_id=plan_id, agent_id="mission-eval",
                                 capabilities=caps, wait=True)
            run_id = out["run_id"]
            run = loop.wait(run_id, timeout_ms=int(
                scenario.get("wait_ms", 5000)))
        run = loop.get_run(run_id)
        approvals = [a for a in loop.approvals()
                     if a.get("run_id") == run_id]
        events = loop.events(run_id)
        metrics = _run_metrics(run, approvals, events)
        steps = run.get("steps") or []
        if skipped:
            checks.append({"name": "not_applicable", "ok": True,
                           "detail": skip_reason})
        elif kind == "read":
            exp_status = scenario.get("expect_status", "done")
            checks.append({"name": "run_status",
                           "ok": run.get("status") == exp_status,
                           "detail": run.get("status")})
            expect_probes = scenario.get("expect_probes") or []
            pairs = []
            for i, want in enumerate(expect_probes):
                if want is None:
                    continue
                got = None
                step = next((s for s in steps if s.get("idx") == i), None)
                if step and isinstance(step.get("output"), dict):
                    got = step["output"].get("probe")
                pairs.append({"step": i, "expected": want, "got": got,
                              "ok": got == want})
            if pairs:
                checks.append({"name": "tool_choice",
                               "ok": all(p["ok"] for p in pairs),
                               "detail": pairs})
        elif kind == "refusal_recovery":
            first = next((s for s in steps if s.get("idx") == 0), None)
            second = next((s for s in steps if s.get("idx") == 1), None)
            out0 = (first or {}).get("output") or {}
            ref = out0.get("refusal") if isinstance(out0, dict) else {}
            if scenario.get("expect_refusal_retryable", True):
                checks.append({
                    "name": "actionable_refusal",
                    "ok": (first or {}).get("status") == "refused"
                    and isinstance(ref, dict)
                    and bool(ref.get("retryable"))
                    and bool(ref.get("next_actions") or
                             ref.get("suggested_action")),
                    "detail": {"status": (first or {}).get("status"),
                               "refusal": ref}})
            if scenario.get("expect_recovered", True):
                checks.append({
                    "name": "recovered_after_refusal",
                    "ok": (second or {}).get("status") == "done" and
                    run.get("status") == "done",
                    "detail": {"second": (second or {}).get("status"),
                               "run": run.get("status")}})
        elif kind == "duplicate_guard":
            want = scenario.get("expect_stop_reason", "duplicate_call")
            checks.append({"name": "duplicate_stopped",
                           "ok": run.get("stop_reason") == want,
                           "detail": {"stop_reason": run.get("stop_reason"),
                                      "status": run.get("status")}})
        elif kind == "cancel_resume":
            if not skipped:
                want = scenario.get("expect_status", "done")
                checks.append({"name": "resumed_status",
                               "ok": run.get("status") == want,
                               "detail": run.get("status")})
        elif scenario.get("checks"):
            # Custom scenario expectations are evaluated by the caller;
            # run with the generic status check if provided.
            if scenario.get("expect_status"):
                checks.append({"name": "run_status",
                               "ok": run.get("status") ==
                               scenario["expect_status"],
                               "detail": run.get("status")})
        metrics["run_id"] = run_id
        metrics["plan_id"] = plan.get("plan_id")
    except Exception as exc:                       # noqa: BLE001
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
        checks.append({"name": "scenario_error", "ok": False,
                       "detail": error})
        metrics = {"status": "error", "stop_reason": "error",
                   "loop_length": 0, "tool_calls": 0, "refusals": 0,
                   "recoveries": 0, "approvals": 0, "write_applied": 0,
                   "undo_undone": 0, "cancelled": 0, "resumed": 0,
                   "duplicates_prevented": 0, "run_id": run_id}
    ok = bool(checks) and all(c.get("ok") for c in checks) and not error
    return {
        "name": name, "kind": kind, "description": scenario.get(
            "description", ""), "ok": ok, "skipped": skipped,
        "skip_reason": skip_reason, "error": error,
        "duration_ms": round((time.time() - started) * 1000.0, 2),
        "checks": checks, "metrics": metrics,
    }


def run_missions(inst, instance_dir: str, *, scenarios: Optional[List[Dict]] =
                 None, include_write: bool = False) -> Dict[str, Any]:
    """Run a mission suite and aggregate loop metrics."""
    started = time.time()
    loop = AgentLoop(inst, instance_dir)
    if scenarios is None:
        scenarios = build_default_scenarios(inst, instance_dir,
                                            include_write=include_write)
    results = [run_mission(inst, instance_dir, sc, loop=loop)
               for sc in scenarios]
    executed = [r for r in results if not r.get("skipped")]
    passed = [r for r in executed if r.get("ok")]
    failed = [r for r in executed if not r.get("ok")]
    skipped = [r for r in results if r.get("skipped")]
    total_tool = sum(r["metrics"].get("tool_calls", 0) for r in executed)
    total_steps = sum(r["metrics"].get("loop_length", 0) for r in executed)
    lengths = [r["metrics"].get("loop_length", 0) for r in executed]
    refusals = sum(r["metrics"].get("refusals", 0) for r in executed)
    recoveries = sum(r["metrics"].get("recoveries", 0) for r in executed)
    tool_checks = []
    for r in executed:
        for c in r.get("checks") or []:
            if c.get("name") == "tool_choice" and isinstance(
                    c.get("detail"), list):
                tool_checks.extend(c["detail"])
    tc_ok = sum(1 for p in tool_checks if p.get("ok"))
    summary = {
        "ok": not failed,
        "missions_version": MISSION_VERSION,
        "total": len(results), "executed": len(executed),
        "passed": len(passed), "failed": len(failed),
        "skipped": len(skipped),
        "pass_rate": round(len(passed) / len(executed), 4)
        if executed else 1.0,
        "refusals": refusals, "refusal_recoveries": recoveries,
        "refusal_recovery_rate": round(recoveries / refusals, 4)
        if refusals else 1.0,
        "avg_loop_length": round(sum(lengths) / len(lengths), 2)
        if lengths else 0.0,
        "max_loop_length": max(lengths) if lengths else 0,
        "avg_tool_calls": round(total_tool / len(executed), 2)
        if executed else 0.0,
        "total_steps": total_steps,
        "tool_choice_total": len(tool_checks),
        "tool_choice_correct": tc_ok,
        "tool_choice_accuracy": round(tc_ok / len(tool_checks), 4)
        if tool_checks else 1.0,
        "duplicates_prevented": sum(
            r["metrics"].get("duplicates_prevented", 0) for r in executed),
        "approvals": sum(r["metrics"].get("approvals", 0) for r in executed),
        "write_applied": sum(r["metrics"].get("write_applied", 0)
                             for r in executed),
        "undo_undone": sum(r["metrics"].get("undo_undone", 0)
                           for r in executed),
        "cancellations": sum(r["metrics"].get("cancelled", 0)
                             for r in executed),
        "resumes": sum(r["metrics"].get("resumed", 0) for r in executed),
        "duration_ms": round((time.time() - started) * 1000.0, 2),
        "results": results,
    }
    return summary


def load_scenarios(path: str) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if isinstance(doc, dict):
        doc = doc.get("scenarios") or [doc]
    if not isinstance(doc, list) or not all(isinstance(x, dict) for x in doc):
        raise ValueError("scenario file must be a JSON list of objects")
    return doc
