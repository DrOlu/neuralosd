"""Instance backup, restore and migration (3.11.17).

An instance is code + banks + state, not a database. Backup is a tarball with a
manifest that records a sha256 per file; restore verifies the manifest before it
writes anything and refuses a non-empty target unless `--force`. Migration is a
schema version in `state.json`: a newer version is refused by name, an older one
runs its steps and bumps the file.
"""
import hashlib
import json
import os
import tarfile
import time
from typing import Any, Dict, List, Optional

FILES = ("probes.py", "bridge.py", "instance.py", "models.py",
         "needle_menu.json", "golden.json", "traps.json", "shapes.json",
         "acl.json", "router.json", "components.json", "state.json")
SCHEMA_VERSION = 1
MANIFEST = "manifest.json"


class BackupError(Exception):
    """A backup that cannot be verified or restored safely."""


def _digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def manifest(instance_dir: str) -> Dict[str, Any]:
    files = {}
    for name in FILES:
        path = os.path.join(instance_dir, name)
        if os.path.isfile(path):
            files[name] = {"sha256": _digest(path),
                            "size": os.path.getsize(path)}
    return {"version": 1, "created": time.time(), "files": files}


def create(instance_dir: str, out_path: str) -> Dict[str, Any]:
    data = manifest(instance_dir)
    if not data["files"]:
        raise BackupError(f"no instance files in {instance_dir}")
    with tarfile.open(out_path, "w:gz") as tar:
        for name in data["files"]:
            tar.add(os.path.join(instance_dir, name), arcname=name)
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        import io
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(payload)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(payload))
    return {"archive": out_path, "files": len(data["files"]),
            "sha256": _digest(out_path)}


def _hash_stream(handle) -> str:
    h = hashlib.sha256()
    while True:
        chunk = handle.read(65536)
        if not chunk:
            break
        h.update(chunk)
    return h.hexdigest()


def verify(path: str) -> Dict[str, Any]:
    try:
        with tarfile.open(path, "r:gz") as tar:
            member = tar.extractfile(MANIFEST)
            if member is None:
                raise BackupError(f"{path} has no {MANIFEST}")
            data = json.loads(member.read().decode("utf-8"))
            if not isinstance(data, dict) or not isinstance(
                    data.get("files"), dict):
                raise BackupError(f"{path}: manifest is not an object with "
                                  "a files map")
            files = data["files"]
            if not files:
                raise BackupError(f"{path}: manifest lists no files")
            for name, want in files.items():
                if not isinstance(name, str) or os.path.basename(name) != name \
                        or name not in FILES:
                    raise BackupError(
                        f"{path}: manifest names a disallowed file {name!r}")
                if not isinstance(want, dict):
                    raise BackupError(f"{path}: invalid manifest entry for "
                                      f"{name!r}")
                handle = tar.extractfile(name)
                if handle is None:
                    raise BackupError(f"archive is missing {name}")
                got = _hash_stream(handle)
                if got != want.get("sha256"):
                    raise BackupError(f"{name} does not match its manifest")
    except BackupError:
        raise
    except (OSError, tarfile.TarError, ValueError) as exc:
        raise BackupError(f"cannot verify {path}: {exc}")
    return {"archive": path, "files": len(files), "ok": True,
            "manifest": files}


def restore(path: str, instance_dir: str, force: bool = False) -> Dict[str, Any]:
    report = verify(path)
    allowed = set(report.get("manifest") or {})
    if os.path.isdir(instance_dir) and os.listdir(instance_dir) and not force:
        raise BackupError(
            f"{instance_dir} is not empty — pass --force to overwrite")
    os.makedirs(instance_dir, exist_ok=True)
    restored = []
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name == MANIFEST:
                continue
            name = os.path.basename(member.name)
            if not name or name not in allowed or not member.isfile():
                continue
            if os.path.basename(name) != name or name not in FILES:
                continue
            src = tar.extractfile(member)
            if src is None:
                continue
            target = os.path.join(instance_dir, name)
            tmp = target + ".tmp"
            with open(tmp, "wb") as dst:
                while True:
                    chunk = src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
            os.replace(tmp, target)
            restored.append(name)
    return {"restored": instance_dir, "archive": path,
            "files": len(restored)}


def migrate(instance_dir: str) -> Dict[str, Any]:
    """Run the schema steps an older instance needs; refuse a newer one."""
    path = os.path.join(instance_dir, "state.json")
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    version = int(state.get("schema_version") or 1)
    if version > SCHEMA_VERSION:
        raise BackupError(
            f"instance schema v{version} is newer than this engine "
            f"(v{SCHEMA_VERSION}) — upgrade the runtime")
    steps: List[str] = []
    while version < SCHEMA_VERSION:
        version += 1
        steps.append(f"schema v{version - 1} -> v{version}")
    state["schema_version"] = version
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, ensure_ascii=False)
    return {"schema_version": version, "steps": steps}
