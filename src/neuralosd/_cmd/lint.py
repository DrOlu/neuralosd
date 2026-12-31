"""`neuralosd lint` — trigger-collision linter over a menu, instance, or dir."""
import json
import os


def run(a):
    from ..lint import TriggerLinter

    target = a.menu
    instance_dir = None
    if os.path.isdir(target) or target.endswith(".py"):
        from ._common import load_instance
        inst = load_instance(target)
        menu = inst.menu
        instance_dir = os.path.abspath(target if os.path.isdir(target)
                                       else os.path.dirname(target))
    elif os.path.isfile(target):
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
        menu = data.get("menu", data) if isinstance(data, dict) else data
        instance_dir = os.path.dirname(os.path.abspath(target))
    else:
        raise SystemExit(f"error: no such menu/instance: {target}")

    report = TriggerLinter(menu, top=a.top).lint()
    if instance_dir and os.path.isdir(instance_dir):
        from ..lint import scan_naive_timestamps_source
        findings = scan_naive_timestamps_source(instance_dir)
        report["naive_timestamps"] = findings
        report["warnings"] = findings
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    collisions = report.get("collisions", report.get("collision_groups", [])) \
        if isinstance(report, dict) else []
    naive = report.get("naive_timestamps") or [] if isinstance(report, dict) else []
    hard = report.get("hard") if isinstance(report, dict) else None
    if collisions or naive or hard:
        raise SystemExit(1)
    # trigger_spam is advisory: >=3 near-duplicate trigger variants is a
    # review signal (the shape that once gamed the routing breadth term),
    # not a routing error — legitimate paraphrase clusters trip it too.