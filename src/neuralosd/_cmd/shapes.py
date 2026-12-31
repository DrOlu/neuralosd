"""`neuralosd shapes` — observe and freeze each probe's result shape.

Recording executes every probe (a read-only call by definition; `confirm`
probes are skipped, never run unconfirmed) with the arguments its own first
trigger supplies — or with `--question name=question` when a caged argument
needs more words than the trigger carries. Nothing is cached, audited or
masked into the fingerprint: it records TYPES and KEYS, never values, so no
data (and no PII) can land in shapes.json.

Checking re-runs the same calls against the freeze and reports drift: a key
that disappeared or a type that changed is a broken probe; a key that was
added is a note.
"""
import json

from ..shapes import (ENVELOPE_FIELDS, client_view, diff_shapes,
                      find_naive_timestamps, fingerprint, load_shapes,
                      normalize_result, save_shapes)


def _samples(inst, overrides):
    """(meta, kwargs) for every probe that can be observed, or (meta, None).

    `extract_args` is the deterministic path's own extractor: the trace is
    exactly the arguments the router would hand the probe for that question.
    A caged argument the trigger cannot supply is reported, not guessed.
    """
    from ..router import extract_args

    for meta in inst.router.metas:
        q = overrides.get(meta.name) or (meta.triggers or [None])[0]
        if not q:
            yield meta, None, "no trigger to ask"
            continue
        try:
            kwargs = extract_args(meta, q)
        except Exception as e:  # noqa: BLE001 — reported per probe
            yield meta, None, f"{type(e).__name__}: {e}"
            continue
        if kwargs is None:
            yield meta, None, (f"could not extract {meta.name}'s arguments "
                               f"from {q!r} — pass --question {meta.name}=...")
            continue
        yield meta, kwargs, None


def _observe(meta, kwargs, router=None, timeout_s=None):
    """Run one probe and return (fingerprint, naive_timestamp_warnings)."""
    from ..router import _call_probe_timeout, _probe_timeout
    if timeout_s is not None:
        _to = float(timeout_s)
    elif getattr(meta, "timeout_s", None) is not None:
        _to = float(meta.timeout_s)
    elif router is not None and getattr(router, "probe_timeout_s", None) is not None:
        _to = float(router.probe_timeout_s)
    else:
        _to = _probe_timeout(None)
    pii_mask = getattr(router, "pii_mask", True) if router is not None else True
    out = _call_probe_timeout(meta.function, kwargs, _to, meta.name)
    view = normalize_result(meta.name, out, pii_mask=pii_mask)
    return fingerprint(view), find_naive_timestamps(view)


def run(a):
    from ._common import load_instance

    inst = load_instance(a.dir)
    overrides = {}
    for spec in getattr(a, "question", None) or []:
        if "=" not in spec:
            raise SystemExit("error: --question takes name=question")
        name, q = spec.split("=", 1)
        overrides[name.strip()] = q.strip()

    shapes = {} if getattr(a, "record", False) else load_shapes(a.dir)
    drift_total = 0
    timeout_total = 0
    warning_total = 0
    recorded = skipped = 0
    report = []

    for meta, kwargs, problem in _samples(inst, overrides):
        if getattr(meta, "confirm", False) or getattr(meta, "write", False):
            skipped += 1
            report.append({"probe": meta.name, "status": "skip",
                           "detail": ("write=True — never run by a shape "
                                      "freeze" if getattr(meta, "write", False)
                                      else "confirm=True — never run "
                                           "unconfirmed")})
            continue
        if problem is not None:
            skipped += 1
            report.append({"probe": meta.name, "status": "skip",
                           "detail": problem})
            continue
        from ..router import ProbeTimeoutError
        try:
            fp, warn_paths = _observe(
                meta, kwargs, inst.router,
                timeout_s=getattr(a, "case_timeout", None))
        except ProbeTimeoutError as e:
            timeout_total += 1
            report.append({"probe": meta.name, "status": "timeout",
                           "timeout": True, "detail": str(e)[:160]})
            continue
        except Exception as e:  # noqa: BLE001 — a broken probe is reported
            skipped += 1
            report.append({"probe": meta.name, "status": "error",
                           "detail": f"{type(e).__name__}: {str(e)[:160]}"})
            continue
        warnings = [{"code": "naive_timestamp", "path": p,
                     "message": "timestamp has no timezone offset/Z; use "
                                "iso8601()"} for p in warn_paths]
        warning_total += len(warnings)

        if getattr(a, "record", False):
            shapes[meta.name] = fp
            recorded += 1
            row = {"probe": meta.name, "status": "recorded", "shape": fp}
            if warnings:
                row["warnings"] = warnings
            report.append(row)
            continue

        if meta.name not in shapes:
            row = {"probe": meta.name, "status": "unfrozen",
                   "detail": "no fingerprint — run --record"}
            if warnings:
                row["warnings"] = warnings
            report.append(row)
            continue
        drift, notes = diff_shapes(shapes[meta.name], fp)
        if drift:
            drift_total += 1
            row = {"probe": meta.name, "status": "drift",
                   "drift": drift, "notes": notes}
        elif notes:
            row = {"probe": meta.name, "status": "grown", "notes": notes}
        else:
            row = {"probe": meta.name, "status": "ok"}
        if warnings:
            row["warnings"] = warnings
        report.append(row)

    if getattr(a, "record", False):
        path = save_shapes(a.dir, shapes)
        report.append({"status": "saved", "path": path,
                       "probes": recorded})

    if getattr(a, "json", False):
        print(json.dumps({"ok": not drift_total and not timeout_total,
                          "drift": drift_total, "timeouts": timeout_total,
                          "skipped": skipped, "warnings": warning_total,
                          "envelope_fields": list(ENVELOPE_FIELDS),
                          "report": report},
                         indent=2, ensure_ascii=False))
    else:
        for row in report:
            status = row.get("status")
            for w in row.get("warnings") or []:
                print(f"WARN   {row['probe']}: {w.get('message')} "
                      f"at {w.get('path')}")
            if status == "drift":
                print(f"DRIFT  {row['probe']}")
                for line in row["drift"]:
                    print(f"    {line}")
                for line in row.get("notes") or []:
                    print(f"    note: {line}")
            elif status == "grown":
                print(f"GROWN  {row['probe']}")
                for line in row["notes"]:
                    print(f"    note: {line}")
            elif status in ("skip", "error", "unfrozen", "timeout"):
                print(f"{status.upper():<6} {row['probe']}: "
                      f"{row.get('detail', '')}")
            elif status == "recorded":
                print(f"RECORDED  {row['probe']}")
            elif status == "saved":
                print(f"\nfroze {row['probes']} shape(s) -> {row['path']}")
        if not getattr(a, "record", False):
            print(f"\nshapes: {drift_total} probe(s) drifted"
                  f"{', ' + str(timeout_total) + ' timed out' if timeout_total else ''}"
                  f"{', ' + str(skipped) + ' skipped' if skipped else ''}")

    if getattr(a, "record", False):
        if timeout_total:
            raise SystemExit(1)
        return
    raise SystemExit(1 if (drift_total or timeout_total) else 0)
