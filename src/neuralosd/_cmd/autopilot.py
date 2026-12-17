"""`neuralosd autopilot` — the autonomous ask/build/answer worker.

The ``ask --auto-extend`` path extends synchronously for a user request. This
command is the background/daemon form: it scans ``ask_audit.jsonl`` for refused
questions, runs each through :class:`AutoExtender`, and records whether the
question was answered (and by which newly built probe). It is safe to run once
in cron/CI (``--once``) or as a watch loop.
"""
from __future__ import annotations

import json
import os
import sys
import time

from ..autopilot import AutoExtendConfig, AutoExtender, _qhash


def _state_path(instance_dir):
    return os.path.join(instance_dir, "autopilot_state.json")


def _load_state(instance_dir):
    path = _state_path(instance_dir)
    if not os.path.isfile(path):
        return {"processed": []}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("processed"), list):
            return data
    except (ValueError, OSError):
        pass
    return {"processed": []}


def _save_state(instance_dir, state):
    path = _state_path(instance_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def process_audit(instance_dir, config=None, audit=None, limit=50,
                  out=None):
    """Extend for every unprocessed refused question in the audit ledger.

    Returns a summary dict. Each answer is appended to
    ``autopilot_results.jsonl``; the processed-question set is persisted so a
    watch loop does not re-ask the same question forever.
    """
    from ._common import load_instance
    from ..gaps import is_gap_row

    instance_dir = os.path.abspath(instance_dir)
    audit_path = audit or os.path.join(instance_dir, "ask_audit.jsonl")
    if not os.path.isfile(audit_path):
        return {"instance": instance_dir, "processed": 0, "answered": 0,
                "refused": 0, "error": "no audit log"}
    inst = load_instance(instance_dir)
    ext = AutoExtender(inst, instance_dir, config or AutoExtendConfig(
        enabled=True))
    known = {m.name for m in inst.router.metas}
    state = _load_state(instance_dir)
    done = set(state.get("processed") or [])
    rows = []
    with open(audit_path, encoding="utf-8") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and is_gap_row(row, known):
                rows.append(row)
    seen = set()
    results_path = out or os.path.join(instance_dir,
                                       "autopilot_results.jsonl")
    summary = {"instance": instance_dir, "processed": 0, "answered": 0,
               "refused": 0, "errors": 0, "results": results_path}
    for row in rows:
        question = (row.get("question") or "").strip()
        if not question:
            continue
        qhash = _qhash(question)
        if qhash in done or qhash in seen:
            continue
        seen.add(qhash)
        if len(seen) > int(limit or 50):
            break
        try:
            env = ext.ask(question, use_cache=False)
            status = "answered" if env.get("results") not in (None, [], {}) \
                else "refused"
            if status == "answered":
                summary["answered"] += 1
            else:
                summary["refused"] += 1
            record = {"ts": time.time(), "question": question,
                      "status": status,
                      "probe": env.get("probe"),
                      "refusal_reason": env.get("refusal_reason"),
                      "auto_extend": env.get("auto_extend"),
                      "results": env.get("results")}
        except Exception as exc:                    # noqa: BLE001
            from ..hitl import ConfirmRequired
            if isinstance(exc, ConfirmRequired):
                summary["refused"] += 1
                record = {"ts": time.time(), "question": question,
                          "status": "pending_confirmation",
                          "probe": exc.probe_name,
                          "auto_extend": getattr(exc, "auto_extend", None)}
            else:
                summary["errors"] += 1
                record = {"ts": time.time(), "question": question,
                          "status": "error", "error":
                              f"{type(exc).__name__}: {str(exc)[:300]}"}
        with open(results_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str)
                     + "\n")
        done.add(qhash)
        state["processed"] = sorted(done)
        _save_state(instance_dir, state)
        summary["processed"] += 1
    return summary


def run(a):
    cfg = AutoExtendConfig.from_args(a)
    if not cfg.enabled:
        cfg.enabled = True
    if getattr(a, "once", False):
        summary = process_audit(
            a.instance_dir, config=cfg, audit=getattr(a, "audit", None),
            limit=int(getattr(a, "limit", 50) or 50),
            out=getattr(a, "out", None))
        print(json.dumps(summary, indent=2))
        return 0
    interval = max(1, int(getattr(a, "interval", 30) or 30))
    print(f"autopilot watching {a.instance_dir} every {interval}s",
          file=sys.stderr)
    try:
        while True:
            summary = process_audit(
                a.instance_dir, config=cfg,
                audit=getattr(a, "audit", None),
                limit=int(getattr(a, "limit", 50) or 50),
                out=getattr(a, "out", None))
            if summary.get("processed"):
                print(json.dumps(summary), flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0
