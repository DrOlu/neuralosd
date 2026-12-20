"""Online evals — turn production audit traces into findings and regressions.

neuralosd already writes an append-only ask audit ledger, a chained HTTP
audit ledger, and a write journal. This module reads those production traces
offline and never needs a cloud service:

* **Error analysis** — classify every trace (answer, refusal:<reason>,
  execution error, validation failure, empty result, write pending/applied/
  refused, outcome-verification failure) and count them into a taxonomy.
* **Health findings** — execution errors, failed outcome verification, corrupt
  journal/ledger rows, open write exceptions, dropped filters.
* **Regression candidates** — a failing production trace becomes a proposed
  golden/trap case (only when the trace carries a question; hash-only API rows
  stay anonymous) with a routing proof required before `--apply-cases`.
* **Optional export** — sanitised JSONL or OTLP-JSON spans (no raw question,
  no args, no result payload) so an external tool such as Opik/any OTel
  collector can ingest the same traces; there is no runtime dependency on it.

An agent never grades its own output here: findings and candidates are derived
from deterministic ledger facts, and applying a candidate re-proves routing
with the router before touching golden.json/traps.json.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

ONLINE_EVAL_VERSION = 1


def read_jsonl(path: str, max_rows: int = 0
               ) -> Tuple[List[Dict[str, Any]], int]:
    """Tolerant JSONL reader: returns (rows, malformed_line_count).

    `max_rows > 0` keeps the newest N valid rows while streaming, bounding
    memory for a large production ledger."""
    import collections
    rows = collections.deque(maxlen=max_rows) if max_rows and max_rows > 0 \
        else []
    malformed = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
                else:
                    malformed += 1
    except FileNotFoundError:
        pass
    except OSError:
        malformed += 1
    return list(rows), malformed


def _mask_question(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        from .router import _mask_storage_value
        return _mask_storage_value(value.strip())[:500]
    except Exception:  # noqa: BLE001
        return value.strip()[:500]


def _question(row: Dict[str, Any]) -> Optional[str]:
    for key in ("question", "normalized"):
        q = row.get(key)
        if isinstance(q, str) and q.strip():
            return _mask_question(q)
    return None


def _qsha(row: Dict[str, Any]) -> Optional[str]:
    if isinstance(row.get("question_sha256"), str):
        return row["question_sha256"]
    q = _question(row)
    if q:
        return hashlib.sha256(q.encode("utf-8")).hexdigest()
    return None


def classify_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Return {category, severity, detail} for one trace row."""
    mode = str(row.get("mode") or "")
    refusal = row.get("refusal_reason")
    outcome = row.get("outcome")
    results = row.get("results")
    write = row.get("write") if isinstance(row.get("write"), dict) else {}
    verification = row.get("verification") if isinstance(
        row.get("verification"), dict) else {}
    # API ledger rows carry outcome/status rather than router mode.
    if mode:
        if mode == "refused" or refusal:
            reason = str(refusal or "unspecified")
            return {"category": f"refusal:{reason}", "severity":
                    "warn" if reason == "dropped_filter" else "info",
                    "detail": reason}
        if mode in ("pending_confirmation",):
            return {"category": "write:pending_confirmation",
                    "severity": "info", "detail": "awaiting approval"}
        if mode == "applied" or mode == "confirmed":
            v = write.get("verification")
            if isinstance(v, dict) and v.get("ok") is False:
                return {"category": "write_verification_failed",
                        "severity": "error",
                        "detail": v.get("reason") or "verification failed"}
            return {"category": f"write:{mode}", "severity": "info",
                    "detail": mode}
        if mode.endswith("-error") or (
                isinstance(results, list) and any(
                    isinstance(r, dict) and isinstance(r.get("error"), str)
                    for r in results)):
            return {"category": "execution_error", "severity": "error",
                    "detail": str(row.get("error") or "probe error")[:200]}
    if outcome is not None:
        if outcome == "refused" or refusal:
            reason = str(refusal or "unspecified")
            return {"category": f"refusal:{reason}", "severity":
                    "warn" if reason == "dropped_filter" else "info",
                    "detail": reason}
        status = row.get("status")
        if outcome == "error" or (isinstance(status, (int, float))
                                  and status >= 400):
            return {"category": "http_error", "severity": "error",
                    "detail": f"status={status}"}
        if not row.get("probe") and row.get("path") in (
                "/healthz", "/ready", "/openapi.json", "/docs"):
            return {"category": "http_probe", "severity": "info",
                    "detail": str(row.get("path"))}
        return {"category": "answer", "severity": "info",
                "detail": str(row.get("probe") or "")}
    if isinstance(results, list) and any(
            isinstance(r, dict) and isinstance(r.get("error"), str)
            for r in results):
        return {"category": "execution_error", "severity": "error",
                "detail": str((results[0] or {}).get("error"))[:200]}
    if results not in (None, [], {}):
        try:
            from .oracles import result_health
            issues = result_health(results)
        except Exception:  # noqa: BLE001
            issues = []
        if issues:
            return {"category": "validation_failure", "severity": "error",
                    "detail": "; ".join(issues)[:200]}
        level = str(verification.get("level") or "")
        if level == "execution-error":
            return {"category": "execution_error", "severity": "error",
                    "detail": "verification band execution-error"}
        return {"category": "answer", "severity": "info",
                "detail": str(row.get("probe") or "")}
    if row.get("error"):
        return {"category": "execution_error", "severity": "error",
                "detail": str(row.get("error"))[:200]}
    return {"category": "empty_result", "severity": "warn",
            "detail": "no results"}


