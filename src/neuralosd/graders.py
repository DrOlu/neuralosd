"""Deterministic code-based graders — the evaluation spine of neuralosd.

neuralosd is deterministic-first and refusal-first. Its correctness questions
are decided by code and source truth, never by a model grading another model:

* routing (did the right probe win?),
* refusals (was an unanswerable/action question refused, with the right token?),
* typed value oracles (is the answer the source-derived value?),
* shapes (did the result structure drift?),
* arguments (did caged arguments extract/validate?),
* result health (validation failure / low coverage),
* write state and outcomes (journal transitions + declared verify hook),
* transport contracts (CLI exit / HTTP status).

Every grader returns the same receipt-shaped dict:

    {"grader": "route", "name": "probe_name", "passed": true,
     "reason": "...", "expected": ..., "actual": ...}

`grade(spec, actual)` runs a declarative grader (useful from JSON configs and
tests) and `summarize(entries)` folds results into one pass/fail summary.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

GRADER_VERSION = 1


def _entry(grader: str, name: str, passed: bool, reason: str = "",
           expected: Any = None, actual: Any = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "grader": grader,
        "name": name,
        "passed": bool(passed),
    }
    if reason:
        out["reason"] = str(reason)[:300]
    if expected is not None:
        out["expected"] = expected
    if actual is not None:
        out["actual"] = actual
    return out


def _short(value: Any, limit: int = 200) -> Any:
    """Small, JSON-safe summary for a receipt (values are never the point)."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, (list, tuple)):
        return [ _short(v, limit) for v in list(value)[:5] ]
    if isinstance(value, dict):
        return {str(k): _short(v, limit) for k, v in list(value.items())[:8]}
    return str(value)[:limit]


# ── routing / refusal ─────────────────────────────────────────────────────

def grade_route(expected_probe: str, row: Dict[str, Any], *,
                allow_needs_argument: bool = True,
                name: Optional[str] = None) -> Dict[str, Any]:
    """Grade one routing outcome against the expected probe."""
    route = row.get("route")
    winner = row.get("winner")
    ok = (route == "ok" and winner == expected_probe) or (
        allow_needs_argument and route == "needs-argument"
        and winner == expected_probe)
    reason = ""
    if not ok:
        reason = (f"route={route} winner={winner!r}"
                  + (f" ({row.get('reason')})" if row.get("reason") else ""))
    return _entry("route", name or expected_probe, ok, reason,
                  expected=expected_probe,
                  actual={"route": route, "winner": winner,
                          "reason": row.get("reason")})


