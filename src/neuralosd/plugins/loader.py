"""Load enabled plugins for one instance.

Discovery is explicit: an instance enables plugins in `plugins.json` (or the
caller passes `--plugin-dir`). Nothing is auto-loaded from the network, and a
plugin that is enabled but broken fails loudly rather than silently changing
the menu.
"""
import hashlib
import importlib
import importlib.util
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .api import PluginContext
from .config import check_config, layered_config
from .manifest import (PluginError, PluginManifest, load_manifest,
                       tree_digest, verify_signature)
from .providers import fallback_from_provider, provider_from_spec
from .registry import Registry

CONFIG_NAME = "plugins.json"
LOCK_NAME = "plugins.lock"


@dataclass
class PluginBundle:
    registry: Registry = field(default_factory=Registry)
    config: Dict[str, Any] = field(default_factory=dict)
    process_plugins: List[Any] = field(default_factory=list)
    skipped: List[Dict[str, Any]] = field(default_factory=list)
    fingerprint: str = ""

    def probes(self):
        return self.registry.probes()

    def provider(self, name: str):
        return self.registry.provider(name)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def plugin_config(instance_dir: str) -> Dict[str, Any]:
    data = _read_json(os.path.join(instance_dir, CONFIG_NAME))
    return data if isinstance(data, dict) else {}


