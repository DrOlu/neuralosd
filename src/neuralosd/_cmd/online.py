"""`neuralosd online` — analyze production audit traces, emit regression candidates."""
import json
import os


def run(a):
    from ..online_eval import (analyze_instance, apply_candidates, export_traces,
                               online_summary_line, read_jsonl)

    instance_dir = os.path.abspath(a.dir)
    audit_file = getattr(a, "audit_file", None)
    report = analyze_instance(instance_dir, audit_file=audit_file,
                              max_rows=int(getattr(a, "max_rows", 250000)
                                           or 0))
    applied = None
    if getattr(a, "apply_cases", False):
        applied = apply_candidates(instance_dir, report["candidates"])
        report["applied_candidates"] = applied
    exported = None
    if getattr(a, "export", None):
        path = audit_file or os.path.join(instance_dir, "ask_audit.jsonl")
        rows, _ = read_jsonl(path, max_rows=int(
            getattr(a, "max_rows", 250000) or 0))
        fmt = getattr(a, "export_format", "jsonl") or "jsonl"
        try:
            exported = export_traces(rows, a.export, fmt=fmt)
        except OSError as exc:
            raise SystemExit(f"error: cannot write export: {exc}")
        report["export"] = exported
    if getattr(a, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        print("online eval — production trace analysis")
        print("  taxonomy:")
        for k in sorted(report["taxonomy"]):
            print(f"    {k:<36} {report['taxonomy'][k]}")
        if report["findings"]:
            print("  findings:")
            for f in report["findings"]:
                print(f"    {f['severity'].upper():<5} {f['code']}: "
                      f"{f['message']}")
        if report["candidates"]:
            print(f"  candidates: {len(report['candidates'])}")
            for c in report["candidates"][:20]:
                print(f"    {c['kind']:<8} {c.get('expect_probe') or '-':<20} "
                      f"{c.get('question', '')[:70]}")
        if applied:
            print(f"  applied: {applied['added_golden']} golden, "
                  f"{applied['added_traps']} trap(s), {applied['held']} held, "
                  f"{applied['skipped']} skipped")
        if exported:
            print(f"  exported: {exported['rows']} row(s) -> "
                  f"{exported['path']} ({exported['format']})")
        print("\n" + online_summary_line(report))
    return 0 if report["ok"] else 1
