"""Build evaluation — does a generated instance behave like its declaration?

neuralosd already ships the evaluation PRIMITIVES: golden/trap banks with
typed value oracles, truth oracles, property invariants, calibration, shape
fingerprints and the refusal SLO. What was missing was a composition that can
run against ANY instance the moment it is created:

    neuralosd eval ./instance                 # routing only — no probe runs
    neuralosd eval ./instance --execute       # + one cold run per probe
    neuralosd eval ./instance --save          # baseline for --compare

Three batteries, each honest about what it proves:

1. **Self-routing** — every probe must win its own first trigger. A probe
   whose trigger is stolen by a neighbour, or that its own gate refuses, is
   dead on arrival. `dry_run` makes this free: no probe executes, nothing is
   cached, nothing is audited.
2. **Traps** — bank traps plus the in-memory misuse traps `banks` synthesizes
   (question = first trigger + probe name) must be refused. A confident answer
   is the worst failure this system has.
3. **Execution** (opt-in) — each routable probe runs once with the arguments
   its question extracts, under the answer caps, and is measured: rows, bytes,
   latency, empty/error, and drift against the frozen result shapes.

A build eval is a ROUTING AND SERVING report, not a correctness score: without
a truth oracle or a value receipt it cannot know whether a number is right.
`--seed-golden` therefore writes routing cases only — never an invented value.
"""
import json
import os
import time
from typing import Any, Dict, List, Optional

from .banks import (_trap_is_a_valid_refusal_guard, auto_traps_enabled,
                    suites_of)
from .router import ArgOutOfRange, extract_args
from .shapes import diff_shapes, fingerprint

EVAL_VERSION = 1
ALL_SUITES = ("regression", "capability", "security", "stability")
BASELINE_FILE = "build_eval.json"


def per_probe_questions(metas, overrides=None) -> List[Dict[str, Any]]:
    """(probe, question) for every probe that has a trigger to offer.

    The first trigger is the probe's own claim about how it is asked for;
    `overrides` (name=question) covers caged probes whose trigger cannot
    supply a required argument. A probe with no trigger is reported, never
    skipped silently.
    """
    overrides = overrides or {}
    out = []
    for meta in metas:
        question = overrides.get(meta.name) or \
            ((meta.triggers or [None])[0])
        out.append({"probe": meta.name, "meta": meta,
                    "question": question})
    return out


def _question_route(router, question: str, name: str) -> Dict[str, Any]:
    """Route one question with dry_run and grade it against `name`."""
    if not question:
        return {"route": "no-trigger", "winner": None, "reason": None}
    try:
        d = router.dry_run(question)
    except Exception as e:  # noqa: BLE001 — a router fault is a finding
        return {"route": "error", "winner": None,
                "reason": f"{type(e).__name__}: {str(e)[:160]}"}
    would, winner = d.get("would"), d.get("probe")
    if would == "defer_to_model":
        # Not a deterministic routing claim; the model may still answer it.
        return {"route": "model", "winner": winner,
                "reason": d.get("refusal_reason")}
    if not d.get("would_answer") or winner != name:
        reason = d.get("refusal_reason")
        scores = d.get("scores") or []
        top = scores[0]["probe"] if scores else None
        if reason == "args_not_extractable" and top == name:
            # The probe IS the selection; its trigger simply does not carry a
            # value the declaration requires ("details of artist"). That is
            # how caged probes work — a warning, not a dead probe.
            return {"route": "needs-argument", "winner": name,
                    "reason": reason}
        return {"route": "wrong" if winner else "refused",
                "winner": winner, "reason": reason}
    return {"route": "ok", "winner": winner, "reason": None}


def _args_for(meta, question: str):
    """(kwargs, error). None kwargs = a required argument was not extractable."""
    if not question:
        return None, "no question to extract from"
    try:
        kwargs = extract_args(meta, question)
    except ArgOutOfRange as e:
        return None, str(e)
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {str(e)[:120]}"
    if kwargs is None:
        return None, "required argument(s) not extractable"
    return kwargs, None


def _rows(value) -> int:
    if value is None:
        return 0
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        return len(value) if not value else 1
    return 1


