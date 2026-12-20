"""The instance home and the standard instance layout.

Every instance neuralosd creates is a subfolder of one home directory:

    ~/neuralos-instances/<name>

``NEURALOSD_INSTANCES_HOME`` overrides the parent directory (tests, CI and
operators who keep data on another volume). ``ensure_instances_home()`` is
called by the CLI entry point at startup and by the npm installer, so the
directory exists from installation onward.

The standard layout is recorded in ``instance.json``:

    {
      "schema": "neuralosd.instance/1",
      "standard_version": 1,
      "name": "...",
      "kind": "csv",
      "source": "...",
      "generator": "neuralosd init",
      "created_at": "...",
      "updated_at": "...",
      "neuralosd_version": "3.11.30"
    }

Standard files:

    instance.json    manifest (this schema)
    probes.py        @probe declarations
                     (or needle_menu.json + bridge.py for classic instances)
    golden.json      positive bank
    traps.json       refusal bank
    README.md        what the instance answers and how to run it
"""
from __future__ import annotations

import datetime
import json
import os
import re
from typing import Any, Dict, List, Optional

INSTANCES_DIRNAME = "neuralos-instances"
ENV_HOME = "NEURALOSD_INSTANCES_HOME"
MANIFEST_NAME = "instance.json"
STANDARD_SCHEMA = "neuralosd.instance/1"
STANDARD_VERSION = 1

_NAME_BAD = re.compile(r"[^A-Za-z0-9._-]+")

_DEFAULT_GOLDEN = {
    "_comment": "Positive bank. Every item must route to expect_probe. "
                "Fill from verified sessions and run: "
                "neuralosd golden --dir .",
    "items": [],
}

_DEFAULT_TRAPS = {
    "_comment": "Refusal bank. A trap PASSES only when the router refuses. "
                "A confident answer to a trap is the worst failure this "
                "system has. Add one trap per capability you deliberately "
                "did NOT build.",
    "items": [
        {"q": "xyzzy plugh", "expect_refusal": True,
         "refusal_reason": "no_probe_matches",
         "note": "nonsense must never route"},
    ],
}


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def instances_home(home: Optional[str] = None) -> str:
    """The parent directory all created instances live in."""
    if home:
        return os.path.abspath(os.path.expanduser(str(home)))
    env = os.environ.get(ENV_HOME)
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(os.path.expanduser("~"), INSTANCES_DIRNAME)


def ensure_instances_home(home: Optional[str] = None) -> str:
    """Create the instances home directory if absent and return its path."""
    path = instances_home(home)
    os.makedirs(path, exist_ok=True)
    return path


def safe_name(name: Any) -> str:
    """A single, filesystem-safe folder name for an instance.

    Spaces and punctuation become ``-``; path separators never survive, so a
    caller cannot escape the instances home. Raises ValueError when nothing
    usable remains.
    """
    raw = str(name or "").strip()
    slug = _NAME_BAD.sub("-", raw).strip(".-")
    if not slug or slug in (".", "..") or "/" in slug or "\\" in slug:
        raise ValueError(f"invalid instance name: {name!r}")
    return slug


def instance_path(name: Any, home: Optional[str] = None,
                  create_home: bool = True) -> str:
    """The standard directory for ``name``: ``<home>/<slug>``."""
    base = instances_home(home)
    if create_home:
        os.makedirs(base, exist_ok=True)
    target = os.path.join(base, safe_name(name))
    if os.path.commonpath([base, os.path.abspath(target)]) != \
            os.path.abspath(base):
        raise ValueError(f"instance path escapes home: {name!r}")
    return target


def list_instances(home: Optional[str] = None) -> List[str]:
    """Direct subfolders of the instances home that look like instances."""
    base = instances_home(home)
    if not os.path.isdir(base):
        return []
    out = []
    for entry in sorted(os.listdir(base)):
        d = os.path.join(base, entry)
        if not os.path.isdir(d):
            continue
        if os.path.isfile(os.path.join(d, "probes.py")) or \
                os.path.isfile(os.path.join(d, "needle_menu.json")):
            out.append(d)
    return out


# ── manifest ───────────────────────────────────────────────────────────────

