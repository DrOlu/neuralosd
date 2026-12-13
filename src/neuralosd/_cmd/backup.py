"""`neuralosd backup` — a verifiable tarball of one instance."""
import json


def run(a):
    from .. import backup

    try:
        if getattr(a, "verify", None):
            print(json.dumps(backup.verify(a.verify), indent=2,
                             ensure_ascii=False))
            return 0
        if not a.out:
            raise SystemExit("error: --out is required to create a backup")
        out = backup.create(a.instance_dir, a.out)
    except backup.BackupError as exc:
        raise SystemExit(f"error: {exc}")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0
