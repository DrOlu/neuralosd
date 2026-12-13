"""`neuralosd migrate` — run the schema steps an instance needs."""
import json


def run(a):
    from .. import backup

    try:
        out = backup.migrate(a.instance_dir)
    except backup.BackupError as exc:
        raise SystemExit(f"error: {exc}")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