def _existing_questions(instance_dir: str) -> Tuple[set, set]:
    golden, traps = set(), set()
    for filename, dest in (("golden.json", golden), ("traps.json", traps)):
        path = os.path.join(instance_dir, filename)
        try:
            with open(path, encoding="utf-8") as fh:
                bank = json.load(fh)
            items = bank.get("items") if isinstance(bank, dict) else bank
            for item in items or []:
                if isinstance(item, dict) and isinstance(item.get("q"), str):
                    dest.add(item["q"].strip().lower())
        except (OSError, ValueError):
            pass
    return golden, traps


def _suggest_probe(row: Dict[str, Any]) -> Optional[str]:
    if isinstance(row.get("probe"), str) and row["probe"]:
        return row["probe"]
    scores = row.get("scores")
    if isinstance(scores, list) and scores and isinstance(scores[0], dict):
        p = scores[0].get("probe")
        if isinstance(p, str) and p:
            return p
    return None


def build_candidates(instance_dir: str, rows: Iterable[Dict[str, Any]],
                     classifications: Optional[List[Dict[str, Any]]] = None
                     ) -> List[Dict[str, Any]]:
    rows = list(rows or [])
    classifications = classifications if classifications is not None else [
        classify_row(r) for r in rows]
    golden_q, trap_q = _existing_questions(instance_dir)
    out, seen = [], set()

    def add(cand):
        key = (cand.get("kind"), cand.get("question", "").lower(),
               cand.get("expect_probe"))
        if key in seen:
            return
        seen.add(key)
        out.append(cand)

    for row, cls in zip(rows, classifications):
        cat = cls["category"]
        q = _question(row)
        if not q:
            continue
        probe = _suggest_probe(row)
        if cat in ("execution_error", "validation_failure",
                   "write_verification_failed"):
            if not probe:
                continue
            if q.lower() in golden_q:
                continue
            add({"kind": "golden", "question": q, "expect_probe": probe,
                 "suite": "regression", "reason": f"production {cat}",
                 "provenance": {"source": "audit_online_eval",
                                "ts": row.get("ts"),
                                "ask_id": row.get("ask_id"),
                                "category": cat}})
        elif cat == "refusal:dropped_filter":
            add({"kind": "review", "question": q, "expect_probe": probe,
                 "reason": "production dropped_filter refusal",
                 "provenance": {"source": "audit_online_eval",
                                "ts": row.get("ts")}})
        elif cat in ("refusal:no_probe_matches", "refusal:low_coverage",
                     "refusal:args_not_extractable"):
            add({"kind": "gap", "question": q,
                 "reason": f"production {cat}",
                 "provenance": {"source": "audit_online_eval",
                                "ts": row.get("ts")}})
        if row.get("source") == "trap" and not cat.startswith("refusal:"):
            if q.lower() in trap_q:
                continue
            add({"kind": "trap", "question": q, "expect_refusal": True,
                 "refusal_reason": "no_probe_matches",
                 "suite": "security",
                 "reason": "trap answered in production",
                 "provenance": {"source": "audit_online_eval",
                                "ts": row.get("ts")}})
    return out