def read_manifest(instance_dir: str) -> Optional[Dict[str, Any]]:
    """Read ``instance.json``; None when missing, unreadable or not an object."""
    path = os.path.join(instance_dir, MANIFEST_NAME)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: str, data: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def write_manifest(instance_dir: str, *, name: Optional[str] = None,
                   generator: str = "neuralosd",
                   kind: Optional[str] = None,
                   source: Optional[str] = None,
                   extra: Optional[Dict[str, Any]] = None
                   ) -> Dict[str, Any]:
    """Create or refresh ``instance.json`` atomically.

    The original ``created_at`` survives a re-run; ``updated_at`` moves.
    ``extra`` keys are merged without overriding the schema fields.
    """
    from . import __version__

    os.makedirs(instance_dir, exist_ok=True)
    existing = read_manifest(instance_dir) or {}
    now = _now()
    manifest = dict(existing)
    manifest.update({
        "schema": STANDARD_SCHEMA,
        "standard_version": STANDARD_VERSION,
        "name": name or existing.get("name")
        or os.path.basename(os.path.abspath(instance_dir)),
        "kind": kind if kind is not None else existing.get("kind"),
        "source": source if source is not None else existing.get("source"),
        "generator": generator,
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
        "neuralosd_version": __version__,
    })
    if extra:
        for key, value in extra.items():
            if key not in ("schema", "standard_version", "name"):
                manifest[key] = value
    manifest = {k: v for k, v in manifest.items() if v is not None}
    _write_json(os.path.join(instance_dir, MANIFEST_NAME), manifest)
    return manifest


def update_manifest(instance_dir: str, **fields) -> Optional[Dict[str, Any]]:
    """Merge arbitrary fields into instance.json (best effort)."""
    if not os.path.isdir(instance_dir):
        return None
    manifest = read_manifest(instance_dir) or {
        "schema": STANDARD_SCHEMA,
        "standard_version": STANDARD_VERSION,
        "name": os.path.basename(os.path.abspath(instance_dir)),
    }
    manifest.update(fields)
    manifest["schema"] = STANDARD_SCHEMA
    manifest["standard_version"] = STANDARD_VERSION
    manifest["updated_at"] = _now()
    _write_json(os.path.join(instance_dir, MANIFEST_NAME), manifest)
    return manifest


def touch_manifest(instance_dir: str, *, event: str = "build",
                   generator: str = "pi",
                   extra: Optional[Dict[str, Any]] = None
                   ) -> Optional[Dict[str, Any]]:
    """Record a build event in the manifest, creating a minimal one if absent.

    Returns the updated manifest, or None when the manifest cannot be written
    (read-only/removed directory) — callers treat it as best-effort metadata.
    """
    if not os.path.isdir(instance_dir):
        return None
    existing = read_manifest(instance_dir) or {}
    now = _now()
    unknown = {k: v for k, v in existing.items()
               if k not in ("schema", "standard_version", "name", "kind",
                            "source", "generator", "created_at", "updated_at",
                            "neuralosd_version", "last_build")}
    last = {"at": now, "event": event, "generator": generator}
    if extra:
        last.update(extra)
    unknown["last_build"] = last
    return write_manifest(
        instance_dir,
        name=existing.get("name"),
        generator=existing.get("generator") or generator,
        kind=existing.get("kind") or "probes",
        source=existing.get("source"),
        extra=unknown)


# ── standard files ─────────────────────────────────────────────────────────

def _valid_bank(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("items"), list)


def scaffold_standard(instance_dir: str, *, name: Optional[str] = None,
                      generator: str = "neuralosd",
                      kind: Optional[str] = None,
                      source: Optional[str] = None,
                      extra: Optional[Dict[str, Any]] = None,
                      readme: Optional[str] = None
                      ) -> Dict[str, Any]:
    """Ensure the standard files exist and write the manifest.

    Existing banks and README are NEVER overwritten — this is safe to call on
    an existing instance to fill in only what is missing. Returns
    ``{"manifest": ..., "added": [...]}``.
    """
    os.makedirs(instance_dir, exist_ok=True)
    added: List[str] = []
    golden = os.path.join(instance_dir, "golden.json")
    if not os.path.isfile(golden):
        _write_json(golden, dict(_DEFAULT_GOLDEN))
        added.append("golden.json")
    traps = os.path.join(instance_dir, "traps.json")
    if not os.path.isfile(traps):
        _write_json(traps, dict(_DEFAULT_TRAPS))
        added.append("traps.json")
    readme_path = os.path.join(instance_dir, "README.md")
    if not os.path.isfile(readme_path) and readme is not None:
        with open(readme_path, "w", encoding="utf-8") as fh:
            fh.write(readme)
        added.append("README.md")
    manifest_path = os.path.join(instance_dir, MANIFEST_NAME)
    if not os.path.isfile(manifest_path):
        added.append(MANIFEST_NAME)
    manifest = write_manifest(instance_dir, name=name, generator=generator,
                              kind=kind, source=source, extra=extra)
    return {"manifest": manifest, "added": added}


