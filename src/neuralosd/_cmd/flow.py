"""`neuralosd flow` — run a bounded, declared multi-step flow."""
import json


def run(a):
    from ._common import load_instance
    from ..flows import FlowRefused, run_flow

    try:
        with open(a.file, encoding="utf-8") as fh:
            flow = json.load(fh)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: cannot read flow: {exc}")
    inst = load_instance(a.instance_dir)
    try:
        report = run_flow(inst, a.instance_dir, flow)
    except FlowRefused as exc:
        raise SystemExit(f"error: {exc}")
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return 0 if report.get("ok") else 1