def analyze_instance(instance_dir: str,
                     audit_file: Optional[str] = None,
                     max_rows: int = 250000) -> Dict[str, Any]:
    instance_dir = os.path.abspath(instance_dir)
    path = audit_file or os.path.join(instance_dir, "ask_audit.jsonl")
    rows, malformed = read_jsonl(path, max_rows=max_rows)
    taxonomy: Dict[str, int] = {}
    by_severity: Dict[str, int] = {}
    refusal_reasons: Dict[str, int] = {}
    by_probe: Dict[str, int] = {}
    verification_levels: Dict[str, int] = {}
    classes: List[Dict[str, Any]] = []
    for row in rows:
        cls = classify_row(row)
        classes.append(cls)
        taxonomy[cls["category"]] = taxonomy.get(cls["category"], 0) + 1
        by_severity[cls["severity"]] = by_severity.get(
            cls["severity"], 0) + 1
        rr = row.get("refusal_reason")
        if rr:
            refusal_reasons[str(rr)] = refusal_reasons.get(str(rr), 0) + 1
        probe = _suggest_probe(row) or "(none)"
        by_probe[probe] = by_probe.get(probe, 0) + 1
        ver = row.get("verification")
        if isinstance(ver, dict) and ver.get("level"):
            lvl = str(ver["level"])
            verification_levels[lvl] = verification_levels.get(lvl, 0) + 1
    # Write journal facts (outcome verification, failed applies, exceptions).
    from . import writes
    journal_rows, journal_error = [], None
    try:
        journal_rows = writes.read_journal(instance_dir)
    except Exception as exc:  # noqa: BLE001
        journal_error = f"{type(exc).__name__}: {exc}"
    write_ops: Dict[str, int] = {}
    verify_failed = 0
    for j in journal_rows:
        op = str(j.get("op"))
        write_ops[op] = write_ops.get(op, 0) + 1
        if op == "verify" and j.get("ok") is False:
            verify_failed += 1
    open_exc = []
    try:
        open_exc = writes.open_exceptions(instance_dir)
    except Exception as exc:  # noqa: BLE001
        journal_error = journal_error or f"{type(exc).__name__}: {exc}"

    findings: List[Dict[str, Any]] = []

    def finding(severity, code, message):
        findings.append({"severity": severity, "code": code,
                         "message": message})

    refused = sum(v for k, v in taxonomy.items() if k.startswith("refusal:"))
    errors = sum(v for k, v in taxonomy.items()
                 if k in ("execution_error", "validation_failure",
                          "http_error"))
    if errors:
        finding("error", "execution_errors",
                f"{errors} execution/validation error trace(s)")
    if taxonomy.get("write_verification_failed"):
        finding("error", "write_verification_failed",
                f"{taxonomy['write_verification_failed']} write outcome "
                "verification failure(s)")
    if verify_failed:
        finding("error", "journal_verify_failed",
                f"{verify_failed} failed write verification journal row(s)")
    if journal_error:
        finding("error", "journal_unreadable", journal_error)
    if malformed:
        finding("warn", "malformed_audit_rows",
                f"{malformed} malformed audit row(s) skipped")
    if refusal_reasons.get("dropped_filter"):
        finding("warn", "dropped_filter",
                f"{refusal_reasons['dropped_filter']} dropped_filter "
                "refusal(s) — filter may be missing from a probe")
    if open_exc:
        finding("warn", "open_write_exceptions",
                f"{len(open_exc)} open write exception(s)")
    candidates = build_candidates(instance_dir, rows, classes)
    total = len(rows)
    return {
        "version": ONLINE_EVAL_VERSION,
        "ts": time.time(),
        "instance": os.path.basename(instance_dir),
        "audit_file": path,
        "total": total,
        "max_rows": max_rows,
        "malformed": malformed,
        "taxonomy": taxonomy,
        "by_severity": by_severity,
        "refusals": refused,
        "refusal_rate": round(refused / total, 4) if total else 0.0,
        "errors": errors,
        "refusal_reasons": refusal_reasons,
        "by_probe": by_probe,
        "verification_levels": verification_levels,
        "write_ops": write_ops,
        "open_exceptions": len(open_exc),
        "findings": findings,
        "candidates": candidates,
        "ok": not any(f["severity"] == "error" for f in findings),
    }


