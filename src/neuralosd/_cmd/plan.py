"""`neuralosd plan` — show what a write question would change.

This is the human side of `ask` for a write probe: it routes, mints the plan and
prints the risk class, amount, checks and before/after diff. It never confirms.
"""
import json


def run(a):
    from ._common import load_instance
    from .. import writes
    from ..router import extract_args

    inst = load_instance(a.instance_dir)
    question = " ".join(a.question)
    routed = inst.router.dry_run(question)
    meta = next((m for m in inst.router.metas
                  if m.name == routed.get("probe")), None)
    if routed.get("would") == "refused" or routed.get("refusal_reason"):
        print(json.dumps(routed, indent=2, ensure_ascii=False, default=str))
        print("\nrefused — nothing to plan")
        return 1
    if meta is None or not getattr(meta, "write", False):
        print(json.dumps(routed, indent=2, ensure_ascii=False, default=str))
        print("\nnot a write probe — nothing to plan")
        return 0
    args = extract_args(meta, question) or {}
    try:
        plan = writes.plan(meta, args, a.instance_dir, question=question)
    except writes.WriteRefused as exc:
        print(json.dumps({"error": str(exc), "reason": exc.reason},
                         indent=2, ensure_ascii=False))
        return 1
    print(json.dumps(plan, indent=2, ensure_ascii=False, default=str))
    return 0