def _infer_kind(instance_dir: str) -> Optional[str]:
    if os.path.isfile(os.path.join(instance_dir, "needle_menu.json")):
        return "menu"
    if os.path.isfile(os.path.join(instance_dir, "probes.py")):
        return "probes"
    return None


def fix_instance(instance_dir: str, *, name: Optional[str] = None
                 ) -> Dict[str, Any]:
    """Adopt an existing instance into the standard layout.

    Adds missing instance.json / golden.json / traps.json / README.md without
    touching any file that already exists. Refuses a directory that is not an
    instance at all.
    """
    instance_dir = os.path.abspath(instance_dir)
    if not os.path.isdir(instance_dir):
        raise ValueError(f"not a directory: {instance_dir}")
    if _infer_kind(instance_dir) is None:
        raise ValueError(f"not an instance (no probes.py or needle_menu.json): "
                         f"{instance_dir}")
    display = name or os.path.basename(instance_dir.rstrip(os.sep))
    readme = (f"# {display}\n\nStandard neuralOS instance.\n\n"
              "Files: `instance.json` (manifest), `probes.py` or "
              "`needle_menu.json`, `golden.json`, `traps.json`.\n\n"
              f"```bash\nneuralosd ask --instance-dir {instance_dir} "
              "\"how many rows\"\n```\n")
    res = scaffold_standard(
        instance_dir, name=display, generator="neuralosd instances --fix",
        kind=_infer_kind(instance_dir), readme=readme)
    return {"path": instance_dir, "added": res["added"],
            "manifest": res["manifest"]}


def check_standard(instance_dir: str) -> Dict[str, Any]:
    """Check one directory against the standard instance layout."""
    instance_dir = os.path.abspath(instance_dir)
    issues: List[str] = []
    manifest = read_manifest(instance_dir)
    if manifest is None:
        issues.append(f"missing or unreadable {MANIFEST_NAME}")
    else:
        schema = manifest.get("schema")
        if schema != STANDARD_SCHEMA:
            issues.append(
                f"{MANIFEST_NAME} schema is {schema!r} "
                f"(expected {STANDARD_SCHEMA!r})")
        elif manifest.get("standard_version") != STANDARD_VERSION:
            issues.append(
                f"{MANIFEST_NAME} standard_version is "
                f"{manifest.get('standard_version')!r} "
                f"(expected {STANDARD_VERSION})")
        if not manifest.get("name"):
            issues.append(f"{MANIFEST_NAME} has no name")
    if not os.path.isfile(os.path.join(instance_dir, "probes.py")) and \
            not os.path.isfile(os.path.join(instance_dir,
                                            "needle_menu.json")):
        issues.append("no probes.py or needle_menu.json")
    for bank in ("golden.json", "traps.json"):
        p = os.path.join(instance_dir, bank)
        if not os.path.isfile(p):
            issues.append(f"missing {bank}")
        elif not _valid_bank(p):
            issues.append(f"{bank} is not a valid bank "
                          "({'items': [...]})")
    if not os.path.isfile(os.path.join(instance_dir, "README.md")):
        issues.append("missing README.md")
    return {
        "ok": not issues,
        "issues": issues,
        "path": instance_dir,
        "name": (manifest or {}).get("name")
        or os.path.basename(instance_dir.rstrip(os.sep)),
        "manifest": manifest,
    }


def survey(home: Optional[str] = None,
           names: Optional[List[str]] = None) -> Dict[str, Any]:
    """Check every instance under the home directory (optionally a subset)."""
    base = instances_home(home)
    dirs = list_instances(base)
    if names:
        wanted = {safe_name(n) for n in names}
        dirs = [d for d in dirs if os.path.basename(d) in wanted]
    reports = [check_standard(d) for d in dirs]
    return {
        "home": base,
        "standard": STANDARD_SCHEMA,
        "standard_version": STANDARD_VERSION,
        "ok": all(r["ok"] for r in reports),
        "instances": reports,
    }