def _load_module_from_dir(directory: str, name: str):
    path = os.path.join(directory, "plugin.py")
    if not os.path.isfile(path):
        raise PluginError(f"plugin module not found: {path}")
    modname = f"neuralosd_plugin_{name.replace('.', '_')}"
    spec = importlib.util.spec_from_file_location(modname, path)
    if spec is None or spec.loader is None:
        raise PluginError(f"cannot import plugin module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[modname] = module
    # Compile the CURRENT source directly instead of SourceFileLoader's
    # bytecode cache: a same-second same-size edit would otherwise execute a
    # stale __pycache__ copy while the reported digest says the code changed.
    try:
        with open(path, "rb") as fh:
            source = importlib.util.decode_source(fh.read())
        exec(compile(source, path, "exec"), module.__dict__)
    except Exception as exc:
        raise PluginError(
            f"cannot import plugin module {path}: "
            f"{type(exc).__name__}: {exc}") from exc
    finally:
        sys.modules.pop(modname, None)
    return module


def _entry_path(entry: Dict[str, Any], instance_dir: Optional[str] = None):
    raw = entry.get("path")
    if not raw:
        return None
    path = os.path.expanduser(str(raw))
    if not os.path.isabs(path) and instance_dir:
        path = os.path.join(instance_dir, path)
    return os.path.abspath(path)


def _plugin_fingerprint(manifest: PluginManifest, effective_config: Any,
                        record_digest: str = "") -> str:
    """Stable digest of plugin identity + code + effective config.

    Any change to a plugin's code, manifest, effective config or declared
    capabilities changes this value, which is mixed into the router cache
    keys so a cached answer can never bypass a tightened policy/transformer.
    """
    h = hashlib.sha256()
    payload = {
        "name": manifest.name,
        "version": manifest.version,
        "schema": getattr(manifest, "schema", ""),
        "plugin_api": getattr(manifest, "plugin_api", ""),
        "kinds": sorted(getattr(manifest, "kinds", []) or []),
        "config": effective_config,
        "digest": record_digest,
    }
    if manifest.path and os.path.isdir(manifest.path):
        try:
            payload["tree_digest"] = tree_digest(manifest.path)
        except Exception:                                  # noqa: BLE001
            payload["tree_digest"] = "unavailable"
    h.update(json.dumps(payload, sort_keys=True, default=str).encode("utf-8"))
    return h.hexdigest()[:32]


def _resolve_register(entry: Dict[str, Any], manifest: PluginManifest,
                      instance_dir: Optional[str] = None):
    if entry.get("path"):
        directory = _entry_path(entry, instance_dir)
        module = _load_module_from_dir(directory, manifest.name)
        register = getattr(module, "register", None)
        if register is None:
            raise PluginError(f"{directory}/plugin.py has no register(ctx)")
        return register, directory
    spec = entry.get("entrypoint") or manifest.entrypoint
    if not spec or ":" not in spec:
        raise PluginError(
            f"{manifest.name}: entrypoint must be 'module:attribute'")
    module_name, attr = spec.split(":", 1)
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise PluginError(f"{manifest.name}: cannot import {module_name}: "
                          f"{exc}") from exc
    register = getattr(module, attr, None)
    if register is None:
        raise PluginError(f"{manifest.name}: {module_name} has no {attr}")
    return register, os.path.dirname(getattr(module, "__file__", "") or "")


def _entry_manifest(entry: Dict[str, Any],
                    instance_dir: Optional[str] = None) -> PluginManifest:
    if entry.get("path"):
        return load_manifest(_entry_path(entry, instance_dir))
    if entry.get("manifest"):
        mpath = entry["manifest"]
        if not os.path.isabs(str(mpath)) and instance_dir:
            mpath = os.path.join(instance_dir, str(mpath))
        return load_manifest(mpath)
    spec = entry.get("entrypoint")
    if spec and ":" in spec:
        module_name = spec.split(":", 1)[0]
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            raise PluginError(f"cannot import {module_name}: {exc}") from exc
        manifest = getattr(module, "MANIFEST", None)
        if manifest is not None:
            return load_manifest(manifest)
        dist_meta = getattr(module, "__version__", "0")
        return load_manifest({
            "schema": "neuralosd.plugin/1",
            "name": entry.get("name") or module_name.rsplit(".", 1)[-1],
            "version": str(dist_meta), "plugin_api": "1",
            "kinds": entry.get("kinds") or ["probes"],
            "entrypoint": spec,
        })
    raise PluginError(f"plugin entry has no path/manifest/entrypoint: {entry}")


def _check_policy(instance_dir: str, manifest: PluginManifest) -> None:
    config = plugin_config(instance_dir)
    allow = config.get("allow")
    if isinstance(allow, list) and manifest.name not in allow:
        raise PluginError(
            f"{manifest.name} is not in plugins.json allow list")
    lock = _read_json(os.path.join(instance_dir, LOCK_NAME))
    if isinstance(lock, dict):
        locked = (lock.get("plugins") or {}).get(manifest.name)
        if locked:
            if locked.get("version") != manifest.version:
                raise PluginError(
                    f"{manifest.name}: locked version {locked.get('version')} "
                    f"does not match {manifest.version}")
            if locked.get("integrity"):
                actual = tree_digest(manifest.path or ".")
                if actual != locked["integrity"]:
                    raise PluginError(
                        f"{manifest.name}: integrity does not match "
                        f"plugins.lock (code changed since lock)")
    verify_signature(manifest)


def _resolve_secret_refs(value: Any, manifest: PluginManifest) -> Any:
    """Resolve explicit `{"$secret": "env:FOO"}` config references."""
    if isinstance(value, dict):
        if set(value.keys()) == {"$secret"} and isinstance(
                value["$secret"], str):
            ref = value["$secret"]
            perms = manifest.permissions or {}
            grant = perms.get("secrets")
            allowed = (grant is True or grant == "*" or
                       (isinstance(grant, (list, tuple)) and
                        (ref in grant or "*" in grant)))
            if not allowed:
                raise PluginError(
                    f"{manifest.name}: config secret {ref!r} requires "
                    "permissions.secrets grant")
            from ..apisources import resolve_secret
            try:
                resolved = resolve_secret(ref)
            except SystemExit as exc:
                raise PluginError(
                    f"{manifest.name}: cannot resolve config secret "
                    f"{ref!r}: {exc}") from exc
            return resolved
        return {k: _resolve_secret_refs(v, manifest) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_secret_refs(v, manifest) for v in value]
    return value


def _topo_order(prepared: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Order plugins by manifest `depends_on`, refusing missing/cycles."""
    by_name = {}
    for item in prepared:
        name = item["manifest"].name
        if name in by_name:
            raise PluginError(f"duplicate enabled plugin name: {name}")
        by_name[name] = item
    for item in prepared:
        manifest = item["manifest"]
        for dep in manifest.depends_on:
            if dep == manifest.name:
                raise PluginError(f"{manifest.name}: plugin depends on itself")
            if dep not in by_name:
                raise PluginError(
                    f"{manifest.name}: depends on {dep!r}, which is not "
                    "enabled")
    ordered: List[Dict[str, Any]] = []
    state: Dict[str, int] = {}

    def visit(name: str, stack: List[str]):
        mark = state.get(name, 0)
        if mark == 1:
            raise PluginError("plugin dependency cycle: " +
                              " -> ".join(stack + [name]))
        if mark == 2:
            return
        state[name] = 1
        for dep in by_name[name]["manifest"].depends_on:
            visit(dep, stack + [name])
        state[name] = 2
        ordered.append(by_name[name])

    for item in prepared:
        visit(item["manifest"].name, [])
    return ordered


def load_bundle(instance_dir: str, read_only: bool = False,
                plugin_dirs: Optional[List[str]] = None,
                extra_entries: Optional[List[Dict]] = None) -> PluginBundle:
    config = plugin_config(instance_dir)
    entries: List[Dict[str, Any]] = []
    disabled = set(config.get("disabled") or [])
    for raw in config.get("plugins") or []:
        entry = {"path": raw} if isinstance(raw, str) else dict(raw)
        if not entry.get("enabled", True):
            continue
        if entry.get("quarantined"):
            continue
        if entry.get("name") and entry.get("name") in disabled:
            continue
        entries.append(entry)
    for directory in plugin_dirs or []:
        entries.append({"path": os.path.abspath(os.path.expanduser(directory))})
    entries.extend(extra_entries or [])
    bundle = PluginBundle(registry=Registry(), config=config)

    # Load manifests first so dependency ordering and bundle filtering can be
    # resolved before any plugin code executes.
    prepared: List[Dict[str, Any]] = []
    for entry in entries:
        manifest = _entry_manifest(entry, instance_dir)
        if manifest.name in disabled:
            bundle.skipped.append({"name": manifest.name,
                                   "reason": "disabled"})
            continue
        prepared.append({"entry": entry, "manifest": manifest})
    profile = config.get("profile") or config.get("bundle")
    bundles = config.get("bundles") or config.get("profiles") or {}
    if profile:
        if not isinstance(bundles, dict) or not isinstance(
                bundles.get(str(profile)), list):
            raise PluginError(f"unknown plugin bundle/profile: {profile!r}")
        allowed = set(str(x) for x in bundles[str(profile)])
        prepared = [item for item in prepared
                    if item["manifest"].name in allowed]
    prepared = _topo_order(prepared)

    fingerprints: Dict[str, str] = {}
    try:
        for item in prepared:
            entry, manifest = item["entry"], item["manifest"]
            layers = layered_config(config, manifest.name, entry)
            effective = _resolve_secret_refs(layers, manifest)
            check_config(effective, manifest.config_schema, manifest.name)
            if manifest.runtime == "process":
                if not manifest.path and entry.get("path"):
                    manifest.path = _entry_path(entry, instance_dir)
                _check_policy(instance_dir, manifest)
                from .host import ProcessPlugin
                plugin = ProcessPlugin(manifest, config=effective)
                bundle.process_plugins.append(plugin)
                record = plugin.record
                try:
                    bundle.registry.add(record)
                except Exception:
                    bundle.process_plugins.pop()
                    try:
                        plugin.shutdown()
                    except Exception:                      # noqa: BLE001
                        pass
                    raise
                fingerprints[manifest.name] = _plugin_fingerprint(
                    manifest, effective, getattr(record, "digest", ""))
                continue
            register, directory = _resolve_register(entry, manifest,
                                                    instance_dir)
            manifest.path = manifest.path or directory
            _check_policy(instance_dir, manifest)
            ctx = PluginContext(
                manifest, instance_dir, config=effective,
                read_only=read_only,
                config_by_tenant=entry.get("config_by_tenant") or {},
                config_by_role=entry.get("config_by_role") or {},
                state_store=bundle.registry.state_store(),
                registry=bundle.registry)
            try:
                if isinstance(register, type):
                    register().register(ctx)
                elif hasattr(register, "register") and not callable(register):
                    register.register(ctx)
                else:
                    register(ctx)
            except PluginError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise PluginError(
                    f"{manifest.name}: registration failed: "
                    f"{type(exc).__name__}: {exc}") from exc
            bundle.registry.add(ctx.record)
            if ctx.state_store is None:
                ctx.state_store = bundle.registry.state_store()
            fingerprints[manifest.name] = _plugin_fingerprint(
                manifest, effective, getattr(ctx.record, "digest", ""))
    except Exception:
        close_bundle(bundle)
        raise
    if fingerprints:
        h = hashlib.sha256()
        h.update(json.dumps(fingerprints, sort_keys=True).encode("utf-8"))
        bundle.fingerprint = h.hexdigest()[:32]
    return bundle


def close_bundle(bundle) -> None:
    """Shut down any out-of-process plugins owned by a bundle (best effort)."""
    for plugin in list(getattr(bundle, "process_plugins", None) or []):
        try:
            plugin.shutdown()
        except Exception:                                  # noqa: BLE001
            pass


def attach_provider(inst, spec: Optional[str] = None) -> None:
    """Select a model provider (CLI spec > plugins.json) and install it."""
    bundle = getattr(inst, "plugins", None)
    config = plugin_config(getattr(inst, "state_dir", ".") or ".")
    spec = spec or config.get("model_provider")
    if not spec:
        return
    provider = None
    if bundle is not None:
        provider = bundle.registry.provider(str(spec).split(":", 1)[0])
    if provider is None:
        provider = provider_from_spec(str(spec))
    inst.model_provider = provider
    inst.router.model_fallback = fallback_from_provider(provider)


def apply_to_instance(inst, instance_dir: str, model_provider: Optional[str] = None,
                      plugin_dirs: Optional[List[str]] = None,
                      read_only: bool = False) -> PluginBundle:
    bundle = load_bundle(instance_dir, read_only=read_only,
                         plugin_dirs=plugin_dirs)
    if bundle.probes():
        provenance = {}
        for fn in bundle.probes():
            meta = getattr(fn, "_probe", None)
            if meta is None:
                continue
            found = bundle.registry.provenance(meta.name)
            if found:
                provenance[meta.name] = found
        inst.add_probes(bundle.probes(), provenance=provenance)
    inst.plugins = bundle
    inst.router.audit_sinks = bundle.registry.audit_sinks()
    inst.router.policy_hooks = bundle.registry.policy_hooks()
    inst.router._plugin_audit_sinks = list(inst.router.audit_sinks)
    inst.router._plugin_policy_hooks = list(inst.router.policy_hooks)
    inst.router.plugin_registry = bundle.registry
    inst.router.plugin_fingerprint = bundle.fingerprint
    inst.router.exporters = bundle.registry.exporters()
    inst.router.notifiers = bundle.registry.notifiers()
    inst.router.approval_channels = bundle.registry.approval_channels()
    cache_store = bundle.registry.cache_store(
        (bundle.config or {}).get("cache_store")
        if isinstance((bundle.config or {}).get("cache_store"), str) else None)
    if cache_store is not None:
        inst.router.cache_store = cache_store
    state_store = bundle.registry.state_store(
        (bundle.config or {}).get("state_store")
        if isinstance((bundle.config or {}).get("state_store"), str) else None)
    if state_store is not None:
        inst.router.state_store = state_store
    inst.plugin_provenance = {
        record.name: {"version": record.manifest.version,
                      "digest": record.digest}
        for record in bundle.registry.records.values()}
    attach_provider(inst, model_provider)
    return bundle