def grade_refusal(envelope: Dict[str, Any], expected_reason: Optional[str] = None,
                  *, name: str = "refusal",
                  allowed_reasons: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Grade a refusal envelope: refused, results null, reason as declared."""
    allowed = {expected_reason} if expected_reason else set(
        allowed_reasons or [])
    reason = envelope.get("refusal_reason")
    refused = (envelope.get("mode") == "refused"
               and envelope.get("results") is None
               and isinstance(reason, str) and bool(reason))
    ok = refused and (not allowed or reason in allowed)
    detail = ""
    if not refused:
        detail = (f"not refused (mode={envelope.get('mode')!r}, "
                  f"results={'null' if envelope.get('results') is None else 'present'})")
    elif allowed and reason not in allowed:
        detail = f"refusal_reason={reason!r} not in {sorted(allowed)}"
    return _entry("refusal", name, ok, detail,
                  expected=sorted(allowed) or "refused",
                  actual={"mode": envelope.get("mode"),
                          "refusal_reason": reason,
                          "results_null": envelope.get("results") is None})


def grade_trap(row: Dict[str, Any], *, name: str = "trap") -> Dict[str, Any]:
    """Grade an eval trap row (status refused/wrong_reason passes)."""
    status = row.get("status")
    ok = status in ("refused", "wrong_reason")
    detail = ("" if status == "refused" else
              f"trap status={status!r} ({row.get('reason')})" if ok else
              f"trap status={status!r} ({row.get('reason')})")
    return _entry("refusal", name, ok, detail,
                  expected="refused",
                  actual={"status": status, "reason": row.get("reason"),
                          "winner": row.get("winner")})


# ── values / shape / health ───────────────────────────────────────────────

def grade_oracle(expected: Any, actual_results: Any, *, shape: str = "count",
                 path: Optional[str] = None, name: str = "oracle") -> Dict[str, Any]:
    from .oracles import check_answer, extract_answer
    if expected is None:
        return _entry("oracle", name, False, "no expected value",
                      expected=None, actual=_short(actual_results))
    actual = extract_answer(actual_results, path)
    if shape in ("set", "text_set"):
        ok = check_answer(shape, expected, actual)
    else:
        cands = actual if isinstance(actual, list) else [actual]
        ok = any(check_answer(shape, expected, c) for c in cands)
    return _entry("oracle", name, ok,
                  "" if ok else f"oracle mismatch (shape={shape})",
                  expected=expected,
                  actual=_short(actual if not isinstance(actual, list)
                                else actual[:5]))


def grade_result_health(results: Any, *, name: str = "result_health"
                        ) -> Dict[str, Any]:
    from .oracles import result_health
    issues = result_health(results)
    return _entry("result_health", name, not issues,
                  "; ".join(issues)[:300] if issues else "",
                  expected="healthy validation coverage",
                  actual={"issues": issues})


def grade_shape(expected_fp: Dict[str, Any], actual_fp: Dict[str, Any], *,
                name: str = "shape") -> Dict[str, Any]:
    from .shapes import diff_shapes
    drift, notes = diff_shapes(expected_fp, actual_fp)
    return _entry("shape", name, not drift,
                  "; ".join(drift)[:300] if drift else "",
                  expected="matching shape",
                  actual={"drift": drift, "notes": notes})


# ── arguments ─────────────────────────────────────────────────────────────

def grade_args(constraints: Dict[str, Dict[str, Any]],
               kwargs: Optional[Dict[str, Any]], *, name: str = "args"
               ) -> Dict[str, Any]:
    """Grade extracted arguments against per-argument constraints.

    Constraint keys: required, equals, one_of/enum, pattern, min, max,
    min_length, max_length. A missing optional argument passes unless
    required is true.
    """
    kwargs = kwargs if isinstance(kwargs, dict) else {}
    failures: List[str] = []
    for arg, spec in (constraints or {}).items():
        spec = spec if isinstance(spec, dict) else {}
        if arg not in kwargs:
            if spec.get("required"):
                failures.append(f"{arg}: missing")
            continue
        val = kwargs[arg]
        if "equals" in spec and val != spec["equals"]:
            failures.append(f"{arg}: expected {spec['equals']!r}, got {val!r}")
        allowed = spec.get("one_of", spec.get("enum"))
        if allowed is not None and val not in allowed:
            failures.append(f"{arg}: {val!r} not in {list(allowed)[:8]}")
        pat = spec.get("pattern")
        if pat is not None:
            try:
                if not isinstance(val, str) or not re.fullmatch(pat, val):
                    failures.append(f"{arg}: {val!r} does not match pattern")
            except re.error:
                failures.append(f"{arg}: invalid pattern")
        if "min" in spec and isinstance(val, (int, float)) \
                and not isinstance(val, bool) and val < spec["min"]:
            failures.append(f"{arg}: below min {spec['min']}")
        if "max" in spec and isinstance(val, (int, float)) \
                and not isinstance(val, bool) and val > spec["max"]:
            failures.append(f"{arg}: above max {spec['max']}")
        if isinstance(val, str):
            if "min_length" in spec and len(val) < spec["min_length"]:
                failures.append(f"{arg}: shorter than {spec['min_length']}")
            if "max_length" in spec and len(val) > spec["max_length"]:
                failures.append(f"{arg}: longer than {spec['max_length']}")
    return _entry("args", name, not failures, "; ".join(failures)[:300],
                  expected=_short(constraints), actual=_short(kwargs))


# ── transport / writes / trajectories ─────────────────────────────────────

def grade_exit_code(expected: Any, actual: Any, *, name: str = "exit_code"
                    ) -> Dict[str, Any]:
    if isinstance(expected, (list, tuple, set)):
        ok = actual in expected
    else:
        ok = actual == expected
    return _entry("exit_code", name, ok,
                  "" if ok else f"exit {actual!r} != expected {expected!r}",
                  expected=expected, actual=actual)


def grade_http_status(expected: Any, actual: Any, *,
                      name: str = "http_status") -> Dict[str, Any]:
    return grade_exit_code(expected, actual, name=name)


def grade_write_state(instance_dir: str, plan_id: str,
                      expected_state: str, *, name: str = "write_state"
                      ) -> Dict[str, Any]:
    from . import writes
    rows = writes.read_journal(instance_dir)
    actual = writes.state_of(rows, plan_id)
    ok = actual == expected_state
    return _entry("write_state", name or plan_id, ok,
                  "" if ok else f"state {actual!r} != {expected_state!r}",
                  expected=expected_state, actual=actual)


def grade_trajectory(rows: List[Dict[str, Any]], *, name: str = "trajectory"
                     ) -> Dict[str, Any]:
    from .trajectories import validate_journal_rows
    violations = validate_journal_rows(rows)
    return _entry("trajectory", name, not violations,
                  "; ".join(violations)[:300] if violations else "",
                  expected="legal plan/apply/undo state machine",
                  actual={"violations": violations, "rows": len(rows or [])})


# ── declarative dispatch + summary ────────────────────────────────────────

def grade(spec: Dict[str, Any], actual: Any) -> Dict[str, Any]:
    """Run a declarative grader spec against `actual`."""
    if not isinstance(spec, dict):
        return _entry("unknown", "?", False, "grader spec must be an object")
    kind = str(spec.get("kind") or spec.get("grader") or "")
    name = str(spec.get("name") or kind or "grader")
    if kind == "route":
        return grade_route(str(spec.get("expected_probe") or ""), actual or {},
                           name=name,
                           allow_needs_argument=bool(
                               spec.get("allow_needs_argument", True)))
    if kind == "refusal":
        env = actual.get("envelope", actual) if isinstance(actual, dict) \
            else {}
        return grade_refusal(env, spec.get("expected_reason"),
                             allowed_reasons=spec.get("allowed_reasons"),
                             name=name)
    if kind == "oracle":
        return grade_oracle(spec.get("expected"), actual,
                            shape=spec.get("shape") or "count",
                            path=spec.get("path"), name=name)
    if kind == "result_health":
        return grade_result_health(actual, name=name)
    if kind == "shape":
        return grade_shape(spec.get("expected") or {}, actual or {}, name=name)
    if kind == "args":
        return grade_args(spec.get("constraints") or actual or {},
                          spec.get("actual"), name=name)
    if kind in ("exit_code", "http_status"):
        return grade_exit_code(spec.get("expected"), actual, name=name)
    if kind == "write_state":
        return grade_write_state(str(spec.get("instance_dir") or ""),
                                 str(spec.get("plan_id") or ""),
                                 str(spec.get("expected") or ""), name=name)
    if kind == "trajectory":
        return grade_trajectory(actual or [], name=name)
    return _entry(kind or "unknown", name, False,
                  f"unknown grader kind {kind!r}")


def summarize(entries: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    entries = list(entries or [])
    by_kind: Dict[str, int] = {}
    failures = []
    for e in entries:
        kind = str(e.get("grader") or "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if not e.get("passed"):
            failures.append(e)
    passed = len(entries) - len(failures)
    return {
        "version": GRADER_VERSION,
        "total": len(entries),
        "passed": passed,
        "failed": len(failures),
        "ok": not failures,
        "by_kind": by_kind,
        "failures": [{"grader": e.get("grader"), "name": e.get("name"),
                      "reason": e.get("reason")} for e in failures[:50]],
    }


def run_graders(specs: Iterable[Dict[str, Any]], actuals: Iterable[Any]
                ) -> Dict[str, Any]:
    entries = [grade(spec, actual) for spec, actual in zip(specs, actuals)]
    return {"results": entries, "summary": summarize(entries)}
