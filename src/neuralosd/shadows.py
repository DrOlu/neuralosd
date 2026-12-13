"""Human shadow comparison and override capture (3.11.17).

Shadow mode is only evidence when it compares the agent's plan with what humans
actually did. `compare_humans` matches plans to human actions by plan id (or by
probe+target when the human system has no plan id) and reports the differences.

`capture_override` turns a human override into a bank CANDIDATE with the
before/after, so an undo or a `feedback bad` cannot be lost. It never promotes
by itself; `neuralosd feedback --apply` still reviews the candidate.
"""
import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional


def _key(row: Dict[str, Any]):
    if row.get("plan_id"):
        return ("plan", str(row["plan_id"]))
    if row.get("probe") and (row.get("target") or row.get("args")):
        return ("action", str(row["probe"]),
                json.dumps(row.get("target") or row.get("args"),
                           sort_keys=True, default=str))
    return None


def compare_humans(plans: Iterable[Dict[str, Any]],
                   humans: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Agreement between proposed plans and what humans did."""
    human_by = {}
    for row in humans:
        key = _key(row)
        if key is not None:
            human_by[key] = row
    matched = agreed = 0
    differences, unmatched = [], []
    for plan in plans:
        key = _key(plan)
        human = human_by.get(key) if key else None
        if human is None:
            unmatched.append({k: plan.get(k) for k in ("plan_id", "probe",
                                                         "target")})
            continue
        matched += 1
        if str(human.get("action") or human.get("target")) == \
                str(plan.get("action") or plan.get("target")):
            agreed += 1
        else:
            differences.append({"plan_id": plan.get("plan_id"),
                                  "probe": plan.get("probe"),
                                  "agent": plan.get("action") or plan.get("target"),
                                  "human": human.get("action") or human.get("target")})
    return {"matched": matched, "agreed": agreed,
            "rate": (agreed / matched) if matched else None,
            "differences": differences, "unmatched": unmatched}


def candidates_path(instance_dir: str) -> str:
    return os.path.join(instance_dir, "banks_candidates.jsonl")


def capture_override(instance_dir: str, *, plan_id: str, probe: str,
                     before: Any = None, after: Any = None,
                     by: str = "", reason: str = "") -> Dict[str, Any]:
    """Record a human override as a bank candidate. Never promotes here."""
    row = {"kind": "override", "plan_id": plan_id, "probe": probe,
           "before": before, "after": after, "by": by, "reason": reason,
           "ts": time.time()}
    with open(candidates_path(instance_dir), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return row


def candidates(instance_dir: str) -> List[Dict[str, Any]]:
    try:
        with open(candidates_path(instance_dir), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except FileNotFoundError:
        return []
