"""`neuralosd writes` — inspect and undo write plans.

A write probe never executes on `ask`: it mints a plan and waits for a
confirmation. This command is the operator's side of that journal — what was
planned, what was applied, and the undo of one applied target.

Undo needs the probe's own `undo` callable, so the instance is loaded by name.
A plan without a declared undo is reported, never guessed around.
"""
import json

from .. import writes


def _meta(inst, probe_name):
    return next((m for m in inst.router.metas if m.name == probe_name), None)


def _out(a, rows, **extra):
    if getattr(a, "json", False):
        print(json.dumps({"plans": rows, **extra}, indent=2,
                         ensure_ascii=False, default=str))
        return
    if not rows:
        print("no write plans")
        return
    for row in rows:
        print("%-16s %-9s %-28s %s" % (
            row.get("plan_id"), row.get("state") or "-",
            row.get("probe"), row.get("target") or "-"))


def run(a):
    from ._common import load_instance

    if not getattr(a, "list", False) and not getattr(a, "show", None) \
            and not getattr(a, "undo", None) \
            and not getattr(a, "exceptions", False):
        a.list = True

    if getattr(a, "exceptions", False):
        try:
            rows = writes.exceptions(a.instance_dir)
        except writes.WriteRefused as exc:
            raise SystemExit(f"error: {exc}")
        if getattr(a, "json", False):
            print(json.dumps({"exceptions": rows}, indent=2,
                             ensure_ascii=False, default=str))
        else:
            if not rows:
                print("no write exceptions")
            for row in rows:
                print("%-16s %-24s %s" % (
                    row.get("plan_id"), row.get("probe"),
                    row.get("reason")))
        return 0

    if getattr(a, "undo", None):
        inst = load_instance(a.instance_dir)
        rows = [r for r in writes.read_journal(a.instance_dir)
                if r.get("plan_id") == a.undo]
        if not rows:
            raise SystemExit(f"error: no write plan {a.undo!r}")
        probe_name = next((r.get("probe") for r in rows if r.get("probe")), None)
        meta = _meta(inst, probe_name) if probe_name else None
        if meta is None:
            raise SystemExit(
                f"error: probe {probe_name!r} is no longer in the menu; "
                f"the plan cannot be undone from here")
        try:
            out = writes.undo(meta, a.instance_dir, a.undo,
                              reason=getattr(a, "reason", "") or "",
                              operator=getattr(a, "operator", "") or "cli")
        except writes.WriteRefused as exc:
            raise SystemExit(f"error: {exc}")
        if getattr(a, "json", False):
            print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
        else:
            print("undone %s (%s)" % (out["plan_id"], out["target"]))
        return 0

    try:
        rows = writes.list_plans(a.instance_dir)
    except writes.WriteRefused as exc:
        raise SystemExit(f"error: {exc}")
    if getattr(a, "show", None):
        rows = [r for r in rows if r.get("plan_id") == a.show]
        if not rows:
            raise SystemExit(f"error: no write plan {a.show!r}")
    _out(a, rows)
    return 0
