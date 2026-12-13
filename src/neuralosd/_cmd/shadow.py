"""`neuralosd shadow` — shadow mode for generated probes.

    neuralosd shadow --instance-dir .                    # report
    neuralosd shadow --instance-dir . --evaluate         # one agreement run
    neuralosd shadow --instance-dir . --promote --min-agreement 0.9 \
        --min-runs 3 --max-age-days 14

A reason-installed probe installed with --shadow is NOT routable. It earns
its menu slot by agreeing with its recorded oracle across the shadow window.
Kills the "generated probe confidently wrong" class.
"""
import json
import os


def run(a):
    from ..loop import (shadow_evaluate, shadow_promote, shadow_report)

    instance_dir = os.path.abspath(a.instance_dir)

    if getattr(a, "candidates", False) or getattr(a, "compare_humans", None):
        from .. import shadows, writes
        if getattr(a, "candidates", False):
            print(json.dumps({"candidates": shadows.candidates(instance_dir)},
                             indent=2, ensure_ascii=False, default=str))
            return 0
        try:
            with open(a.compare_humans, encoding="utf-8") as fh:
                humans = [json.loads(line) for line in fh if line.strip()]
        except (OSError, ValueError) as exc:
            raise SystemExit(f"error: cannot read human actions: {exc}")
        plans = [{"plan_id": p["plan_id"], "probe": p["probe"],
                  "target": p["target"]} for p in writes.list_plans(instance_dir)]
        report = shadows.compare_humans(plans, humans)
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        return 0

    if getattr(a, "evaluate", False) or getattr(a, "promote", False):
        names = shadow_report(instance_dir)["shadowed"]
        if not names:
            raise SystemExit("error: no shadowed probes in this instance")
    else:
        print(json.dumps(shadow_report(instance_dir), indent=2))
        return

    if getattr(a, "evaluate", False):
        for n in names:
            try:
                r = shadow_evaluate(instance_dir, n)
                mark = "AGREES" if r["agreed"] else "DISAGREES"
                print(f"  {n}: {mark}  (value {r['value']} vs oracle "
                      f"{r['oracle']})")
            except SystemExit as e:
                print(f"  {n}: {e}")

    if getattr(a, "promote", False):
        for n in names:
            ok = shadow_promote(instance_dir, n,
                                min_agreement=a.min_agreement,
                                min_runs=a.min_runs,
                                max_age_days=a.max_age_days)
            print(f"  {n}: {'PROMOTED — now routable' if ok else 'stays in shadow'}")
