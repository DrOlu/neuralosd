"""`neuralosd missions` — run agent-loop mission evals and print metrics."""
import json
from ._common import load_instance


def run(a):
    from ..missions import load_scenarios, run_missions
    inst = load_instance(a.instance_dir, role=getattr(a, "role", None))
    scenarios = None
    if getattr(a, "scenario", None):
        try:
            scenarios = load_scenarios(a.scenario)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"error: cannot read scenario file: {exc}")
    summary = run_missions(
        inst, a.instance_dir, scenarios=scenarios,
        include_write=bool(getattr(a, "include_write", False)))
    print(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    return 0 if summary.get("ok") else 1
