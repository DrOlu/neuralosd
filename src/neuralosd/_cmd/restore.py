"""`neuralosd restore` — verify a tarball, then restore it into a directory."""
import json


def run(a):
    from .. import backup

    try:
        out = backup.restore(a.file, a.instance_dir,
                                force=bool(getattr(a, "force", False)))
    except backup.BackupError as exc:
        raise SystemExit(f"error: {exc}")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
