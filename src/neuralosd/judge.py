"""Optional advisory LLM-judge layer — separate, fresh-context, never the gate.

neuralosd's correctness gates are deterministic (source oracles, code graders,
refusal traps). A model must never grade its own work and must never override
a code/source truth. This module exists ONLY for subjective/prose artifacts
where no deterministic oracle exists (catalog/README quality, explanation
quality, generated-proposal review).

Rules enforced here:

* advisory-only: every result carries ``advisory: True`` and
  ``never_authoritative: True``; callers cannot turn a judge verdict into a
  value/routing/write gate;
* separate identity: the judge identity must be declared and differ from the
  candidate's model/agent identity (self-judging is rejected);
* fresh context: the judge callable receives ONLY task, rubric and final
  result — never the producing agent's transcript or hidden state;
* calibrated, not trusted: rubric weights/scores are validated and
  `calibrate_judge` reports agreement/kappa against human labels.

The judge itself is an injected callable (offline tests use a fake); no cloud
or network dependency is introduced by this module.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, Iterable, List, Optional

JUDGE_VERSION = 1


class JudgeError(ValueError):
    """A judge configuration, independence or response violation."""


def _identity(value: Any) -> Dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, str):
        return {"model": value.strip()}
    if isinstance(value, dict):
        out = {}
        for key in ("model", "provider", "agent", "agent_id", "agent_name"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                out[key] = v.strip()
        return out
    return {}


def check_independence(judge_identity: Any, candidate_identity: Any) -> None:
    """Reject a judge that is the same model/agent as the candidate."""
    j, c = _identity(judge_identity), _identity(candidate_identity)
    if not j:
        raise JudgeError("judge identity is required (model/agent); "
                         "self-judging and anonymous judges are refused")
    if not c:
        return
    jm, cm = (j.get("model") or "").casefold(), (c.get("model") or "").casefold()
    if jm and cm and jm == cm:
        raise JudgeError(f"self-judge forbidden: judge and candidate both use "
                         f"model {j.get('model')!r}")
    for key in ("agent", "agent_id", "agent_name"):
        if j.get(key) and c.get(key) and \
                j[key].casefold() == c[key].casefold():
            raise JudgeError(
                f"self-judge forbidden: judge and candidate share "
                f"{key}={j[key]!r}")
    if j.get("agent_id") and c.get("model") and \
            j["agent_id"].casefold() == c["model"].casefold():
        raise JudgeError("self-judge forbidden: agent identity equals "
                         "candidate model")
    if j.get("model") and c.get("agent_id") and \
            j["model"].casefold() == c["agent_id"].casefold():
        raise JudgeError("self-judge forbidden: judge model equals "
                         "candidate agent identity")


def validate_rubric(rubric: Any) -> List[Dict[str, Any]]:
    if not isinstance(rubric, list) or not rubric:
        raise JudgeError("rubric must be a non-empty list of criteria")
    seen, out = set(), []
    for i, item in enumerate(rubric):
        if not isinstance(item, dict):
            raise JudgeError(f"rubric criterion {i} must be an object")
        cid = item.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise JudgeError(f"rubric criterion {i} needs a string id")
        if cid in seen:
            raise JudgeError(f"duplicate rubric criterion id {cid!r}")
        seen.add(cid)
        desc = item.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise JudgeError(f"rubric criterion {cid!r} needs a description")
        try:
            weight = float(item.get("weight", 1.0))
        except (TypeError, ValueError):
            raise JudgeError(f"rubric criterion {cid!r} weight invalid")
        if not math.isfinite(weight) or weight <= 0:
            raise JudgeError(f"rubric criterion {cid!r} weight must be > 0")
        try:
            minimum = float(item.get("min", item.get("scale_min", 1.0)))
            maximum = float(item.get("max", item.get("scale_max", 5.0)))
        except (TypeError, ValueError):
            raise JudgeError(f"rubric criterion {cid!r} scale invalid")
        if not (math.isfinite(minimum) and math.isfinite(maximum)) \
                or maximum <= minimum:
            raise JudgeError(f"rubric criterion {cid!r} max must exceed min")
        out.append({"id": cid, "description": desc.strip(),
                    "weight": weight, "min": minimum, "max": maximum})
    return out


def _call_judge(judge: Callable, task: str, rubric: List[Dict[str, Any]],
                result: Any) -> Dict[str, Any]:
    if not callable(judge):
        raise JudgeError("judge must be a callable")
    try:
        out = judge(task=task, rubric=rubric, result=result)
    except TypeError:
        # Allow positional-only fakes without weakening the fresh-context
        # contract: still only these three arguments are ever passed.
        out = judge(task, rubric, result)
    if not isinstance(out, dict):
        raise JudgeError("judge response must be an object with 'scores'")
    return out


def run_advisory_judge(task: str, rubric: Any, result: Any, judge: Callable,
                       *, judge_identity: Any = None,
                       candidate_identity: Any = None,
                       pass_score: Optional[float] = None) -> Dict[str, Any]:
    """Run an advisory judge over one final result in a fresh context.

    `judge` is called with exactly (task, rubric, result) — nothing else.
    `scores` must map every rubric criterion id to a numeric score within its
    declared scale. The weighted average is advisory only.
    """
    if not isinstance(task, str) or not task.strip():
        raise JudgeError("task must be a non-empty string")
    criteria = validate_rubric(rubric)
    check_independence(judge_identity, candidate_identity)
    response = _call_judge(judge, task, criteria, result)
    scores = response.get("scores")
    if not isinstance(scores, dict):
        raise JudgeError("judge response must include a 'scores' object")
    by_id = {c["id"]: c for c in criteria}
    extra = set(scores) - set(by_id)
    if extra:
        raise JudgeError(f"judge scored unknown criteria: {sorted(extra)}")
    breakdown, total_w, weighted = [], 0.0, 0.0
    for c in criteria:
        cid = c["id"]
        if cid not in scores:
            raise JudgeError(f"judge omitted criterion {cid!r}")
        raw = scores[cid]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise JudgeError(f"judge score for {cid!r} is not numeric")
        val = float(raw)
        if not math.isfinite(val) or val < c["min"] or val > c["max"]:
            raise JudgeError(
                f"judge score {val!r} for {cid!r} outside "
                f"{c['min']:g}..{c['max']:g}")
        # Normalise each criterion to 0..1 for a comparable weighted mean.
        norm = (val - c["min"]) / (c["max"] - c["min"])
        breakdown.append({"id": cid, "score": val,
                          "normalized": round(norm, 4),
                          "weight": c["weight"]})
        total_w += c["weight"]
        weighted += norm * c["weight"]
    normalized = round(weighted / total_w, 4) if total_w else 0.0
    out = {
        "version": JUDGE_VERSION,
        "status": "judged",
        "advisory": True,
        "never_authoritative": True,
        "task": task,
        "judge_identity": _identity(judge_identity),
        "candidate_identity": _identity(candidate_identity),
        "criteria": breakdown,
        "weighted_score": normalized,
        "rationale": str(response.get("rationale") or "")[:2000],
    }
    if pass_score is not None:
        out["pass_bar"] = float(pass_score)
        out["passed_bar"] = normalized >= float(pass_score)
    return out


def calibrate_judge(pairs: Iterable[Dict[str, Any]],
                    threshold: float = 0.8) -> Dict[str, Any]:
    """Compare judge labels with human labels: agreement, kappa, per-label."""
    rows = []
    for i, p in enumerate(pairs or []):
        if not isinstance(p, dict) or "judge" not in p or "human" not in p:
            raise JudgeError(f"calibration pair {i} needs judge and human")
        rows.append((p["judge"], p["human"]))
    n = len(rows)
    if not n:
        raise JudgeError("calibration needs at least one labelled pair")
    agree = sum(1 for j, h in rows if j == h)
    labels = sorted({str(j) for j, _ in rows} | {str(h) for _, h in rows})
    confusion = {l: {str(j): 0 for j in labels} for l in labels}
    h_counts = {j: 0 for j in labels}
    j_counts = {h: 0 for h in labels}
    for j, h in rows:
        confusion[str(h)][str(j)] += 1
        h_counts[str(h)] += 1
        j_counts[str(j)] += 1
    po = agree / n
    pe = sum((h_counts[l] / n) * (j_counts[l] / n) for l in labels)
    kappa = 1.0 if pe == 1.0 and po == 1.0 else (
        0.0 if pe == 1.0 else (po - pe) / (1.0 - pe))
    return {
        "version": JUDGE_VERSION,
        "n": n,
        "agreement": round(po, 4),
        "kappa": round(kappa, 4),
        "threshold": float(threshold),
        "ok": po >= float(threshold),
        "confusion_human_rows_judge_cols": confusion,
    }
