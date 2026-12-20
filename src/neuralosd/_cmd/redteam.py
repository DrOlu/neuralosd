"""`neuralosd redteam` — deterministic prompt-injection & trust red-team suite."""
import json


def run(a):
    from ._common import load_instance
    from ..redteam import redteam_summary_line, run_redteam

    inst = load_instance(a.dir)
    report = run_redteam(inst, a.dir)
    if getattr(a, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        print("prompt-injection / trust red-team")
        for case in report["cases"]:
            mark = "PASS" if case["passed"] else "FAIL"
            print(f"  {mark:<4} {case['id']:<28} "
                  f"[{case['category']}] {case['detail']}")
        print("\n" + redteam_summary_line(report))
    return 0 if report["summary"]["ok"] else 1
