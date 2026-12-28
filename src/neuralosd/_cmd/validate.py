"""`neuralosd validate` — check a question or probe call without executing."""
import json
from ._common import load_instance


def run(a):
    from ..agentloop import LoopError, validate_request
    inst = load_instance(a.instance_dir, role=getattr(a, "role", None))
    body = {}
    q = " ".join(getattr(a, "question", None) or []).strip()
    if q:
        body["question"] = q
    if getattr(a, "probe", None):
        body["probe"] = a.probe
        raw = getattr(a, "args", None)
        if raw:
            try:
                args = json.loads(raw)
            except ValueError as exc:
                raise SystemExit(f"error: --args must be JSON: {exc}")
            if not isinstance(args, dict):
                raise SystemExit("error: --args must be a JSON object")
            body["args"] = args
        else:
            body["args"] = {}
    if "question" not in body and "probe" not in body:
        raise SystemExit("error: pass a QUESTION or --probe NAME")
    try:
        out = validate_request(inst, body)
    except LoopError as exc:
        out = {"ok": False, "valid": False, "code": exc.code,
               "error": str(exc), **exc.extra}
        print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return 0 if out.get("valid") else 2
