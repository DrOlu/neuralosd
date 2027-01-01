"""Audit retention, export and version stamps (3.11.17).

The ledger is only evidence if it is (a) attributable to a version of the
engine/model/weights, (b) exportable to the auditor's tool, and (c) kept for as
long as the data class demands.

    neuralosd audit --export out.jsonl --since 2026-01-01
    neuralosd audit --prune --older-than 90 [--apply]

Retention is applied to the ROW ledgers (`ask_audit.jsonl`, `write_journal.jsonl`,
`write_exceptions.jsonl`). The hash-chained `audit.jsonl` is never pruned row by
row — that would break the chain — it is archived WHOLE, and a `chain_break` row
records the archive file so a verifier can follow the seam.
"""
import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional

ROW_LEDGERS = ("ask_audit.jsonl", "write_journal.jsonl",
               "write_exceptions.jsonl")
CHAIN_LEDGER = "audit.jsonl"


def stamp() -> Dict[str, str]:
    """The version stamp every exported row carries."""
    import neuralosd
    model = os.environ.get("NEURALOSD_MODEL_VERSION") or ""
    weights = os.environ.get("NEURALOSD_WEIGHTS_SHA256") or ""
    return {"engine_version": getattr(neuralosd, "__version__", ""),
            "model_version": model, "weights_sha256": weights}


def _read(path: str) -> List[Dict[str, Any]]:
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except FileNotFoundError:
        pass
    return rows


def export_rows(instance_dir: str, since: Optional[float] = None,
                until: Optional[float] = None) -> List[Dict[str, Any]]:
    """Every ledger row in the window, with its kind and version stamp."""
    out = []
    base = stamp()
    for name in ROW_LEDGERS + (CHAIN_LEDGER,):
        for row in _read(os.path.join(instance_dir, name)):
            ts = row.get("ts")
            if since is not None and (ts is None or ts < since):
                continue
            if until is not None and (ts is None or ts > until):
                continue
            out.append({**base, "_ledger": name, **row})
    out.sort(key=lambda r: r.get("ts") or 0)
    return out


def write_export(instance_dir: str, path: str,
                 since: Optional[float] = None,
                 until: Optional[float] = None) -> int:
    rows = export_rows(instance_dir, since, until)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return len(rows)


def retention_days() -> int:
    try:
        return max(0, int(os.environ.get("NEURALOSD_RETENTION_DAYS", "90")))
    except ValueError:
        return 90


def prune(instance_dir: str, now: Optional[float] = None,
          days: Optional[int] = None, apply: bool = False) -> Dict[str, Any]:
    """Drop old ROW-ledger rows; archive the chained ledger whole.

    `apply=False` reports only. A row with no `ts` is kept: a row we cannot date
    is not a row we may delete.
    """
    days = retention_days() if days is None else days
    cut = (now if now is not None else time.time()) - days * 86400
    report = {"cutoff": cut, "files": {}, "archived": None, "apply": apply}
    try:
        from .compliance import legal_hold_active
        if legal_hold_active(instance_dir):
            report["legal_hold"] = True
            report["skipped"] = "legal hold active"
            return report
    except Exception:                                     # noqa: BLE001
        pass
    for name in ROW_LEDGERS:
        path = os.path.join(instance_dir, name)
        rows = _read(path)
        keep = [r for r in rows if (r.get("ts") is None or r["ts"] >= cut)]
        report["files"][name] = {"kept": len(keep), "dropped": len(rows) - len(keep)}
        if apply and len(keep) != len(rows):
            tmp = path + ".prune"
            with open(tmp, "w", encoding="utf-8") as fh:
                for row in keep:
                    fh.write(json.dumps(row, ensure_ascii=False,
                                          default=str) + "\n")
            os.replace(tmp, path)
    chain = os.path.join(instance_dir, CHAIN_LEDGER)
    if os.path.isfile(chain):
        report["archived"] = archive_chain(instance_dir, now=now, days=days,
                                           apply=apply)
    return report


def archive_chain(instance_dir: str, now: Optional[float] = None,
                  days: Optional[int] = None,
                  apply: bool = False) -> Optional[Dict[str, Any]]:
    """Copy the whole hash-chained ledger to `audit_archive/` when it is old."""
    days = retention_days() if days is None else days
    cut = (now if now is not None else time.time()) - days * 86400
    path = os.path.join(instance_dir, CHAIN_LEDGER)
    if not os.path.isfile(path):
        return None
    mtime = os.path.getmtime(path)
    if mtime >= cut:
        return {"file": CHAIN_LEDGER, "due": False}
    out_dir = os.path.join(instance_dir, "audit_archive")
    out = os.path.join(out_dir, "audit-%d.jsonl" % int(mtime))
    if apply:
        os.makedirs(out_dir, exist_ok=True)
        with open(path, "rb") as src, open(out, "wb") as dst:
            dst.write(src.read())
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": "chain_break", "ts": time.time(),
                                   "archive": os.path.relpath(out, instance_dir)},
                                  ensure_ascii=False) + "\n")
    return {"file": CHAIN_LEDGER, "due": True, "archive": out,
            "apply": apply}
