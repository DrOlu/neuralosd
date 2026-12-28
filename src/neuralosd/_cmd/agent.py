"""`neuralosd agent` — durable plan/run/observe/approve agent loops."""
import json
import sys


def _json_obj(raw, label):
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    text = str(raw)
    try:
        if text.startswith("@"):
            with open(text[1:], encoding="utf-8") as fh:
                value = json.load(fh)
        else:
            value = json.loads(text)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"error: {label} must be JSON or @FILE: {exc}")
    return value


def _loop(a):
    from ._common import load_instance
    from ..agentloop import AgentLoop
    inst = load_instance(a.instance_dir, role=getattr(a, "role", None))
    return AgentLoop(inst, a.instance_dir)


def _spec(a):
    if getattr(a, "spec", None):
        value = _json_obj(a.spec, "--spec")
        if not isinstance(value, dict):
            raise SystemExit("error: --spec must be a JSON object")
        return value
    spec = {"goal": getattr(a, "goal", None) or ""}
    steps = _json_obj(getattr(a, "steps", None), "--steps")
    if steps is not None:
        spec["steps"] = steps
    budget = _json_obj(getattr(a, "budget", None), "--budget")
    if budget is not None:
        spec["budget"] = budget
    if getattr(a, "on_failure", None):
        spec["on_failure"] = a.on_failure
    return spec


def _print(out, code=0):
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return code


def _err(exc):
    from ..agentloop import LoopError
    if isinstance(exc, LoopError):
        return _print({"ok": False, "code": exc.code, "error": str(exc),
                       **exc.extra}, 1)
    raise exc


def run(a):
    from ..agentloop import LoopError
    loop = _loop(a)
    op = getattr(a, "agent_command", None)
    try:
        if op == "plan":
            if getattr(a, "plan_id", None) and not any(
                    [getattr(a, "goal", None), getattr(a, "steps", None),
                     getattr(a, "spec", None)]):
                return _print(loop.get_plan(a.plan_id))
            plan = loop.plan(_spec(a), meta={"agent_id": "cli"})
            if getattr(a, "approve", False) and plan.get("valid"):
                plan = loop.approve_plan(
                    plan["plan_id"], approved=True,
                    by=getattr(a, "by", None) or "cli")
            return _print(plan, 0 if plan.get("valid") else 2)
        if op == "plans":
            rows = [loop.get_plan(r["plan_id"])
                    for r in loop.store.list_plans()]
            return _print({"plans": rows})
        if op == "run":
            budget = _json_obj(getattr(a, "budget", None), "--budget")
            caps = None
            if getattr(a, "capabilities", None):
                caps = [x.strip() for x in a.capabilities.split(",")
                        if x.strip()]
            spec = None
            if not getattr(a, "plan_id", None):
                spec = _spec(a)
            out = loop.start_run(
                plan_id=getattr(a, "plan_id", None),
                spec=spec,
                agent_id=getattr(a, "agent_id", None) or "cli",
                budget=budget, capabilities=caps,
                idempotency_key=getattr(a, "idempotency_key", None),
                wait=bool(getattr(a, "wait", False)))
            if getattr(a, "wait", False) and out.get("run_id"):
                out["run"] = loop.get_run(out["run_id"])
            return _print(out)
        if op == "tools":
            from ..agentloop import tool_bundle
            names = ([x.strip() for x in a.names.split(",") if x.strip()]
                     if getattr(a, "names", None) else None)
            return _print(tool_bundle(loop.router.metas, names=names,
                                      detail=getattr(a, "detail", "compact")))
        if op == "status":
            return _print(loop.get_run(a.run_id))
        if op == "events":
            return _print({"run_id": a.run_id,
                           "events": loop.events(
                               a.run_id, after=int(getattr(a, "after", 0))) })
        if op == "wait":
            return _print(loop.wait(
                a.run_id, timeout_ms=int(getattr(a, "timeout_ms", 5000))))
        if op == "cancel":
            return _print(loop.cancel(
                a.run_id, token=getattr(a, "run_token", None)))
        if op == "resume":
            out = loop.resume(a.run_id,
                              token=getattr(a, "run_token", None),
                              wait=bool(getattr(a, "wait", False)))
            return _print(out)
        if op == "approvals":
            return _print({"approvals": loop.approvals(
                status=getattr(a, "status", None))})
        if op == "decide":
            if getattr(a, "approve", False):
                approved = True
            elif getattr(a, "reject", False):
                approved = False
            else:
                raise SystemExit("error: pass --approve or --reject")
            out = loop.decide_approval(
                a.token, approved, by=getattr(a, "by", None) or "cli",
                note=getattr(a, "note", None) or "")
            if getattr(a, "wait", False):
                row = loop.store.get_approval(a.token)
                if row and row.get("run_id"):
                    out["run"] = loop.wait(
                        row["run_id"],
                        timeout_ms=int(getattr(a, "timeout_ms", 5000)))
            return _print(out)
        if op == "explain":
            from ..agentloop import explain
            return _print(explain(loop, a.ident))
        raise SystemExit(f"error: unknown agent command: {op}")
    except LoopError as exc:
        return _err(exc)
