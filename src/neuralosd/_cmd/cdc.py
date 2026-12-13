"""`neuralosd cdc` — one SQL change-data-capture poll."""
import json


def run(a):
    import re

    from .. import cdc

    query = a.query
    if not query:
        if not a.table or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",
                                            a.table):
            raise SystemExit("error: --query or a plain --table is required")
        query = f"SELECT * FROM {a.table}"
    try:
        out = cdc.run_once(a.instance_dir, a.db, query,
                              a.watermark, name=a.name, cap=a.cap)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"error: {exc}")
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return 0
