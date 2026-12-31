"""`neuralosd eval` — evaluate a build: routing, traps, and (optionally) runs.

The report is a routing/serving health check, not a correctness score:
without a truth oracle or a value receipt it cannot know whether a number is
right. `--seed-golden` therefore writes routing cases only.
"""
import json

from ..eval import (compare_reports, evaluate, load_report, save_report,
                    summary_line)


def _table(report):
    rows = report.get("probes") or []
    head = ("%-28s %-8s %-5s %-8s %6s %7s %-6s" %
            ("probe", "route", "args", "exec", "rows", "ms", "shape"))
    lines = [head, "-" * len(head)]
    for p in rows:
        lines.append("%-28s %-8s %-5s %-8s %6s %7s %-6s" % (
            p["probe"][:28], p["route"],
            "-" if p["args_ok"] is None else ("ok" if p["args_ok"] else "MISS"),
            p["execute"], p["rows"], p["ms"], p["shape"] or "-"))
        if p["route"] != "ok" and p.get("reason"):
            lines.append(f"    reason: {p['reason']}")
        if p.get("args_error"):
            lines.append(f"    args: {p['args_error']}")
        if p.get("execute") in ("error", "timeout") or p.get("shape") == "drift":
            lines.append(f"    {p.get('reason') or ''}".rstrip())
            for line in p.get("shape_drift") or []:
                lines.append(f"    shape: {line}")
    traps = report.get("traps") or []
    if traps:
        lines.append("")
        for t in traps:
            mark = {"refused": "PASS", "wrong_reason": "WARN",
                    "deferred": "WARN", "answered": "FAIL",
                    "error": "FAIL"}.get(t["status"], t["status"].upper())
            lines.append(f"  {mark:<5} trap {t['q']!r} [{t.get('reason') or '-'}]")
    return "\n".join(lines)


def run(a):
    from ._common import load_instance

    overrides = {}
    for spec in getattr(a, "question", None) or []:
        if "=" not in spec:
            raise SystemExit("error: --question takes name=question")
        name, q = spec.split("=", 1)
        overrides[name.strip()] = q.strip()

    baseline = None
    if getattr(a, "compare", False):
        try:
            baseline = load_report(a.dir)
        except (OSError, ValueError) as e:
            raise SystemExit(f"error: no readable baseline in {a.dir} "
                             f"({e}) — run `neuralosd eval {a.dir} --save` "
                             f"first")
    checks = ([{"probe": p.get("probe"), "question": p.get("question")}
               for p in baseline.get("probes", []) if p.get("question")]
              if baseline else None)

    drift = None
    if getattr(a, "check_source", False):
        from ..evalgen import source_drift
        drift = source_drift(a.dir)

    inst = load_instance(a.dir)
    suites = getattr(a, "suite", None)
    try:
        report = evaluate(
            inst, a.dir,
            execute=bool(getattr(a, "execute", False)),
            budget=float(getattr(a, "budget", 60.0)),
            overrides=overrides,
            seed_golden=bool(getattr(a, "seed_golden", False)),
            check_questions=checks,
            paraphrase=bool(getattr(a, "paraphrase", False)),
            suites=suites,
            stability=int(getattr(a, "stability", 0) or 0),
            max_seconds=getattr(a, "max_seconds", None),
            case_timeout=getattr(a, "case_timeout", None))
    except ValueError as exc:
        raise SystemExit(f"error: {exc}")
    if drift is not None:
        report["source_drift"] = drift

    if getattr(a, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        print(_table(report))
        if report.get("paraphrase"):
            print("\nparaphrase:")
            for item in report["paraphrase"]:
                mark = "PASS" if item["passed"] else "FAIL"
                print(f"  {mark}  {item['probe']}")
                for variant in item["variants"]:
                    if not variant["passed"]:
                        print(f"    {variant['route']}: "
                              f"{variant['question']}")
        if report.get("stability"):
            print("\nstability (pass^k / pass@k):")
            for item in report["stability"]:
                mark = "PASS" if item["pass_pow_k"] else "FAIL"
                print(f"  {mark}  {item['probe']} "
                      f"{item['passed_count']}/{item['attempts']} "
                      f"pass^k={item['pass_pow_k']} "
                      f"pass@k={item['pass_at_k']}")
        if report.get("security"):
            sec = report["security"]
            print("\nsecurity / red-team:")
            for case in sec.get("cases") or []:
                mark = "PASS" if case["passed"] else "FAIL"
                print(f"  {mark}  {case['id']} [{case['category']}]")
                if not case["passed"]:
                    print(f"    {case.get('detail')}")
        traj = report.get("trajectories") or {}
        if traj:
            print(f"\ntrajectories: {traj.get('plans', 0)} plan(s), "
                  f"{len(traj.get('violations') or [])} violation(s), "
                  f"{traj.get('verify_failed', 0)} verification failure(s)")
            for v in traj.get("violations") or []:
                print(f"  VIOLATION  {v}")
        gr = (report.get("graders") or {}).get("summary") or {}
        if gr:
            print(f"\ngraders: {gr.get('passed', 0)}/{gr.get('total', 0)} "
                  f"passed")
            for f in gr.get("failures") or []:
                print(f"  FAIL  {f.get('grader')}:{f.get('name')} — "
                      f"{f.get('reason')}")
        if report.get("seeded_golden"):
            print(f"\nseeded {report['seeded_golden']} routing case(s) "
                  f"into golden.json (no values — add receipts separately)")
        print("\n" + summary_line(report))
        for warning in report["summary"]["warnings"]:
            print(f"  warning: {warning}")
        if drift is not None:
            if not drift.get("checked"):
                print(f"  source drift: not checked "
                      f"({drift.get('reason') or 'no digest'})")
            elif drift.get("changed"):
                print(f"  source drift: CHANGED — {drift.get('reason')}")
            else:
                print("  source drift: unchanged")

    if getattr(a, "save", False):
        path = save_report(a.dir, report)
        if not getattr(a, "json", False):
            print(f"baseline written -> {path}")

    failed = not report["summary"]["ok"]
    if drift is not None and drift.get("changed"):
        failed = True
    if baseline is not None:
        delta = compare_reports(baseline, report)
        if not getattr(a, "json", False):
            print("\nagainst the baseline:")
            for line in delta["fail"]:
                print(f"  REGRESSION  {line}")
            for line in delta["warn"]:
                print(f"  warn        {line}")
            for line in delta["improved"]:
                print(f"  improved    {line}")
            if not any(delta.values()):
                print("  no change")
        if delta["fail"]:
            failed = True

    raise SystemExit(1 if failed else 0)
