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

from .banks import _trap_is_a_valid_refusal_guard, auto_traps_enabled
from .router import ArgOutOfRange, extract_args
from .shapes import client_view, diff_shapes, fingerprint

EVAL_VERSION = 1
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


def _execute(meta, kwargs, shapes_map, budget_left, pii_mask=True):
    """Run one probe once and measure it. Never through the router: a build
    eval must not populate the ask cache or the audit ledger."""
    if getattr(meta, "confirm", False) or getattr(meta, "write", False):
        return {"execute": "skipped",
                "reason": ("write=True" if getattr(meta, "write", False)
                           else "confirm=True"),
                "rows": 0, "bytes": 0, "ms": 0, "shape": None}
    started = time.perf_counter()
    try:
        out = meta.function(**kwargs)
    except Exception as e:  # noqa: BLE001 — a broken probe is a finding
        return {"execute": "error", "reason": f"{type(e).__name__}: "
                                              f"{str(e)[:200]}",
                "rows": 0, "bytes": 0,
                "ms": int((time.perf_counter() - started) * 1000),
                "shape": None}
    ms = int((time.perf_counter() - started) * 1000)
    empty = out in (None, [], {})
    row: Dict[str, Any] = {"execute": "empty" if empty else "ok",
                           "reason": None, "rows": _rows(out),
                           "bytes": _bytes(out), "ms": ms, "shape": None}
    if not empty:
        from .oracles import result_health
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


def _load_refusal_bank(instance_dir) -> List[Dict[str, Any]]:
    path = os.path.join(instance_dir, "traps.json")
    try:
        with open(path, encoding="utf-8") as fh:
            bank = json.load(fh)
    except (OSError, ValueError):
        return []
    return [i for i in (bank.get("items") or [])
            if isinstance(i, dict) and i.get("expect_refusal")]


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


def _run_traps(router, metas, instance_dir) -> List[Dict[str, Any]]:
    rows, seen = [], set()
    for item in _load_refusal_bank(instance_dir):
        q = item.get("q")
        if not isinstance(q, str) or q in seen:
            continue
        seen.add(q)
        note = item.get("note") or ""
        kind = ("auto" if "auto-synthesized misuse trap for" in note
                else "declared")
        rows.append({"q": q, "source": "bank", "kind": kind,
                     **_trap_status(router, q, item.get("refusal_reason"))})
    if auto_traps_enabled():
        for meta in metas:
            if not _trap_is_a_valid_refusal_guard(meta):
                continue
            first = (meta.triggers or [""])[0]
            q = f"{first} {meta.name}".strip()
            if q in seen:
                continue
            seen.add(q)
            rows.append({"q": q, "source": "auto", "kind": "auto",
                         **_trap_status(router, q)})
    return rows


def _golden_routing_questions(instance_dir) -> List[Dict[str, Any]]:
    """Positive bank entries are routings the instance already claims."""
    path = os.path.join(instance_dir, "golden.json")
    try:
        with open(path, encoding="utf-8") as fh:
            bank = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    for item in (bank.get("items") or []):
        if not isinstance(item, dict) or item.get("expect_refusal"):
            continue
        q, expect = item.get("q"), item.get("expect_probe")
        if isinstance(q, str) and isinstance(expect, str):
            out.append({"probe": expect, "question": q, "source": "golden",
                        "weight": float(item.get("weight") or 1.0),
                        "risk": item.get("risk") or "standard"})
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


def evaluate(inst, instance_dir: str, execute: bool = False,
             budget: float = 60.0, overrides: Optional[Dict[str, str]] = None,
             seed_golden: bool = False,
             check_questions: Optional[List[Dict[str, str]]] = None,
             paraphrase: bool = False,
             execute_skip: Optional[set] = None
             ) -> Dict[str, Any]:
    """Run the build evaluation and return its report (see module docstring).

    `check_questions` (a baseline's [{"probe", "question"}]) keeps OLD
    phrasings under test after a trigger edit: a question that routed when the
    baseline was written must still route, or the edit broke a client.
    """
    router = inst.router
    metas = list(router.metas)
    shapes_map = getattr(router, "shapes", {}) or {}
    started = time.time()

    probes = []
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
            elif budget and elapsed >= budget:
                row.update({"execute": "budget",
                            "reason": f"budget {budget:g}s exhausted"})
            elif kwargs is None:
                row.update({"execute": "skipped",
                            "reason": args_error or "no arguments"})
            else:
                row.update(_execute(
                    meta, kwargs, shapes_map, budget - elapsed,
                    pii_mask=getattr(router, "pii_mask", True)))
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
        row.update(_question_route(router, item["question"], item["probe"]))
        row.update({"args_ok": None, "execute": "not-run", "rows": 0,
                    "bytes": 0, "ms": 0, "shape": None})
        probes.append(row)

    for item in _golden_routing_questions(instance_dir):
        _claim(item, "golden")
    for item in check_questions or []:
        _claim(item, "baseline")

    traps = _run_traps(router, metas, instance_dir)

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

    needs_argument = [p for p in probes if p["route"] == "needs-argument"]
    routable = sum(1 for p in probes
                   if p["route"] in ("ok", "needs-argument"))
    answered_as_asked = sum(1 for p in probes if p["route"] == "ok")
    executed = [p for p in probes if p["execute"] in ("ok", "empty")]
    errors = [p for p in probes if p["execute"] == "error"]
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

    weighted_total = sum(float(p.get("weight") or 1.0) for p in probes
                          if p["route"] in ("ok", "needs-argument"))
    weighted_passed = sum(float(p.get("weight") or 1.0) for p in probes
                           if p["route"] == "ok")
    critical_failed = [p for p in probes
                        if p.get("risk") == "critical"
                        and p["route"] not in ("ok", "needs-argument")]
    ok = (all(p["route"] in ("ok", "needs-argument") for p in probes)
          and not errors
          and not drifts
          and not answered_declared
          and not critical_failed
          and all(p["passed"] for p in paraphrases))

    summary = {
        "probes": len(probes),
        "routable": routable,
        "needs_argument": len(needs_argument),
        "answered_as_asked": answered_as_asked,
        "args_ok": sum(1 for p in probes if p["args_ok"] is True),
        "executed": len(executed),
        "empty": len(empties),
        "errors": len(errors),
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
        "ok": ok,
        "warnings": warnings,
    }
    report = {"version": EVAL_VERSION, "ts": started,
              "instance": getattr(inst, "name", None),
              "menu_version": router.menu_version,
              "mode": "execute" if execute else "routing",
              "probes": probes, "traps": traps,
              "paraphrase": paraphrases, "summary": summary}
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
    if s["shape_drift"]:
        line += f", {s['shape_drift']} shape drift"
    if s["answered_traps"]:
        line += f", {s['answered_traps']} trap(s) ANSWERED"
    if s.get("paraphrase_failed"):
        line += f", {s['paraphrase_failed']} paraphrase failure(s)"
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
    if not base_traps:
        return out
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
