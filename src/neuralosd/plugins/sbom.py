"""Plugin inventory, supply-chain SBOM and conformance checks (API v2)."""
import json
import os
from typing import Any, Dict, List

from .config import check_config, layered_config, validate_config
from .loader import (CONFIG_NAME, LOCK_NAME, plugin_config, load_bundle)
from .manifest import (PluginError, load_manifest, tree_digest,
                       verify_signature)


def _tree_files(root: str) -> List[Dict[str, str]]:
    """Per-file SHA-256 inventory (stable order, caches excluded)."""
    import hashlib
    out = []
    if not root or not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in
                             ("__pycache__", ".git", "node_modules",
                              ".pytest_cache"))
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(dirpath, name)
            try:
                with open(full, "rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            out.append({"path": rel, "sha256": digest,
                        "bytes": os.path.getsize(full)})
    return out


def _resolve_entry_path(instance_dir: str, entry: Dict[str, Any]):
    path = entry.get("path")
    if not path:
        return None
    path = os.path.expanduser(str(path))
    if not os.path.isabs(path):
        path = os.path.join(instance_dir, path)
    return os.path.abspath(path)


def build_sbom(instance_dir: str, instance_name: str = None) -> Dict[str, Any]:
    """Build a CycloneDX-like SBOM for an instance's plugin inventory."""
    instance_dir = os.path.abspath(instance_dir)
    cfg = plugin_config(instance_dir)
    lock = {}
    try:
        with open(os.path.join(instance_dir, LOCK_NAME),
                  encoding="utf-8") as fh:
            data = json.load(fh)
        lock = data.get("plugins") or {} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        lock = {}
    components = []
    dependencies = []
    for raw in cfg.get("plugins") or []:
        entry = {"path": raw} if isinstance(raw, str) else dict(raw)
        path = _resolve_entry_path(instance_dir, entry)
        if not path:
            continue
        try:
            manifest = load_manifest(path)
        except PluginError as exc:
            components.append({
                "type": "application",
                "name": entry.get("name") or os.path.basename(path),
                "version": entry.get("version") or "unknown",
                "bom-ref": entry.get("name") or os.path.basename(path),
                "properties": [{"name": "neuralosd:error",
                                "value": str(exc)[:240]}]})
            continue
        digest = tree_digest(path)
        locked = lock.get(manifest.name) or {}
        ref = f"{manifest.name}@{manifest.version}"
        props = [
            {"name": "neuralosd:plugin_api", "value": manifest.plugin_api},
            {"name": "neuralosd:runtime", "value": manifest.runtime},
            {"name": "neuralosd:sandbox", "value": manifest.sandbox},
            {"name": "neuralosd:enabled", "value":
             "true" if entry.get("enabled", True) else "false"},
            {"name": "neuralosd:quarantined", "value":
             "true" if entry.get("quarantined") else "false"},
            {"name": "neuralosd:signature",
             "value": "present" if manifest.signature else "unsigned"},
            {"name": "neuralosd:kinds", "value": ",".join(manifest.kinds)},
            {"name": "neuralosd:permissions",
             "value": json.dumps(manifest.permissions, sort_keys=True)},
        ]
        if locked.get("integrity"):
            props.append({"name": "neuralosd:locked_integrity",
                          "value": str(locked["integrity"])})
        components.append({
            "type": "application",
            "name": manifest.name,
            "version": manifest.version,
            "bom-ref": ref,
            "description": manifest.description,
            "hashes": [{"alg": "SHA-256",
                        "content": digest.split(":", 1)[-1]}],
            "properties": props,
        })
        files = _tree_files(path)
        if files:
            components[-1]["properties"].append({
                "name": "neuralosd:files",
                "value": json.dumps(files, separators=(",", ":"))})
        dependencies.append({
            "ref": ref,
            "dependsOn": [f"{d}@{_plugin_version(lock, d)}"
                          for d in manifest.depends_on]})
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "name": instance_name or os.path.basename(instance_dir),
                "version": str((lock.get("_instance") or {}).get("version")
                               or "instance")},
            "properties": [
                {"name": "neuralosd:plugins_lock_schema",
                 "value": str((lock if isinstance(lock, dict) else {}).get(
                     "schema") or "")},
            ],
        },
        "components": components,
        "dependencies": dependencies,
    }


def _plugin_version(lock: Dict[str, Any], name: str) -> str:
    item = lock.get(name)
    if isinstance(item, dict) and item.get("version"):
        return str(item["version"])
    return "unknown"