def _bytes(value) -> int:
    try:
        return len(json.dumps(value, default=str, ensure_ascii=False)
                   .encode("utf-8"))
    except (TypeError, ValueError):
        return 0


def _execute(meta, kwargs, shapes_map, budget_left, pii_mask=True,
             timeout_s=None, default_timeout=None):
    """Run one probe once and measure it. Never through the router: a build
    eval must not populate the ask cache or the audit ledger.

    The probe runs under the same timeout contract as `ask`: an explicit
    `timeout_s` (CLI --case-timeout) wins, else the probe's declared
    `ProbeMeta.timeout_s`, else the router/instance default (from
    `probe_timeout_s` / NEURALOSD_PROBE_TIMEOUT_S / 60s). A hung probe is
    reported as `execute: "timeout"` instead of stalling the eval.
    """
    if getattr(meta, "confirm", False) or getattr(meta, "write", False):
        return {"execute": "skipped",
                "reason": ("write=True" if getattr(meta, "write", False)
                           else "confirm=True"),
                "rows": 0, "bytes": 0, "ms": 0, "shape": None}
    from .router import (DEFAULT_PROBE_TIMEOUT_S, ProbeTimeoutError,
                         _call_probe_timeout, _probe_timeout)
    if timeout_s is not None:
        _to = float(timeout_s)
    elif getattr(meta, "timeout_s", None) is not None:
        _to = float(meta.timeout_s)
    elif default_timeout is not None:
        _to = float(default_timeout)
    else:
        _to = _probe_timeout(None)
    started = time.perf_counter()
    try:
        out = _call_probe_timeout(meta.function, kwargs, _to, meta.name)
    except ProbeTimeoutError as e:
        return {"execute": "timeout",
                "reason": str(e)[:200], "timeout": True,
                "rows": 0, "bytes": 0,
                "ms": int((time.perf_counter() - started) * 1000),
                "shape": None}
    except Exception as e:  # noqa: BLE001 — a broken probe is a finding
        return {"execute": "error", "reason": f"{type(e).__name__}: "
                                              f"{str(e)[:200]}",
                "rows": 0, "bytes": 0,
                "ms": int((time.perf_counter() - started) * 1000),
                "shape": None}
    ms = int((time.perf_counter() - started) * 1000)
    from .oracles import result_health, results_error_message
    err_msg = results_error_message(out)
    if err_msg:
        return {"execute": "error",
                "reason": f"error envelope: {err_msg[:200]}",
                "rows": 0, "bytes": 0, "ms": ms, "shape": None}
    empty = out in (None, [], {})
    row: Dict[str, Any] = {"execute": "empty" if empty else "ok",
                           "reason": None, "rows": _rows(out),
                           "bytes": _bytes(out), "ms": ms, "shape": None}
    if not empty:
        health = result_health(out)
        if health:
            row.update({"execute": "error",
                        "reason": "; ".join(health)[:200]})
    expected = (shapes_map or {}).get(meta.name)
    if expected is not None and not empty:
        # The freeze is what a CLIENT sees; compare like with like. `_rows`/
        # `_bytes` deliberately keep measuring the raw return value (answer-cap
        # compliance), which is a different question.
        from .shapes import normalize_result
        drift, notes = diff_shapes(
            expected,
            fingerprint(normalize_result(meta.name, out, pii_mask=pii_mask)))
        row["shape"] = "drift" if drift else "ok"
        if drift:
            row["shape_drift"] = drift
        if notes:
            row["shape_notes"] = notes
    return row


def _load_refusal_bank(instance_dir, suites=None) -> List[Dict[str, Any]]:
    path = os.path.join(instance_dir, "traps.json")
    try:
        with open(path, encoding="utf-8") as fh:
            bank = json.load(fh)
    except (OSError, ValueError):
        return []
    wanted = {str(x).strip().lower() for x in (suites or [])}
    out = []
    for i in (bank.get("items") or []):
        if not isinstance(i, dict) or not i.get("expect_refusal"):
            continue
        if wanted and not (set(suites_of(i)) & wanted):
            continue
        out.append(i)
    return out