def apply_candidates(instance_dir: str, candidates: Iterable[Dict[str, Any]],
                     *, suite_default: str = "regression"
                     ) -> Dict[str, Any]:
    """Promote routing-proven golden/trap candidates into the banks.

    Only `golden` and `trap` candidates are applied; each is re-proved with
    the live router first (dry_run only — no probe execution). A candidate
    that does not prove stays held. `review`/`gap` candidates are never
    auto-applied.
    """
    from ._cmd._common import load_instance
    from . import banks
    instance_dir = os.path.abspath(instance_dir)
    inst = load_instance(instance_dir)
    golden_path = os.path.join(instance_dir, "golden.json")
    try:
        with open(golden_path, encoding="utf-8") as fh:
            bank = json.load(fh)
        existing_golden = {(i.get("q"), i.get("expect_probe"))
                           for i in (bank.get("items") or [])
                           if isinstance(i, dict)}
    except (OSError, ValueError):
        existing_golden = set()
    golden_q, trap_q = _existing_questions(instance_dir)
    summary = {"added_golden": 0, "added_traps": 0, "held": 0,
               "skipped": 0, "results": []}
    for cand in candidates or []:
        if not isinstance(cand, dict):
            summary["skipped"] += 1
            continue
        kind = cand.get("kind")
        q = cand.get("question")
        if not isinstance(q, str) or not q.strip():
            summary["skipped"] += 1
            continue
        q = q.strip()
        if kind == "golden":
            probe = cand.get("expect_probe")
            if not isinstance(probe, str) or not probe:
                summary["skipped"] += 1
                continue
            if (q, probe) in existing_golden or q.lower() in golden_q:
                summary["skipped"] += 1
                continue
            d = inst.router.dry_run(q)
            if not (d.get("would_answer") and d.get("probe") == probe):
                summary["held"] += 1
                summary["results"].append({
                    "kind": kind, "question": q, "status": "held",
                    "reason": f"does not route to {probe} yet "
                              f"(dry_run={d.get('would')}/{d.get('probe')})"})
                continue
            item = banks.record_golden(
                instance_dir, q=q, expect_probe=probe,
                suite=cand.get("suite") or suite_default,
                source="audit_online_eval",
                method="routing-proven candidate from production trace",
                by="online-eval",
                provenance=cand.get("provenance") or {
                    "source": "audit_online_eval"})
            existing_golden.add((q, probe))
            golden_q.add(q.lower())
            summary["added_golden"] += 1
            summary["results"].append({"kind": kind, "question": q,
                                       "status": "added", "item": item})
        elif kind == "trap":
            if q.lower() in trap_q:
                summary["skipped"] += 1
                continue
            d = inst.router.dry_run(q)
            if d.get("would_answer") or d.get("would") == "defer_to_model":
                summary["held"] += 1
                summary["results"].append({
                    "kind": kind, "question": q, "status": "held",
                    "reason": "currently answered/deferred — fix or keep out"})
                continue
            item = banks.record_trap(
                instance_dir, q, refusal_reason=cand.get("refusal_reason"),
                suite=cand.get("suite") or "security",
                note="promoted from production trace by online-eval",
                provenance=cand.get("provenance") or {
                    "source": "audit_online_eval"})
            trap_q.add(q.lower())
            summary["added_traps"] += 1
            summary["results"].append({"kind": kind, "question": q,
                                       "status": "added", "item": item})
        else:
            summary["skipped"] += 1
    return summary


# ── sanitised trace export (optional external sink) ───────────────────────

_SAFE_FIELDS = (
    "ts", "ask_id", "event_id", "request_id", "instance", "probe", "mode",
    "outcome", "status", "refusal_reason", "source", "surface", "agent_id",
    "session_id", "run_id", "latency_ms", "duration_ms", "menu_version",
    "gate_version", "cached", "probe_cached", "truncated", "path", "method",
)