def verify_instance_plugins(instance_dir: str) -> Dict[str, Any]:
    """Verify enabled plugin manifests, lock, signatures and dependency graph."""
    instance_dir = os.path.abspath(instance_dir)
    cfg = plugin_config(instance_dir)
    try:
        with open(os.path.join(instance_dir, LOCK_NAME),
                  encoding="utf-8") as fh:
            lock_doc = json.load(fh)
        lock = lock_doc.get("plugins") or {} if isinstance(lock_doc, dict) else {}
    except (OSError, ValueError):
        lock_doc, lock = {}, {}
    errors: List[str] = []
    rows: List[Dict[str, Any]] = []
    names = set()
    prepared = []
    for raw in cfg.get("plugins") or []:
        entry = {"path": raw} if isinstance(raw, str) else dict(raw)
        path = _resolve_entry_path(instance_dir, entry)
        if not path:
            row = {"name": entry.get("name") or "?", "path": None,
                   "ok": False, "errors": ["plugin entry has no path"]}
            rows.append(row)
            errors.append(f"{row['name']}: plugin entry has no path")
            continue
        try:
            manifest = load_manifest(path)
        except PluginError as exc:
            row = {"name": entry.get("name") or os.path.basename(path),
                   "path": path, "ok": False, "errors": [str(exc)]}
            rows.append(row)
            errors.append(str(exc))
            continue
        names.add(manifest.name)
        prepared.append((entry, path, manifest))
    for entry, path, manifest in prepared:
        row_errors: List[str] = []
        digest = tree_digest(path)
        locked = lock.get(manifest.name)
        if locked:
            if locked.get("version") != manifest.version:
                row_errors.append(
                    f"locked version {locked.get('version')} != "
                    f"{manifest.version}")
            if locked.get("integrity") and locked["integrity"] != digest:
                row_errors.append("integrity does not match plugins.lock")
        try:
            verify_signature(manifest)
        except PluginError as exc:
            row_errors.append(str(exc))
        config = layered_config(cfg, manifest.name, entry)
        cfg_errors = validate_config(config, manifest.config_schema,
                                     manifest.name)
        row_errors.extend(cfg_errors)
        for dep in manifest.depends_on:
            if dep not in names:
                row_errors.append(f"missing dependency: {dep}")
        ok = not row_errors
        rows.append({
            "name": manifest.name, "version": manifest.version,
            "path": path, "plugin_api": manifest.plugin_api,
            "kinds": list(manifest.kinds), "runtime": manifest.runtime,
            "sandbox": manifest.sandbox,
            "enabled": bool(entry.get("enabled", True)),
            "quarantined": bool(entry.get("quarantined")),
            "integrity": digest, "locked": bool(locked),
            "signed": bool(manifest.signature),
            "depends_on": list(manifest.depends_on),
            "ok": ok, "errors": row_errors,
        })
        if row_errors:
            errors.extend(f"{manifest.name}: {e}" for e in row_errors)
    return {"ok": not errors, "instance": instance_dir,
            "schema": (lock_doc or {}).get("schema"),
            "lock_version": (lock_doc or {}).get("lock_version", 1),
            "plugins": rows, "errors": errors}


def conformance_report(target: str) -> Dict[str, Any]:
    """Validate one plugin directory against the v2 conformance contract."""
    target = os.path.abspath(target)
    manifest = load_manifest(target)
    host_dir = target if os.path.isdir(target) else os.path.dirname(target)
    errors: List[str] = []
    warnings: List[str] = []
    bundle = load_bundle(host_dir, extra_entries=[{"path": target}])
    record = bundle.registry.records.get(manifest.name)
    if record is None:
        errors.append("plugin registered nothing")
        return {"ok": False, "plugin": manifest.name, "errors": errors,
                "warnings": warnings}
    # Every declared kind should have registered at least one capability;
    # an undeclared kind is a manifest error.
    registered = set(record.kinds_registered())
    for kind in manifest.kinds:
        if kind in ("policy_hook", "audit_sink", "probes", "source",
                    "model_provider", "backend", "transformer", "validator",
                    "retriever", "auth_provider", "secret_provider",
                    "cache_store", "state_store", "notifier",
                    "approval_channel", "exporter", "tenant_resolver",
                    "widget", "adapter", "policy_engine"):
            if kind not in registered:
                errors.append(f"manifest declares kind {kind!r} but "
                              "registered no capability of that kind")
    # Plugin API v2: probes must be namespaced or explicitly named.
    slug = manifest.name.rsplit(".", 1)[-1].lower().replace("-", "_")
    for fn in record.probes:
        meta = getattr(fn, "_probe", None)
        if meta is None:
            errors.append("registered probe missing _probe metadata")
            continue
        if not (meta.name.startswith(slug + "_") or
                meta.name.startswith(manifest.name.lower() + "_")):
            warnings.append(f"probe {meta.name!r} is not namespaced with "
                            f"{slug}_ (API v2 requires namespacing unless "
                            "register_probe(name=...) was explicit)")
    for mw in record.middlewares:
        if mw.get("stage", "").split(":")[0] not in (
                "authenticate", "resolve_tenant", "retrieve", "route",
                "validate_args", "policy", "execute", "transform_result",
                "verify", "cache", "audit", "respond", "event"):
            errors.append(f"unknown middleware stage: {mw.get('stage')!r}")
    checks = {
        "plugin_api": manifest.plugin_api,
        "kinds_declared": list(manifest.kinds),
        "kinds_registered": sorted(registered),
        "capabilities": bundle.registry.capabilities(),
        "middlewares": len(record.middlewares),
    }
    return {"ok": not errors, "plugin": manifest.name,
            "version": manifest.version, "errors": errors,
            "warnings": warnings, "checks": checks,
            "capabilities": bundle.registry.capabilities()}
