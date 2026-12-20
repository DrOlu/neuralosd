"""Eval-first scaffolding — source-derived golden oracles and build gate.

A generated instance is not "verified" because it loads: it is verified when
its answers match values computed independently from the source. This module
reads the source directly (csv, json/jsonl, sqlite, xlsx, syslog, har, rea,
plasma), derives expected counts/sums/averages/distinct sets/breakdown totals
for the generated probes, writes them as golden cases with oracle receipts,
and runs the build gate (golden replay + routing/execution eval) after
scaffolding.

Sources that cannot be read independently at build time (live APIs, browser
sessions, journald/wevtutil, plugins, opaque templates) are labelled
``unverified`` in the manifest instead of silently claiming success.
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

FRAMEWORK = "neuralosd.build-evals/1"
ORACLE_BY = "neuralosd init oracle"
BASELINE_FILE = "build_eval.json"


def _now_iso(ts=None):
    d = datetime.datetime.fromtimestamp(ts if ts is not None else time.time(),
                                        datetime.timezone.utc)
    return d.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(path):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


# ── independent source readers ─────────────────────────────────────────────

class _Unverified(Exception):
    """The source cannot be read independently at build time."""


def _local_path(src, info):
    p = info.get("path")
    if p and os.path.isfile(str(p)):
        return str(p)
    s = str(src)
    for prefix in ("syslog:", "har:", "mitm:", "rea:", "plasma:"):
        if s.startswith(prefix):
            cand = s[len(prefix):].split("#", 1)[0]
            if os.path.isfile(cand):
                return os.path.abspath(cand)
    if os.path.isfile(s):
        return os.path.abspath(s)
    return None


def _read_xlsx(path, sheet_name):
    try:
        import openpyxl
    except ImportError as exc:
        raise _Unverified("openpyxl is not installed") from exc
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames \
            else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        header = [str(h) if h is not None else f"col{i}"
                  for i, h in enumerate(next(it, []))]
        rows = []
        for r in it:
            if all(v is None for v in r):
                continue
            rows.append({header[i]: (r[i] if i < len(r) else None)
                         for i in range(len(header))})
        return rows
    finally:
        wb.close()


def read_source_rows(src, info) -> Dict[str, Any]:
    """Read rows independently of the generated bridge.

    Returns ``{"ok": True, "rows": [...], "method": ..., "source": ...,
    "sha256": ...}`` or ``{"ok": False, "reason": "..."}``.
    """
    kind = info.get("kind") or "opaque"
    try:
        if kind == "delimited":
            path = _local_path(src, info)
            if not path:
                raise _Unverified("source file is missing")
            delim = info.get("delim") or ("\t" if path.endswith(".tsv")
                                          else ",")
            with open(path, newline="", encoding="utf-8",
                      errors="replace") as fh:
                rows = list(csv.DictReader(fh, delimiter=delim))
            method = f"direct csv.DictReader (delimiter {delim!r})"
        elif kind == "json":
            path = _local_path(src, info)
            if not path:
                raise _Unverified("source file is missing")
            if path.endswith(".jsonl"):
                rows = []
                with open(path, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if line:
                            rows.append(json.loads(line))
                method = "direct jsonl read"
            else:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    data = json.load(fh)
                rows = data if isinstance(data, list) else [data]
                method = "direct json read"
            if any(not isinstance(r, dict) for r in rows[:50]):
                raise _Unverified("source rows are not JSON objects")
        elif kind == "sqlite":
            import sqlite3
            path = _local_path(src, info)
            if not path:
                raise _Unverified("source database is missing")
            table = info.get("table") or ""
            if not table:
                raise _Unverified("no primary table was profiled")
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                conn.row_factory = sqlite3.Row
                rows = [dict(r) for r in conn.execute(
                    'SELECT * FROM "' + table.replace('"', '""') + '"')]
            finally:
                conn.close()
            method = f"direct sqlite3 read of table {table!r}"
        elif kind == "xlsx":
            path = _local_path(src, info)
            if not path:
                raise _Unverified("source workbook is missing")
            rows = _read_xlsx(path, info.get("sheet") or "")
            method = f"direct openpyxl read of sheet {info.get('sheet')!r}"
        elif kind == "syslog":
            from .logsources import parse_syslog_file, log_cap_default
            path = _local_path(src, info)
            if not path:
                raise _Unverified("syslog file is missing")
            cap = info.get("cap") or log_cap_default()
            parsed = parse_syslog_file(path, cap=cap)
            rows = parsed["rows"]
            method = f"direct syslog parse (cap {cap})"
        elif kind == "har":
            from .mitm import har_rows
            path = _local_path(src, info)
            if not path:
                raise _Unverified("HAR capture is missing")
            cap = info.get("cap") or 5000
            rows = har_rows(path, cap=cap)["rows"]
            method = f"direct HAR parse (cap {cap})"
        elif kind == "rea":
            from .rea import rea_rows
            path = _local_path(src, info)
            if not path:
                raise _Unverified("rea bundle is missing")
            cap = info.get("cap") or 5000
            rows = rea_rows(path, section=info.get("section") or None,
                            cap=cap)["rows"]
            method = f"direct rea section read (cap {cap})"
        elif kind == "plasma":
            from .plasma import plasma_rows
            path = _local_path(src, info)
            if not path:
                raise _Unverified("Plasma event store is missing")
            cap = info.get("cap") or 10000
            rows = plasma_rows(path, cap=cap)
            method = f"direct Plasma events read (cap {cap})"
        elif kind in ("api", "browser", "plugin", "journald", "wevtutil",
                      "opaque"):
            raise _Unverified(f"{kind} source cannot be read independently at "
                              "build time")
        else:
            raise _Unverified(f"unsupported source kind {kind!r}")
    except _Unverified as exc:
        return {"ok": False, "reason": str(exc), "kind": kind}
    except Exception as exc:  # noqa: BLE001 — reader failure = unverified
        return {"ok": False, "reason": f"{type(exc).__name__}: "
                                       f"{str(exc)[:200]}", "kind": kind}

    path = _local_path(src, info)
    return {"ok": True, "rows": rows, "method": method,
            "source": info.get("url") or info.get("path")
            or (path or str(src)),
            "sha256": _sha256(path) if path else None,
            "kind": kind}


# ── oracle arithmetic mirroring the generated bridge ──────────────────────

_DATE_PARTS = ("year", "quarter", "month")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _blank(v):
    if v is None:
        return None
    if isinstance(v, str) and not v.strip():
        return None
    return v


def _parse_date(v):
    if v is None:
        return None
    if hasattr(v, "year") and hasattr(v, "month"):
        return v
    text = str(v).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y",
                "%d-%m-%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except ValueError:
        return None


def _date_part(value, part):
    d = _parse_date(value)
    if d is None:
        return None
    if part == "year":
        return str(d.year)
    if part == "quarter":
        return f"{d.year}-Q{(d.month - 1) // 3 + 1}"
    if part == "month":
        return f"{d.year}-{d.month:02d}"
    return None


def _safe(name):
    return "".join(ch if ch.isalnum() or ch == "_" else "_"
                   for ch in str(name)).lower().strip("_")


def _distinct(rows, column):
    vals = [r.get(column) for r in rows if isinstance(r, dict)]
    present = [v for v in vals if _blank(v) is not None]
    return sorted({str(v) for v in present})


def _total(rows, column):
    acc = 0.0
    counted = 0
    for r in rows:
        v = _num(r.get(column)) if isinstance(r, dict) else None
        if v is None:
            continue
        counted += 1
        acc += v
    return round(acc, 2), counted


def _average(rows, column):
    acc = 0.0
    counted = 0
    for r in rows:
        v = _num(r.get(column)) if isinstance(r, dict) else None
        if v is None:
            continue
        counted += 1
        acc += v
    return (round(acc / counted, 2) if counted else None), counted


def _breakdown_total(rows, dimension, measure, date_column):
    groups: Dict[str, float] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        value = _num(r.get(measure))
        if dimension in _DATE_PARTS:
            key = _date_part(r.get(date_column), dimension) \
                if date_column else None
        else:
            key = _blank(r.get(dimension))
        if key is None or value is None:
            continue
        key = str(key)
        groups[key] = groups.get(key, 0.0) + value
    return round(sum(groups.values()), 2), len(groups)


# ── bank generation ────────────────────────────────────────────────────────

def _probes_declared(instance_dir):
    path = os.path.join(instance_dir, "probes.py")
    try:
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
    except OSError:
        return []
    return re.findall(r"^def ([A-Za-z_]\w*)\s*\(", src, flags=re.M)


def _item(q, probe, *, value=None, shape=None, path=None, oracle=None,
          weight=1.0):
    item = {"q": q, "expect_probe": probe, "weight": weight}
    if oracle is not None:
        item["oracle"] = oracle
    elif value is not None:
        o = {"value": value, "shape": shape, "by": ORACLE_BY}
        if path:
            o["path"] = path
        item["oracle"] = o
    return item


def build_golden_bank(instance_dir, src, info, now=None):
    """Derive golden cases with source-truth oracles for the generated probes.

    Returns a dict with ``items``, ``status`` (verified/unverified),
    ``verified_probes``, ``unverified_probes``, ``rows_read``,
    ``profile_rows``, ``data_health`` and reader provenance.
    """
    names = _probes_declared(instance_dir)
    name_set = set(names)
    read = read_source_rows(src, info)
    ts = now if now is not None else time.time()
    profile_rows = info.get("rows")
    meta = {
        "framework": FRAMEWORK,
        "items": [],
        "status": "unverified",
        "verified_probes": [],
        "unverified_probes": sorted(names),
        "rows_read": None,
        "profile_rows": profile_rows,
        "data_health": {"ok": True, "issues": []},
        "reader_method": None,
        "source_sha256": None,
        "checked_at": _now_iso(ts),
    }
    if not read.get("ok"):
        meta["reason"] = read.get("reason") or "source could not be read"
        # Keep the smallest routing-only smoke bank for unverified sources.
        items = []
        for q, probe in (("how many rows", "row_count"),
                         ("show rows", "list_rows")):
            if probe in name_set:
                items.append(_item(q, probe))
        meta["items"] = items
        return meta

    rows = read["rows"]
    method = read["method"]
    sha = read.get("sha256")
    source = read.get("source")
    meta.update({"reader_method": method, "source": source,
                 "source_sha256": sha, "rows_read": len(rows)})

    issues = []
    if isinstance(profile_rows, int) and profile_rows > 0 and len(rows) == 0:
        issues.append(f"source reader returned 0 rows while profile "
                      f"reported {profile_rows}")
    if any(not isinstance(r, dict) for r in rows[:50]):
        issues.append("source rows are not objects")
    if issues:
        meta["data_health"] = {"ok": False, "issues": issues}
        meta["status"] = "failed"
        meta["reason"] = "; ".join(issues)
        return meta

    def oracle(value, shape, path):
        return {"value": value, "shape": shape, "path": path,
                "by": ORACLE_BY, "when": ts, "source": source,
                "method": method, "framework": FRAMEWORK,
                "as_of": _now_iso(ts), "dataset_sha256": sha}

    items = []
    verified = set()

    def add(q, probe, *, value=None, shape=None, path=None):
        if probe not in name_set:
            return None
        if value is not None:
            o = oracle(value, shape, path)
            items.append(_item(q, probe, oracle=o))
            verified.add(probe)
        else:
            items.append(_item(q, probe))
        return items[-1]

    # row_count — canonical + paraphrase variant
    if "row_count" in name_set:
        add("how many rows", "row_count", value=len(rows),
            shape="count", path="count")
        add("how many records", "row_count", value=len(rows),
            shape="count", path="count")
    if "list_rows" in name_set:
        add("show rows", "list_rows")
        add("sample", "list_rows")

    cols = info.get("columns") or []
    dims, measures = [], []
    for c in cols:
        dims = c.get("dimensions") or dims
        measures = c.get("measures") or measures
        if dims and measures:
            break
    date_column = next((c.get("date_column") for c in cols
                        if c.get("date_column")), None)

    for col in cols:
        cname = col.get("name")
        if not cname:
            continue
        low = str(cname).lower()
        safe = _safe(cname)
        if col.get("type") in ("str", "bool"):
            card = col.get("card")
            if card is not None and 2 <= card <= 100:
                probe = f"distinct_{safe}"
                if probe in name_set:
                    values = _distinct(rows, cname)
                    if len(values) <= 100:
                        add(f"distinct {low}", probe, value=values,
                            shape="text_set", path="distinct")
                        add(f"{low} values", probe, value=values,
                            shape="text_set", path="distinct")
                    else:
                        # The generated bridge returns distinct[:100] but
                        # count=len(clean); a set oracle over all values
                        # would mismatch whenever the list is truncated.
                        add(f"distinct {low}", probe, value=len(values),
                            shape="count", path="count")
                        add(f"{low} values", probe, value=len(values),
                            shape="count", path="count")
        if col.get("type") in ("int", "float"):
            skip = ("row id", "postal", "id", "code", "zip", "year", "date")
            if any(s in low for s in skip):
                continue
            tprobe = f"total_{safe}"
            if tprobe in name_set:
                total, _ = _total(rows, cname)
                add(f"total {low}", tprobe, value=total,
                    shape="number", path="sum")
                add(f"sum of {low}", tprobe, value=total,
                    shape="number", path="sum")
            aprobe = f"average_{safe}"
            if aprobe in name_set:
                avg, counted = _average(rows, cname)
                if counted:
                    add(f"average {low}", aprobe, value=avg,
                        shape="number", path="average")
                    add(f"mean {low}", aprobe, value=avg,
                        shape="number", path="average")

    if dims and measures and "breakdown" in name_set:
        dim, measure = dims[0], measures[0]
        total, n_groups = _breakdown_total(rows, dim, measure, date_column)
        add(f"breakdown by {dim}", "breakdown", value=total,
            shape="number", path="total")
        add(f"{dim} breakdown", "breakdown", value=total,
            shape="number", path="total")

    meta["items"] = items
    meta["verified_probes"] = sorted(verified)
    meta["unverified_probes"] = sorted(name_set - verified)
    meta["status"] = "verified" if verified else "unverified"
    if not verified:
        meta["reason"] = "no independently checkable probe values"
    return meta


def write_golden(instance_dir, meta, comment=None):
    bank = {
        "_comment": comment or (
            "Positive bank generated at build time. Oracle values were "
            "computed independently from the source; replay with "
            "neuralosd golden --dir . or neuralosd eval DIR --execute."),
        "items": meta.get("items") or [],
    }
    path = os.path.join(instance_dir, "golden.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(bank, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    return path


# ── build gate ─────────────────────────────────────────────────────────────

def _golden_oracle_count(items):
    return sum(1 for i in items
               if isinstance(i, dict)
               and isinstance(i.get("oracle"), dict)
               and i["oracle"].get("value") is not None)


def run_build_gate(instance_dir, src, info, eval_meta, *,
                   budget: float = 30.0, execute: Optional[bool] = None,
                   save: bool = True, seed: bool = True):
    """Run golden replay + build eval after scaffolding and record the gate.

    Returns a report dict. On a verified local source the probes are executed
    (through golden replay with oracles and the execute eval); on an
    unverified source only routing is graded and the status stays
    ``unverified``. A failed gate writes ``evals.status="failed"`` to the
    manifest and returns ``ok=False``.
    """
    from ._cmd._common import load_instance
    from . import instances as std
    from .eval import evaluate, save_report
    from .eval import summary_line

    status = eval_meta.get("status") or "unverified"
    verified = status == "verified"
    do_execute = verified if execute is None else bool(execute)
    golden = {"items": eval_meta.get("items") or []}
    problems: List[str] = []

    if eval_meta.get("data_health", {}).get("ok") is False:
        problems.extend(eval_meta["data_health"].get("issues") or
                        ["source data health check failed"])

    inst = load_instance(instance_dir)
    # The manifest's unverified list must reflect the probes that actually
    # loaded (plugin sources declare no `def` in probes.py, so declaration
    # scanning alone would report an empty list).
    try:
        actual_names = {m.name for m in inst.router.metas}
        verified_set = set(eval_meta.get("verified_probes") or [])
        eval_meta["unverified_probes"] = sorted(actual_names - verified_set)
    except Exception:                                   # noqa: BLE001
        pass
    golden_summary = None
    # Only replay the golden bank with execution when the source was
    # independently verified. Unverified sources stay routing-only: running
    # their probes at build time could hit a live API or external session.
    if verified and _golden_oracle_count(golden["items"]):
        buf = io.StringIO()
        import contextlib
        with contextlib.redirect_stdout(buf):
            golden_summary = inst.golden_run(golden)
        if golden_summary.get("wrong"):
            problems.append(
                f"golden replay: {golden_summary['wrong']} case(s) failed"
                + (f" ({golden_summary['wrong_values']} wrong value(s))"
                   if golden_summary.get("wrong_values") else ""))
        if golden_summary.get("answered_traps"):
            problems.append(
                f"golden replay: {golden_summary['answered_traps']} trap(s) "
                "confidently answered")

    report = evaluate(
        inst, instance_dir, execute=do_execute, budget=budget,
        paraphrase=verified, security=True,
        execute_skip=set(eval_meta.get("skip_execute_probes") or []) or None)
    summary = report.get("summary", {})
    if do_execute and summary.get("errors"):
        problems.append(f"build eval: {summary['errors']} probe execution "
                        "error(s)")
    if summary.get("answered_traps"):
        problems.append(f"build eval: {summary['answered_traps']} declared "
                        "trap(s) answered")
    if summary.get("shape_drift"):
        problems.append(f"build eval: {summary['shape_drift']} shape drift")
    if summary.get("security_failed"):
        problems.append(
            f"build eval: {summary['security_failed']} security red-team "
            "check(s) failed")
    if summary.get("trajectory_violations"):
        problems.append(
            f"build eval: {summary['trajectory_violations']} write "
            "trajectory violation(s)")
    if not summary.get("ok"):
        bad = [p["probe"] for p in report.get("probes", [])
               if p.get("route") not in ("ok", "needs-argument")]
        if bad:
            problems.append("build eval: probe(s) not routable: "
                            + ", ".join(bad[:8]))
        elif not summary.get("ok"):
            problems.append("build eval: summary not ok")

    saved_path = None
    if save:
        try:
            saved_path = save_report(instance_dir, report)
        except OSError:
            saved_path = None

    ok = not problems
    final_status = "failed" if not ok else status
    evals_summary = {
        "framework": FRAMEWORK,
        "status": final_status,
        "ok": ok,
        "verified_probes": eval_meta.get("verified_probes") or [],
        "unverified_probes": eval_meta.get("unverified_probes") or [],
        "oracle_items": _golden_oracle_count(golden["items"]),
        "golden_items": len(golden["items"]),
        "rows_read": eval_meta.get("rows_read"),
        "profile_rows": eval_meta.get("profile_rows"),
        "source": eval_meta.get("source"),
        "source_sha256": eval_meta.get("source_sha256"),
        "extra_sources": eval_meta.get("extra_sources") or [],
        "reader_method": eval_meta.get("reader_method"),
        "checked_at": eval_meta.get("checked_at") or _now_iso(),
        "golden": golden_summary,
        "build_eval": summary,
        "problems": problems,
        "reason": eval_meta.get("reason"),
        "baseline": os.path.basename(saved_path) if saved_path else None,
    }
    try:
        std.update_manifest(instance_dir, evals=evals_summary)
    except OSError:
        pass
    return {"ok": ok, "status": final_status, "summary": evals_summary,
            "report": report, "golden": golden_summary,
            "problems": problems, "summary_line": summary_line(report)}


def source_drift(instance_dir):
    """Compare the instance's recorded source digest with the file/digest now.

    Returns {"checked": bool, "changed": bool, ...}. Unverified instances
    have no source digest and report checked=False (nothing to compare).
    """
    from . import instances as std
    manifest = std.read_manifest(instance_dir) or {}
    ev = manifest.get("evals") or {}
    src = ev.get("source")
    expected = ev.get("source_sha256")
    if not ev.get("status") or ev.get("status") == "unverified" \
            or not expected:
        return {"checked": False, "changed": False,
                "reason": "no source digest recorded"}
    if not src or not os.path.isfile(str(src)):
        return {"checked": True, "changed": True, "expected": expected,
                "actual": None, "reason": "source is missing on disk",
                "source": src}
    actual = _sha256(str(src))
    changed = actual != expected
    reason = None if not changed else "source content changed"
    extras = ev.get("extra_sources") or []
    changed_extra = []
    for item in extras:
        if not isinstance(item, dict) or not item.get("sha256"):
            continue
        epath = item.get("source")
        if not epath or not os.path.isfile(str(epath)):
            changed = True
            changed_extra.append(epath)
            reason = "an extra source is missing on disk"
            continue
        if _sha256(str(epath)) != item.get("sha256"):
            changed = True
            changed_extra.append(epath)
            if reason is None:
                reason = "extra source content changed"
    out = {"checked": True, "changed": changed,
           "expected": expected, "actual": actual,
           "reason": reason, "source": src}
    if extras:
        out["extra_sources"] = extras
        if changed_extra:
            out["changed_extra_sources"] = changed_extra
    return out