def sanitize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Allow-list export fields; hash the question, never include payloads."""
    out = {}
    for key in _SAFE_FIELDS:
        if key in row and isinstance(row[key], (str, int, float, bool, type(None))):
            out[key] = row[key]
    qsha = _qsha(row)
    if qsha:
        out["question_sha256"] = qsha
    ver = row.get("verification")
    if isinstance(ver, dict):
        out["verification"] = {
            "level": ver.get("level"),
            "executed": ver.get("executed"),
            "results_gate": ver.get("results_gate"),
        }
    write = row.get("write")
    if isinstance(write, dict):
        wv = write.get("verification")
        out["write"] = {
            "plan_id": write.get("plan_id"),
            "state": write.get("state"),
            "verification": ({"ok": wv.get("ok"), "phase": wv.get("phase"),
                              "reason": str(wv.get("reason") or "")[:160]}
                             if isinstance(wv, dict) else None),
        }
    out["category"] = classify_row(row)["category"]
    return out


def export_traces(rows: Iterable[Dict[str, Any]], out_path: str,
                  fmt: str = "jsonl") -> Dict[str, Any]:
    """Write sanitised traces as JSONL or OTLP-JSON spans. No raw questions."""
    fmt = (fmt or "jsonl").lower()
    safe = [sanitize_row(r) for r in rows or [] if isinstance(r, dict)]
    if fmt == "jsonl":
        with open(out_path, "w", encoding="utf-8") as fh:
            for row in safe:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"path": out_path, "format": "jsonl", "rows": len(safe)}

    def _attr(key, value):
        if isinstance(value, bool):
            return {"key": key, "value": {"boolValue": value}}
        if isinstance(value, int):
            return {"key": key, "value": {"intValue": str(value)}}
        if isinstance(value, float):
            return {"key": key, "value": {"doubleValue": value}}
        return {"key": key, "value": {"stringValue": str(value)}}

    spans = []
    for row in safe:
        ts = row.get("ts") if isinstance(row.get("ts"), (int, float)) else time.time()
        ns = int(float(ts) * 1_000_000_000)
        dur = row.get("duration_ms") or row.get("latency_ms") or 0
        try:
            dur_ns = int(float(dur) * 1_000_000)
        except (TypeError, ValueError):
            dur_ns = 0
        ident = str(row.get("ask_id") or row.get("event_id")
                    or row.get("question_sha256") or ts)
        trace_id = hashlib.sha256(ident.encode()).hexdigest()[:32]
        span_id = hashlib.sha256((ident + "|span").encode()).hexdigest()[:16]
        attrs = []
        for key, value in row.items():
            if key == "ts" or value is None:
                continue
            if isinstance(value, dict):
                continue
            attrs.append(_attr(key, value))
        cat = str(row.get("category") or "")
        is_error = cat in ("execution_error", "validation_failure",
                           "write_verification_failed", "http_error")
        spans.append({
            "traceId": trace_id,
            "spanId": span_id,
            "name": f"neuralosd.{row.get('probe') or cat or 'ask'}",
            "kind": 1,
            "startTimeUnixNano": str(ns),
            "endTimeUnixNano": str(ns + max(0, dur_ns)),
            "attributes": attrs,
            "status": {"code": 2 if is_error else 1},
        })
    blob = {"resourceSpans": [{
        "resource": {"attributes": [
            _attr("service.name", "neuralosd"),
            _attr("telemetry.sdk.name", "neuralosd"),
        ]},
        "scopeSpans": [{"scope": {"name": "neuralosd.online_eval",
                                  "version": str(ONLINE_EVAL_VERSION)},
                        "spans": spans}],
    }]}
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(blob, fh, ensure_ascii=False)
        fh.write("\n")
    return {"path": out_path, "format": "otlp", "rows": len(spans)}


def online_summary_line(report: Dict[str, Any]) -> str:
    return (f"online: {report.get('total', 0)} trace(s), "
            f"refusal_rate={report.get('refusal_rate', 0):.1%}, "
            f"{report.get('errors', 0)} error(s), "
            f"{len(report.get('findings') or [])} finding(s), "
            f"{len(report.get('candidates') or [])} candidate(s)"
            + ("" if report.get("ok") else " — ATTENTION"))
