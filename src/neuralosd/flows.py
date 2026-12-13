"""Bounded multi-step flows (3.11.17).

One probe answers one question. A flow is a small, declared sequence of asks and
writes with the same guarantees: every step is a named capability, a write is
planned and applied only with a caller-supplied `approve(plan_id)`, and the flow
stops at the first failure unless the definition says otherwise.

    {"name": "ap_invoice", "steps": [
        {"ask": "open invoices for vendor acme"},
        {"probe": "create_invoice", "args": {"amount": "400"},
         "write": true}]}

    neuralosd flow --instance-dir DIR --file flow.json

Nothing here is a prompt-side loop: steps are bounded by `max_steps`, and a flow
cannot approve its own write.
"""
import json
from typing import Any, Callable, Dict, List, Optional

MAX_STEPS = 20


class FlowRefused(Exception):
    """A flow definition that cannot run as declared."""


def _refusal(exc: Exception) -> str:
    env = getattr(exc, "envelope", None) or {}
    return str(env.get("refusal_reason") or "refused")


def run_flow(inst, instance_dir: str, flow: Dict[str, Any],
             approve: Optional[Callable[[str], bool]] = None,
             max_steps: int = MAX_STEPS) -> Dict[str, Any]:
    from . import writes
    from .hitl import ConfirmRequired
    from .router import NoResults

    steps = flow.get("steps")
    if not isinstance(steps, list) or not steps:
        raise FlowRefused("flow has no steps")
    if len(steps) > max_steps:
        raise FlowRefused(f"flow has {len(steps)} steps (max {max_steps})")
    on_failure = str(flow.get("on_failure") or "stop")
    report = {"name": flow.get("name") or "flow", "steps": []}
    ok = True
    for index, step in enumerate(steps):
        row = {"step": index}
        try:
            if "ask" in step:
                try:
                    env = inst.ask(str(step["ask"]))
                    row.update({"kind": "ask", "status": env.get("mode"),
                                "probe": env.get("probe")})
                except NoResults as exc:
                    row.update({"kind": "ask", "status": "refused",
                                "reason": _refusal(exc)})
            elif "plan" in step or "write" in step:
                name = str(step.get("probe") or step.get("write"))
                meta = next((m for m in inst.router.metas if m.name == name),
                             None)
                if meta is None or not getattr(meta, "write", False):
                    raise FlowRefused(f"{name!r} is not a write probe")
                args = step.get("args") or {}
                plan = writes.plan(meta, args, instance_dir,
                                    question=row.get("ask") or "")
                row.update({"kind": "write", "probe": name,
                             "plan_id": plan["plan_id"],
                             "state": plan["state"],
                             "diff": plan.get("diff") or [],
                             "risk_class": plan.get("risk_class"),
                             "amount": plan.get("amount")})
                if step.get("apply"):
                    if approve is None or not approve(plan["plan_id"]):
                        row["status"] = "pending_approval"
                    else:
                        out = writes.apply(meta, args, instance_dir,
                                             plan_id=plan["plan_id"])
                        row.update({"status": "applied",
                                     "target": out.get("target")})
            elif "undo" in step:
                name = str(step.get("probe") or "")
                meta = next((m for m in inst.router.metas if m.name == name),
                             None)
                if meta is None:
                    raise FlowRefused(f"{name!r} is not in the menu")
                out = writes.undo(meta, instance_dir, str(step["undo"]),
                                     reason=str(step.get("reason") or "flow"))
                row.update({"kind": "undo", "status": "undone",
                             "plan_id": step["undo"],
                             "target": out.get("target")})
            else:
                raise FlowRefused("a step needs ask, write or undo")
        except (ConfirmRequired, writes.WriteRefused, FlowRefused) as exc:
            row.update({"status": "failed", "reason": str(exc)})
        report["steps"].append(row)
        if row.get("status") in ("failed", "refused",
                                   "pending_approval") and on_failure == "stop":
            ok = False
            break
    report["ok"] = ok
    return report