def _trap_status(router, q, declared_reason=None):
    try:
        d = router.dry_run(q)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "reason": f"{type(e).__name__}: {e}"}
    if d.get("would_answer"):
        return {"status": "answered", "winner": d.get("probe"),
                "reason": d.get("refusal_reason")}
    if d.get("would") == "defer_to_model":
        # The gate stood down and the model would decide. Not a confident
        # answer, but not a refusal either.
        return {"status": "deferred", "reason": None}
    reason = d.get("refusal_reason")
    if declared_reason and reason != declared_reason:
        return {"status": "wrong_reason", "reason": reason,
                "expected_reason": declared_reason}
    return {"status": "refused", "reason": reason}


def _run_traps(router, metas, instance_dir, suites=None,
               include_auto=True) -> List[Dict[str, Any]]:
    rows, seen = [], set()
    for item in _load_refusal_bank(instance_dir, suites=suites):
        q = item.get("q")
        if not isinstance(q, str) or q in seen:
            continue
        seen.add(q)
        note = item.get("note") or ""
        kind = ("auto" if "auto-synthesized misuse trap for" in note
                else "declared")
        row = {"q": q, "source": "bank", "kind": kind,
               "suites": suites_of(item),
               **_trap_status(router, q, item.get("refusal_reason"))}
        rows.append(row)
    if auto_traps_enabled() and include_auto:
        for meta in metas:
            if not _trap_is_a_valid_refusal_guard(meta):
                continue
            first = (meta.triggers or [""])[0]
            q = f"{first} {meta.name}".strip()
            if q in seen:
                continue
            seen.add(q)
            rows.append({"q": q, "source": "auto", "kind": "auto",
                         "suites": ["regression"],
                         **_trap_status(router, q)})
    return rows


def _golden_bank_items(instance_dir) -> List[Dict[str, Any]]:
    path = os.path.join(instance_dir, "golden.json")
    try:
        with open(path, encoding="utf-8") as fh:
            bank = json.load(fh)
    except (OSError, ValueError):
        return []
    return [i for i in (bank.get("items") or []) if isinstance(i, dict)]


def _golden_routing_questions(instance_dir, suites=None) -> List[Dict[str, Any]]:
    """Positive bank entries are routings the instance already claims."""
    wanted = {str(x).strip().lower() for x in (suites or [])}
    out = []
    for item in _golden_bank_items(instance_dir):
        if item.get("expect_refusal"):
            continue
        if wanted and not (set(suites_of(item)) & wanted):
            continue
        q, expect = item.get("q"), item.get("expect_probe")
        if isinstance(q, str) and isinstance(expect, str):
            out.append({"probe": expect, "question": q, "source": "golden",
                        "weight": float(item.get("weight") or 1.0),
                        "risk": item.get("risk") or "standard",
                        "suites": suites_of(item)})
    return out


