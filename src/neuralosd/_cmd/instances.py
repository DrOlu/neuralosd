"""`neuralosd instances` — list and check the standard instance home.

    neuralosd instances              list every instance under ~/neuralos-instances
    neuralosd instances --check      exit 1 if any is missing standard files
    neuralosd instances --fix        add missing instance.json / banks / README
    neuralosd instances sales --json show one instance as JSON
"""
import json
import os


def run(a):
    from .. import instances as std

    names = list(getattr(a, "names", None) or [])
    home = std.instances_home(getattr(a, "home", None))
    fix = bool(getattr(a, "fix", False))
    check = bool(getattr(a, "check", False)) or fix

    if fix:
        std.ensure_instances_home(home)
        for d in std.list_instances(home):
            if names and os.path.basename(d) not in \
                    {std.safe_name(n) for n in names}:
                continue
            rep = std.check_standard(d)
            if not rep["ok"]:
                try:
                    std.fix_instance(d)
                except ValueError:
                    pass

    report = std.survey(home, names or None,
                        health=bool(getattr(a, "health", False)))
    if getattr(a, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        rows = report["instances"]
        print(f"instances home: {report['home']}")
        if not rows:
            print("  (no instances yet — create one with: "
                  "neuralosd init --source FILE --name NAME)")
        else:
            width = max(len(r["name"]) for r in rows)
            for r in rows:
                status = "ok" if r["ok"] else "NONSTANDARD"
                detail = "" if r["ok"] else " — " + "; ".join(r["issues"])
                health_txt = ""
                if getattr(a, "health", False):
                    health_txt = (f"  [{r.get('health', 'unknown')}"
                                  f", probes={r.get('probes', 0)}"
                                  f", data_as_of={r.get('data_as_of') or '-'}]")
                print(f"  {r['name']:<{width}}  {status:<11} {r['path']}"
                      f"{health_txt}{detail}")
            bad = sum(1 for r in rows if not r["ok"])
            print(f"\n{len(rows)} instance(s), {len(rows) - bad} standard"
                  + (f", {bad} nonstandard" if bad else ""))
    if check and not report["ok"]:
        return 1
    return 0
