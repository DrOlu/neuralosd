"""`neuralosd compliance` — compliance evidence pack for one instance."""
import json
import os
import sys


def run(a):
    instance_dir = os.path.abspath(getattr(a, "instance_dir", ".") or ".")
    if not os.path.isdir(instance_dir):
        print(f"error: instance dir not found: {instance_dir}",
              file=sys.stderr)
        return 2
    from ..compliance import compliance_report, set_legal_hold
    if getattr(a, "legal_hold", None):
        marker = set_legal_hold(
            instance_dir, getattr(a, "legal_hold") == "on",
            reason=getattr(a, "reason", None), by=getattr(a, "by", None))
        if not getattr(a, "json", False):
            print(f"legal hold: {'ON' if marker.get('enabled') else 'OFF'}")
    rep = compliance_report(instance_dir)
    if getattr(a, "json", False):
        print(json.dumps(rep, indent=2, default=str))
    else:
        c = rep["controls"]
        print(f"compliance evidence for {rep['instance']}")
        print(f"  plugins verified     : {c['plugins_verified']}")
        print(f"  plugins locked       : {c['plugins_locked']}"
              f" ({c.get('lock_schema') or 'no lock'})")
        print(f"  signed plugins       : {c['signed_plugins']}")
        print(f"  quarantined plugins  : {c['quarantined_plugins']}")
        print(f"  ask audit chain      : {rep['audit']['ask'].get('rows', 0)} "
              f"row(s), ok={c['audit_ask_chain_ok']}")
        print(f"  api audit chain      : {rep['audit']['api'].get('rows', 0)} "
              f"row(s), ok={c['audit_api_chain_ok']}")
        print(f"  archived audit rows  : {c['archived_audit_rows']}")
        print(f"  legal hold           : {c['legal_hold'] or 'none'}")
        print(f"  asks/refusals        : {rep['asks']['total']}/"
              f"{rep['asks']['refusals']} "
              f"(rate={rep['asks']['refusal_rate']})")
        if rep["plugins"].get("errors"):
            print("  plugin findings:")
            for err in rep["plugins"]["errors"]:
                print(f"    - {err}")
    return 0 if rep.get("ok") else 1