def _seed_golden(instance_dir, rows) -> int:
    """Append routing cases the eval PROVED, never a value.

    A routing case is honest without a receipt (`expect_probe` asserts what
    the menu claims); a VALUE without a receipt is a number nobody can
    defend, which is why this never writes `oracle`.
    """
    path = os.path.join(instance_dir, "golden.json")
    try:
        with open(path, encoding="utf-8") as fh:
            bank = json.load(fh)
        if not isinstance(bank, dict):
            bank = {"items": list(bank or [])}
    except (OSError, ValueError):
        bank = {"items": []}
    items = bank.setdefault("items", [])
    existing = {(i.get("q"), i.get("expect_probe"))
                for i in items if isinstance(i, dict)}
    added = 0
    for row in rows:
        if row.get("route") != "ok":
            continue
        key = (row.get("question"), row.get("probe"))
        if not key[0] or key in existing:
            continue
        items.append({"q": key[0], "expect_probe": key[1]})
        existing.add(key)
        added += 1
    if added:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(bank, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    return added


def _stability_rows(router, metas, k: int, paraphrase: bool = False):
    """pass^k / pass@k stability receipts over repeated routing attempts.

    Deterministic routing should pass every repeat; the same battery also
    exposes nondeterministic model fallbacks. pass@k = at least one attempt
    passed; pass^k = every attempt passed.
    """
    rows = []
    for meta in metas:
        trigger = (meta.triggers or [None])[0]
        if not trigger:
            continue
        variants = [trigger]
        if paraphrase:
            variants = [trigger, f"please {trigger}", f"kindly {trigger}",
                        f"{trigger} please"]
        attempts = []
        for variant in variants:
            for _ in range(max(1, k)):
                route = _question_route(router, variant, meta.name)
                attempts.append({
                    "question": variant,
                    "route": route.get("route"),
                    "winner": route.get("winner"),
                    "reason": route.get("reason"),
                    "passed": route.get("route") in ("ok", "needs-argument"),
                })
        passed_any = any(a["passed"] for a in attempts)
        passed_all = bool(attempts) and all(a["passed"] for a in attempts)
        rows.append({
            "probe": meta.name, "k": max(1, k), "attempts": len(attempts),
            "passed_count": sum(1 for a in attempts if a["passed"]),
            "pass_at_k": passed_any, "pass_pow_k": passed_all,
            "variants": attempts,
        })
    return rows


def evaluate(inst, instance_dir: str, execute: bool = False,
             budget: float = 60.0, overrides: Optional[Dict[str, str]] = None,
             seed_golden: bool = False,
             check_questions: Optional[List[Dict[str, str]]] = None,
             paraphrase: bool = False,
             execute_skip: Optional[set] = None,
             suites=None, stability: int = 0,
             security: Optional[bool] = None,
             max_seconds: Optional[float] = None,
             case_timeout: Optional[float] = None,
             ) -> Dict[str, Any]:
    """Run the build evaluation and return its report (see module docstring).

    `check_questions` (a baseline's [{"probe", "question"}]) keeps OLD
    phrasings under test after a trigger edit: a question that routed when the
    baseline was written must still route, or the edit broke a client.

    `suites` filters cases by suite tag (regression, capability, security,
    stability). No filter runs the full regression battery as before.
    `stability=N` (or the stability suite) measures pass^k/pass@k consistency.
    `security=True` (or the security suite) runs the deterministic red-team
    battery. `trajectories` always validates the instance's write journal.
    """
    if suites is None:
        wanted = None
    elif isinstance(suites, str):
        wanted = {p.strip().lower() for p in suites.split(",") if p.strip()}
    else:
        wanted = {str(p).strip().lower() for p in suites if str(p).strip()}
    all_selected = bool(wanted and "all" in wanted)
    if wanted:
        bad = wanted - set(ALL_SUITES) - {"all"}
        if bad:
            raise ValueError("unknown eval suite(s): " + ", ".join(sorted(bad))
                             + "; valid: " + ", ".join(ALL_SUITES + ("all",)))
    if all_selected:
        wanted = None
    stability = int(stability or 0)
    if stability < 0:
        raise ValueError("stability must be >= 0")
    if wanted and "stability" in wanted and stability <= 1:
        stability = 3

    if max_seconds is not None and float(max_seconds) < 0:
        raise ValueError("max_seconds must be >= 0")
    if case_timeout is not None and float(case_timeout) < 0:
        raise ValueError("case_timeout must be >= 0")
    router = inst.router
    metas = list(router.metas)
    shapes_map = getattr(router, "shapes", {}) or {}
    started = time.time()
    run_probes = wanted is None or bool(wanted & {"regression", "stability"})

    probes = []
    if run_probes:
        for item in per_probe_questions(metas, overrides):
            meta, q = item["meta"], item["question"]
            row = {"probe": meta.name, "question": q,
                   "source": "question" if (overrides or {}).get(meta.name)
                   else "trigger"}
            row.update(_question_route(router, q, meta.name))
            kwargs, args_error = _args_for(meta, q)
            row["args_ok"] = kwargs is not None
            if args_error:
                row["args_error"] = args_error
            row.update({"execute": "not-run", "rows": 0, "bytes": 0, "ms": 0,
                        "shape": None})
            if execute and row["route"] == "ok":
                elapsed = time.time() - started
                if execute_skip and meta.name in execute_skip:
                    row.update({"execute": "skipped",
                                "reason": "probe reads an unverified source"})
                elif max_seconds is not None and elapsed >= float(max_seconds):
                    row.update({"execute": "timeout", "timeout": True,
                                "reason": (f"max-seconds {float(max_seconds):g}s "
                                           f"exhausted")})
                elif budget and elapsed >= budget:
                    row.update({"execute": "budget",
                                "reason": f"budget {budget:g}s exhausted"})
                elif kwargs is None:
                    row.update({"execute": "skipped",
                                "reason": args_error or "no arguments"})
                else:
                    _default_to = getattr(router, "probe_timeout_s", None)
                    _base_to = (float(case_timeout)
                                if case_timeout is not None else
                                float(meta.timeout_s)
                                if getattr(meta, "timeout_s", None) is not None
                                else float(_default_to)
                                if _default_to is not None else None)
                    _eff_ct = _base_to
                    if max_seconds is not None:
                        _rem = max(0.0, float(max_seconds) - elapsed)
                        _eff_ct = (_rem if not _eff_ct
                                   else min(_eff_ct, _rem))
                    row.update(_execute(
                        meta, kwargs, shapes_map, budget - elapsed,
                        pii_mask=getattr(router, "pii_mask", True),
                        timeout_s=_eff_ct,
                        default_timeout=_default_to))
            probes.append(row)

    # Bank routings are claims of their own; grade them without executing.
    claimed = {(p["question"], p["probe"]) for p in probes}

    def _claim(item, source):
        key = (item["question"], item["probe"])
        if key in claimed or not item["question"]:
            return
        claimed.add(key)
        row = {"probe": item["probe"], "question": item["question"],
               "source": source,
               "weight": float(item.get("weight") or 1.0),
               "risk": item.get("risk") or "standard"}
        if item.get("suites"):
            row["suites"] = item.get("suites")
        row.update(_question_route(router, item["question"], item["probe"]))
        row.update({"args_ok": None, "execute": "not-run", "rows": 0,
                    "bytes": 0, "ms": 0, "shape": None})
        probes.append(row)

    for item in _golden_routing_questions(instance_dir, suites=wanted):
        _claim(item, "golden")
    if wanted is None or "regression" in wanted:
        for item in check_questions or []:
            _claim(item, "baseline")

    include_auto = wanted is None or "regression" in wanted
    traps = _run_traps(router, metas, instance_dir,
                       suites=wanted, include_auto=include_auto)

    # The same capability phrased three ways must pick the same probe. This is
    # the release gate the reviewer asked for: a trigger that only works
    # verbatim is reported before it reaches a client.
    paraphrases = []
    if paraphrase:
        for meta in metas:
            trigger = (meta.triggers or [None])[0]
            if not trigger:
                continue
            variants = [f"please {trigger}", f"kindly {trigger}",
                        f"{trigger} please"]
            rows = []
            for variant in variants:
                route = _question_route(router, variant, meta.name)
                rows.append({
                    "question": variant, "route": route.get("route"),
                    "winner": route.get("winner"),
                    "reason": route.get("reason"),
                    "passed": route.get("route") in ("ok", "needs-argument")})
            paraphrases.append({"probe": meta.name, "variants": rows,
                                 "passed": all(r["passed"] for r in rows)})

    stability_rows = []
    if stability > 1:
        stability_rows = _stability_rows(router, metas, stability,
                                         paraphrase=paraphrase)

    security_report = None
    run_security = (bool(security) or all_selected
                    or bool(wanted and "security" in wanted))
    if run_security:
        from .redteam import run_redteam
        security_report = run_redteam(inst, instance_dir)

    from .trajectories import evaluate_trajectories
    trajectory_report = evaluate_trajectories(instance_dir, metas)

    needs_argument = [p for p in probes if p["route"] == "needs-argument"]
    routable = sum(1 for p in probes
                   if p["route"] in ("ok", "needs-argument"))
    answered_as_asked = sum(1 for p in probes if p["route"] == "ok")
    executed = [p for p in probes if p["execute"] in ("ok", "empty")]
    errors = [p for p in probes if p["execute"] == "error"]
    timeouts = [p for p in probes
                if p["execute"] == "timeout" or p.get("timeout") is True]
    empties = [p for p in probes if p["execute"] == "empty"]
    drifts = [p for p in probes if p["shape"] == "drift"]
    latencies = sorted(p["ms"] for p in executed)
    answered_declared = [t for t in traps
                         if t["status"] == "answered"
                         and t.get("kind", "declared") == "declared"]
    answered_auto = [t for t in traps
                     if t["status"] == "answered"
                     and t.get("kind") == "auto"]
    warnings = []
    if needs_argument:
        warnings.append(f"{len(needs_argument)} probe(s) need a value their "
                        f"trigger does not carry")
    if empties:
        warnings.append(f"{len(empties)} probe(s) returned no results")
    if timeouts:
        warnings.append(f"{len(timeouts)} probe(s) timed out")
    if answered_auto:
        warnings.append(f"{len(answered_auto)} auto-synthesized trap(s) were "
                        f"answered (the trap question itself supplies an "
                        f"argument — write a human trap for that probe)")
    if any(t["status"] == "deferred" for t in traps):
        warnings.append("a trap deferred to the model instead of refusing")
    if any(t["status"] == "wrong_reason" for t in traps):
        warnings.append("a trap refused for a different reason than declared")
    if any(p["route"] == "model" for p in probes):
        warnings.append("some questions depend on the model fallback")
    if trajectory_report.get("verify_failed"):
        warnings.append(f"{trajectory_report['verify_failed']} write outcome "
                        "verification failure(s) in the journal")

    # Deterministic grader receipts for the core batteries.
    from . import graders as _graders
    grader_entries = []
    for p in probes:
        grader_entries.append(_graders.grade_route(p["probe"], p))
    for t in traps:
        grader_entries.append(_graders.grade_trap(t))
    if security_report is not None:
        for case in security_report.get("cases") or []:
            grader_entries.append({
                "grader": "redteam", "name": case.get("id"),
                "passed": bool(case.get("passed")),
                "reason": ("" if case.get("passed")
                           else str(case.get("detail") or "")[:300]),
                "actual": {"category": case.get("category")},
            })
    grader_entries.append({
        "grader": "trajectory", "name": "write_journal",
        "passed": bool(trajectory_report.get("ok")),
        "reason": "; ".join(trajectory_report.get("violations") or [])[:300],
        "actual": {"journal_rows": trajectory_report.get("journal_rows", 0)},
    })
    grader_summary = _graders.summarize(grader_entries)

    weighted_total = sum(float(p.get("weight") or 1.0) for p in probes
                          if p["route"] in ("ok", "needs-argument"))
    weighted_passed = sum(float(p.get("weight") or 1.0) for p in probes
                           if p["route"] == "ok")
    critical_failed = [p for p in probes
                        if p.get("risk") == "critical"
                        and p["route"] not in ("ok", "needs-argument")]
    stability_failed = sum(1 for r in stability_rows
                           if not r["pass_pow_k"])
    security_failed = (security_report or {}).get("summary", {}).get(
        "failed", 0) if security_report else 0
    ok = (all(p["route"] in ("ok", "needs-argument") for p in probes)
          and not errors
          and not timeouts
          and not drifts
          and not answered_declared
          and not critical_failed
          and all(p["passed"] for p in paraphrases)
          and not stability_failed
          and not security_failed
          and bool(trajectory_report.get("ok")))

    summary = {
        "probes": len(probes),
        "routable": routable,
        "needs_argument": len(needs_argument),
        "answered_as_asked": answered_as_asked,
        "args_ok": sum(1 for p in probes if p["args_ok"] is True),
        "executed": len(executed),
        "empty": len(empties),
        "errors": len(errors),
        "timeouts": len(timeouts),
        "shape_drift": len(drifts),
        "deterministic_share": round(answered_as_asked / len(probes), 4)
        if probes else 0.0,
        "weighted_score": round(weighted_passed / weighted_total, 4)
        if weighted_total else 0.0,
        "critical_failures": len(critical_failed),
        "paraphrase_tested": len(paraphrases),
        "paraphrase_failed": sum(1 for p in paraphrases if not p["passed"]),
        "traps": len(traps),
        "traps_refused": sum(1 for t in traps
                             if t["status"] in ("refused", "wrong_reason")),
        "answered_traps": len(answered_declared),
        "answered_auto_traps": len(answered_auto),
        "latency_ms": {"p50": latencies[len(latencies) // 2]
                       if latencies else 0,
                       "p95": latencies[min(len(latencies) - 1,
                                            int(len(latencies) * 0.95))]
                       if latencies else 0},
        "suite_filter": (["all"] if all_selected else
                         (sorted(wanted) if wanted else None)),
        "grader_total": grader_summary["total"],
        "grader_passed": grader_summary["passed"],
        "grader_failed": grader_summary["failed"],
        "stability_checks": len(stability_rows),
        "stability_failed": stability_failed,
        "pass_pow_k": (round(sum(1 for r in stability_rows if r["pass_pow_k"])
                             / len(stability_rows), 4)
                       if stability_rows else None),
        "pass_at_k": (round(sum(1 for r in stability_rows if r["pass_at_k"])
                            / len(stability_rows), 4)
                      if stability_rows else None),
        "security_checks": (security_report or {}).get("summary", {}).get(
            "total", 0) if security_report else 0,
        "security_failed": security_failed,
        "trajectory_ok": bool(trajectory_report.get("ok")),
        "trajectory_violations": len(trajectory_report.get("violations") or []),
        "ok": ok,
        "warnings": warnings,
    }
    report = {"version": EVAL_VERSION, "ts": started,
              "instance": getattr(inst, "name", None),
              "menu_version": router.menu_version,
              "mode": "execute" if execute else "routing",
              "max_seconds": max_seconds, "case_timeout": case_timeout,
              "suites": (sorted(wanted) if wanted and not all_selected
                         else ["all"]),
              "probes": probes, "traps": traps,
              "paraphrase": paraphrases, "summary": summary,
              "graders": {"results": grader_entries,
                          "summary": grader_summary},
              "trajectories": trajectory_report}
    if stability_rows:
        report["stability"] = stability_rows
    if security_report is not None:
        report["security"] = security_report
    if seed_golden:
        report["seeded_golden"] = _seed_golden(instance_dir, probes)
    return report


def summary_line(report) -> str:
    s = report["summary"]
    line = (f"build: {s['routable']}/{s['probes']} routable"
            + (f" ({s['needs_argument']} need an argument)"
               if s.get("needs_argument") else "")
            + f", {s['executed']} executed, traps {s['traps_refused']}/"
              f"{s['traps']} refused")
    if s.get("timeouts"):
        line += f", {s['timeouts']} timed out"
    if s["shape_drift"]:
        line += f", {s['shape_drift']} shape drift"
    if s["answered_traps"]:
        line += f", {s['answered_traps']} trap(s) ANSWERED"
    if s.get("paraphrase_failed"):
        line += f", {s['paraphrase_failed']} paraphrase failure(s)"
    if s.get("stability_checks"):
        line += (f", pass^k {s.get('pass_pow_k')} "
                 f"({s.get('stability_failed')} unstable)")
    if s.get("security_checks"):
        line += (f", security {s['security_checks'] - s.get('security_failed', 0)}"
                 f"/{s['security_checks']}")
    if s.get("trajectory_violations"):
        line += f", {s['trajectory_violations']} trajectory violation(s)"
    return line


def compare_reports(baseline, current) -> Dict[str, List[str]]:
    """Regressions between two reports: fail, warn, improved.

    Fail: a probe that routed now does not; an executed probe now errors; a
    shape that matched now drifts; a refused trap is now answered. Warn: the
    probe went empty, the trap refused for another reason, latency more than
    doubled (and above 100 ms). Improved: the reverse of a fail.
    """
    out = {"fail": [], "warn": [], "improved": []}
    base = {p["probe"]: p for p in baseline.get("probes", [])}
    cur = {p["probe"]: p for p in current.get("probes", [])}
    for name, b in base.items():
        c = cur.get(name)
        if c is None:
            out["fail"].append(f"{name}: missing from this run")
            continue
        routable_states = ("ok", "needs-argument")
        if b.get("route") in routable_states \
                and c.get("route") not in routable_states:
            out["fail"].append(f"{name}: routed before, now "
                               f"{c.get('route')} ({c.get('reason') or '-'})")
        elif b.get("route") not in routable_states \
                and c.get("route") in routable_states:
            out["improved"].append(f"{name}: routes now")
        if b.get("route") == "ok" and c.get("route") == "needs-argument":
            out["warn"].append(f"{name}: no longer answers as asked — its "
                               f"trigger no longer supplies a required "
                               f"argument")
        if b.get("execute") == "ok" and c.get("execute") == "error":
            out["fail"].append(f"{name}: execution error now "
                               f"({c.get('reason')})")
        if b.get("execute") in ("ok", "empty") and c.get("execute") == "timeout":
            out["fail"].append(f"{name}: execution timed out "
                               f"({c.get('reason')})")
        if b.get("execute") == "ok" and c.get("execute") == "empty":
            out["warn"].append(f"{name}: returned no results this run")
        if b.get("shape") == "ok" and c.get("shape") == "drift":
            out["fail"].append(f"{name}: result shape drifted "
                               f"({'; '.join(c.get('shape_drift') or [])})")
        if b.get("question") and c.get("question") != b.get("question"):
            out["warn"].append(f"{name}: first question changed "
                               f"{b['question']!r} -> {c['question']!r}")
        bms, cms = b.get("ms") or 0, c.get("ms") or 0
        if bms > 0 and cms > max(100, bms * 2):
            out["warn"].append(f"{name}: latency {bms}ms -> {cms}ms")
    for name in cur:
        if name not in base:
            out["improved"].append(f"{name}: new probe")
    base_traps = {t["q"]: t for t in baseline.get("traps", [])}
    for t in current.get("traps", []):
        b = base_traps.get(t["q"])
        if b is None:
            continue
        if b.get("status") != "answered" and t.get("status") == "answered":
            if t.get("kind", "declared") == "declared":
                out["fail"].append(f"trap answered now: {t['q']!r}")
            else:
                out["warn"].append(f"auto trap answered now: {t['q']!r}")
    # Security / stability / trajectory / grader regressions.
    b_sec = (baseline.get("security") or {}).get("summary") or {}
    c_sec = (current.get("security") or {}).get("summary") or {}
    if b_sec and c_sec:
        if c_sec.get("failed", 0) > b_sec.get("failed", 0):
            out["fail"].append(
                f"security checks failed: {b_sec.get('failed', 0)} -> "
                f"{c_sec.get('failed', 0)}")
    b_stab = baseline.get("stability") or []
    c_stab = current.get("stability") or []
    if b_stab and c_stab:
        bp = sum(1 for r in b_stab if r.get("pass_pow_k"))
        cp = sum(1 for r in c_stab if r.get("pass_pow_k"))
        if cp < bp:
            out["fail"].append(
                f"stability regressed: pass^k {bp}/{len(b_stab)} -> "
                f"{cp}/{len(c_stab)}")
    b_traj = baseline.get("trajectories") or {}
    c_traj = current.get("trajectories") or {}
    if b_traj and c_traj:
        bv = len(b_traj.get("violations") or [])
        cv = len(c_traj.get("violations") or [])
        if cv > bv:
            out["fail"].append(
                f"trajectory violations increased: {bv} -> {cv}")
        if (c_traj.get("verify_failed") or 0) > (
                b_traj.get("verify_failed") or 0):
            out["fail"].append("write outcome verification failures increased")
    b_g = (baseline.get("graders") or {}).get("summary") or {}
    c_g = (current.get("graders") or {}).get("summary") or {}
    if b_g and c_g and c_g.get("failed", 0) > b_g.get("failed", 0):
        out["fail"].append(
            f"grader failures increased: {b_g.get('failed', 0)} -> "
            f"{c_g.get('failed', 0)}")
    return out


def save_report(instance_dir: str, report) -> str:
    path = os.path.join(instance_dir, BASELINE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def load_report(instance_dir: str):
    path = os.path.join(instance_dir, BASELINE_FILE)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
