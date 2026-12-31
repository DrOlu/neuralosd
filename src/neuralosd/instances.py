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




# ── fleet health / last-known freshness ────────────────────────────────────

def _tail_json_rows(path: str, max_bytes: int = 2_000_000,
                    max_rows: int = 2000) -> List[Dict[str, Any]]:
    """Read at most the last `max_rows` JSONL objects near the file tail."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return []
    if size <= 0:
        return []
    start = max(0, size - max_bytes)
    try:
        with open(path, "rb") as fh:
            fh.seek(start)
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = raw.splitlines()
    if start > 0 and lines:
        lines = lines[1:]                     # partial first line
    out = []
    for line in lines[-max_rows:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _count_probes_files(instance_dir: str) -> Optional[int]:
    menu_path = os.path.join(instance_dir, "needle_menu.json")
    if os.path.isfile(menu_path):
        try:
            with open(menu_path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return len(data)
            if isinstance(data, dict):
                for key in ("menu", "probes"):
                    if isinstance(data.get(key), list):
                        return len(data[key])
        except (OSError, ValueError):
            pass
    probes_path = os.path.join(instance_dir, "probes.py")
    if os.path.isfile(probes_path):
        try:
            import ast
            with open(probes_path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            n = 0
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in node.decorator_list:
                        fn = dec.func if isinstance(dec, ast.Call) else dec
                        name = (fn.attr if isinstance(fn, ast.Attribute)
                                else fn.id if isinstance(fn, ast.Name)
                                else "")
                        if name == "probe":
                            n += 1
                            break
            if n:
                return n
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and \
                                target.id == "PROBES" and \
                                isinstance(node.value, (ast.List, ast.Tuple)):
                            return len(node.value.elts)
        except Exception:
            pass
    return None


def _activity_and_freshness(instance_dir: str) -> Dict[str, Any]:
    """Latest menu_version plus last-known freshness from cache/audit."""
    latest_ts = -1.0
    menu_version = None
    best = None      # (sort_key, payload_env, meta)
    cache_path = os.path.join(instance_dir, ".ask_cache.json")
    try:
        with open(cache_path, encoding="utf-8") as fh:
            cache = json.load(fh)
        entries = list(cache.values()) if isinstance(cache, dict) else []
    except (OSError, ValueError):
        entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        try:
            ts = float(entry.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        mv = entry.get("menu_version") or payload.get("menu_version")
        if mv and ts >= latest_ts:
            latest_ts = ts
            menu_version = mv
        if payload.get("data_as_of") or isinstance(
                payload.get("freshness"), dict):
            if best is None or ts >= best[0]:
                best = (ts, payload, entry.get("freshness_contract") or {})
    audit_path = os.path.join(instance_dir, "ask_audit.jsonl")
    for row in _tail_json_rows(audit_path):
        try:
            ts = float(row.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        mv = row.get("menu_version")
        if mv and ts >= latest_ts:
            latest_ts = ts
            menu_version = mv
        if row.get("data_as_of") or isinstance(row.get("freshness"), dict):
            if best is None or ts >= best[0]:
                contract = {}
                if isinstance(row.get("freshness_contract"), dict):
                    contract = row["freshness_contract"]
                best = (ts, row, contract)
    out = {"menu_version": menu_version,
           "freshness": {"state": "unknown", "age_seconds": None,
                          "max_age_s": None, "checked_at": None},
           "data_as_of": None, "last_checked_at": None,
           "health": "unknown"}
    if best is None:
        return out
    ts, payload, contract = best
    stored = payload.get("freshness") if isinstance(
        payload.get("freshness"), dict) else {}
    data_as_of = payload.get("data_as_of")
    last_checked = (stored.get("checked_at") or payload.get("checked_at")
                    or payload.get("checked_utc"))
    if not last_checked:
        from .probe import iso8601_timestamp
        last_checked = iso8601_timestamp(ts)
    fresh = {
        "state": stored.get("state") or "unknown",
        "age_seconds": stored.get("age_seconds"),
        "max_age_s": stored.get("max_age_s"),
        "checked_at": last_checked,
    }
    for _gk in ("grace_s", "grace_until"):
        if stored.get(_gk) is not None:
            fresh[_gk] = stored[_gk]
    # Re-evaluate the age against now where a timestamp/max_age is known so a
    # fleet page does not show a month-old answer as fresh.
    if data_as_of:
        try:
            from .router import _freshness_envelope
            raw = dict(contract) if isinstance(contract, dict) else {}
            raw.setdefault("max_age_s", stored.get("max_age_s"))
            if raw.get("kind") is None:
                raw["kind"] = "timestamp"
            raw["data_as_of"] = data_as_of
            _dao, computed, _warn = _freshness_envelope(None, raw)
            if stored.get("state") == "stale" or computed.get("state") == "stale":
                fresh["state"] = "stale"
            elif computed.get("state") == "fresh":
                fresh["state"] = "fresh"
            if computed.get("age_seconds") is not None:
                fresh["age_seconds"] = computed["age_seconds"]
            for _gk in ("grace_s", "grace_until"):
                if computed.get(_gk) is not None:
                    fresh[_gk] = computed[_gk]
                elif _gk in fresh:
                    fresh.pop(_gk, None)
            fresh["checked_at"] = computed.get("checked_at") or last_checked
            last_checked = fresh["checked_at"]
        except Exception:
            pass
    state = fresh.get("state") if fresh.get("state") in (
        "fresh", "stale") else "unknown"
    out.update({"health": state, "data_as_of": data_as_of,
                "freshness": fresh, "last_checked_at": last_checked})
    return out


def instance_health(instance_dir: str, router: Any = None) -> Dict[str, Any]:
    """Fleet-listing fields for one instance directory (never loads code)."""
    instance_dir = os.path.abspath(instance_dir)
    manifest = read_manifest(instance_dir) or {}
    info = _activity_and_freshness(instance_dir)
    probes = _count_probes_files(instance_dir)
    menu_version = info.get("menu_version")
    if router is not None:
        probes = len(getattr(router, "metas", []) or [])
        menu_version = getattr(router, "menu_version", menu_version)
    elif menu_version is None:
        # No audit/cache evidence yet: safely load to report the live menu
        # version/probe count; a broken instance stays reported as unknown.
        try:
            from ._cmd._common import load_instance
            inst = load_instance(instance_dir)
            r = getattr(inst, "router", inst)
            probes = len(getattr(r, "metas", []) or [])
            menu_version = getattr(r, "menu_version", menu_version)
        except BaseException:
            pass
    return {
        "name": manifest.get("name")
        or os.path.basename(instance_dir.rstrip(os.sep)),
        "path": instance_dir,
        "menu_version": menu_version,
        "probes": int(probes) if probes is not None else 0,
        "probe_count": int(probes) if probes is not None else 0,
        "health": info.get("health") or "unknown",
        "data_as_of": info.get("data_as_of"),
        "freshness": info.get("freshness"),
        "last_checked_at": info.get("last_checked_at"),
    }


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
    health = instance_health(instance_dir)
    return {
        "ok": not issues,
        "issues": issues,
        "path": instance_dir,
        "name": (manifest or {}).get("name")
        or os.path.basename(instance_dir.rstrip(os.sep)),
        "manifest": manifest,
        **{k: health[k] for k in ("menu_version", "probes", "probe_count",
                                  "health", "data_as_of", "freshness",
                                  "last_checked_at")},
    }


def survey(home: Optional[str] = None,
           names: Optional[List[str]] = None,
           health: bool = False) -> Dict[str, Any]:
    """Check every instance under the home directory (optionally a subset).

    With `health=True` each instance is loaded to report its live
    menu_version/probe count; without it only files/cache/audit are read.
    Freshness/health fields are always present (unknown when no evidence).
    """
    base = instances_home(home)
    dirs = list_instances(base)
    if names:
        wanted = {safe_name(n) for n in names}
        dirs = [d for d in dirs if os.path.basename(d) in wanted]
    reports = []
    for d in dirs:
        rep = check_standard(d)
        if health:
            try:
                from ._cmd._common import load_instance
                inst = load_instance(d)
                router = getattr(inst, "router", inst)
                h = instance_health(d, router=router)
                for k in ("menu_version", "probes", "probe_count", "health",
                          "data_as_of", "freshness", "last_checked_at"):
                    rep[k] = h[k]
            except BaseException:
                pass
        reports.append(rep)
    return {
        "home": base,
        "standard": STANDARD_SCHEMA,
        "standard_version": STANDARD_VERSION,
        "ok": all(r["ok"] for r in reports),
        "instances": reports,
    }
