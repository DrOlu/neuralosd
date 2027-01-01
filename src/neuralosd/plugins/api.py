"""The in-process plugin API (v1).

A plugin receives one context and may add capabilities through it. It cannot
remove or replace core behaviour: the context exposes only registration
methods, never the router, the gate or the audit chain.
"""
import logging
import re
from typing import Any, Callable, Dict, List, Optional

from ..router import plugin_context
from .manifest import PluginError, PluginManifest
from .registry import PluginRecord


class Plugin:
    """Convenience base class; a plain object with `register(ctx)` also works."""

    manifest: Optional[PluginManifest] = None

    def register(self, ctx: "PluginContext") -> None:  # pragma: no cover
        raise NotImplementedError

    def health(self) -> Dict[str, Any]:
        return {"ok": True}

    def shutdown(self) -> None:
        return None


def _slug(name: str) -> str:
    tail = name.rsplit(".", 1)[-1]
    return re.sub(r"[^a-z0-9]+", "_", tail.lower()).strip("_") or "plugin"


class PluginContext:
    def __init__(self, manifest: PluginManifest, instance_dir: str,
                 config: Optional[Dict[str, Any]] = None,
                 read_only: bool = False, *,
                 config_by_tenant: Optional[Dict[str, Any]] = None,
                 config_by_role: Optional[Dict[str, Any]] = None,
                 state_store: Any = None, registry: Any = None):
        self.manifest = manifest
        self.instance_dir = instance_dir
        self.config = dict(config or manifest.config or {})
        self._config_by_tenant = dict(config_by_tenant or {})
        self._config_by_role = dict(config_by_role or {})
        self.read_only = read_only
        self.state_store = state_store
        self.registry = registry
        self.logger = logging.getLogger(f"neuralosd.plugin.{manifest.name}")
        self.record = PluginRecord(manifest=manifest)
        self._names: set = set()
        self._events: List[tuple] = []

    # -- permissions / config ---------------------------------------------
    def has_permission(self, capability: str, target: Any = None) -> bool:
        """True when the manifest grants `capability` (optionally target).

        Capability grants are declarative and checked at every runtime API
        this context exposes; the host enforces process-level restrictions
        separately.
        """
        perms = self.manifest.permissions or {}
        if capability not in perms:
            # safe default: read-only introspection is always allowed
            return capability in ("read_only", "context")
        grant = perms.get(capability)
        if grant is True:
            return True
        if grant is False or grant is None:
            return False
        if target is None:
            return bool(grant)
        if isinstance(grant, str):
            return grant == "*" or str(target).startswith(grant)
        if isinstance(grant, (list, tuple, set)):
            return "*" in grant or str(target) in grant
        return bool(grant)

    def require_permission(self, capability: str, target: Any = None) -> None:
        if not self.has_permission(capability, target):
            raise PluginError(
                f"{self.manifest.name}: permission {capability!r} is not "
                f"granted in the manifest" +
                (f" for {target!r}" if target is not None else ""))

    def config_for(self, tenant: Optional[str] = None,
                   role: Optional[str] = None) -> Dict[str, Any]:
        """Layered effective config: base < tenant < role."""
        out = dict(self.config)
        if tenant and isinstance(self._config_by_tenant.get(tenant), dict):
            out.update(self._config_by_tenant[tenant])
        if role and isinstance(self._config_by_role.get(role), dict):
            out.update(self._config_by_role[role])
        return out

    def resolve_secret(self, ref: str) -> str:
        """Resolve a vault/env secret reference as this plugin.

        Plugin secret_providers registered earlier in the bundle are consulted
        first; `env:`/`scrt:`/`op:` references fall back to the core resolver.
        """
        self.require_permission("secrets", ref)
        if self.registry is not None and hasattr(self.registry,
                                                 "secret_providers"):
            for _name, provider in self.registry.secret_providers().items():
                try:
                    fn = (getattr(provider, "resolve", None)
                          or (provider if callable(provider) else None))
                    if fn is None:
                        continue
                    value = fn(str(ref))
                    if value is not None:
                        return str(value)
                except Exception:                          # noqa: BLE001
                    continue
        from ..apisources import resolve_secret
        try:
            return resolve_secret(str(ref))
        except SystemExit as exc:
            raise PluginError(f"{self.manifest.name}: secret {ref!r}: {exc}")

    def state_get(self, key: str, default: Any = None) -> Any:
        self.require_permission("state", key)
        if self.state_store is not None:
            return self.state_store.get(self._state_key(key), default)
        return default

    def state_set(self, key: str, value: Any) -> None:
        self.require_permission("state", key)
        if self.read_only:
            raise PluginError(f"{self.manifest.name}: read-only context")
        if self.state_store is None:
            raise PluginError(f"{self.manifest.name}: no state store attached")
        self.state_store.set(self._state_key(key), value)

    def _state_key(self, key: str) -> str:
        return f"plugin:{self.manifest.name}:{key}"

    def emit_event(self, name: str, payload: Optional[Dict] = None) -> None:
        """Invoke observe hooks registered for one event (exception-safe)."""
        for event, fn in list(self._events):
            if event != name:
                continue
            try:
                if callable(fn):
                    fn(dict(payload or {}))
                elif hasattr(fn, "handle"):
                    fn.handle(dict(payload or {}))
            except Exception:                              # noqa: BLE001
                self.logger.warning("event hook failed", exc_info=True)

    # -- capabilities ------------------------------------------------------
    def register_probe(self, fn: Callable, *, name: Optional[str] = None,
                       golden: Optional[List[Dict]] = None,
                       traps: Optional[List[Dict]] = None) -> Callable:
        meta = getattr(fn, "_probe", None)
        if meta is None:
            raise PluginError(
                f"{self.manifest.name}: register_probe needs a @probe function")
        if name:
            meta.name = name
        else:
            slug = _slug(self.manifest.name)
            if not meta.name.lower().startswith(slug + "_"):
                meta.name = f"{slug}_{meta.name}"
        if meta.name in self._names:
            raise PluginError(f"{self.manifest.name}: duplicate probe "
                              f"{meta.name!r} inside one plugin")
        self._names.add(meta.name)
        record = self.record

        def wrapped(*args, **kwargs):
            provenance = record.digest
            with plugin_context(self.manifest.name, self.manifest.version,
                                provenance):
                return fn(*args, **kwargs)

        wrapped.__name__ = meta.name
        wrapped._probe = meta
        wrapped._plugin = self.manifest.name
        meta.function = wrapped
        record.probes.append(wrapped)
        if golden:
            meta._plugin_golden = list(golden)
        if traps:
            meta._plugin_traps = list(traps)
        return wrapped

    def register_provider(self, name: str, provider: Any) -> None:
        if not hasattr(provider, "select"):
            raise PluginError(f"{self.manifest.name}: a model provider needs "
                              "select(question, menu)")
        self.record.providers[name] = provider

    def register_source(self, name: str, source: Any) -> None:
        if not hasattr(source, "profile") and not callable(source):
            raise PluginError(f"{self.manifest.name}: a source plugin needs "
                              "profile(spec) or a callable")
        self.record.sources[name] = source

    def register_backend(self, name: str, factory: Callable) -> None:
        if not callable(factory):
            raise PluginError(f"{self.manifest.name}: a backend must be a "
                              "factory")
        self.record.backends[name] = factory

    def register_audit_sink(self, sink: Any) -> None:
        if not callable(getattr(sink, "write", None)) and not callable(sink):
            raise PluginError(f"{self.manifest.name}: an audit sink needs "
                              "write(row) or be callable")
        self.record.audit_sinks.append(sink)

    def register_policy_hook(self, hook: Any) -> None:
        if not callable(hook):
            raise PluginError(f"{self.manifest.name}: a policy hook must be "
                              "callable")
        self.record.policy_hooks.append(hook)

    # -- API v2 capabilities ----------------------------------------------
    def register_transformer(self, name: str, fn: Any) -> None:
        if not callable(fn) and not hasattr(fn, "transform"):
            raise PluginError(f"{self.manifest.name}: transformer needs a "
                              "callable or transform(value, context)")
        self.record.transformers.append((str(name), fn))

    def register_validator(self, name: str, fn: Any) -> None:
        if not callable(fn) and not hasattr(fn, "validate"):
            raise PluginError(f"{self.manifest.name}: validator needs a "
                              "callable or validate(question, probe, args, "
                              "context)")
        self.record.validators.append((str(name), fn))

    def register_retriever(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "rerank"):
            raise PluginError(f"{self.manifest.name}: retriever needs a "
                              "callable or rerank(question, metas, k, "
                              "context)")
        self.record.retrievers.append((str(name), obj))

    def register_auth_provider(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "authenticate"):
            raise PluginError(f"{self.manifest.name}: auth provider needs "
                              "authenticate(headers, token) or callable")
        if name in self.record.auth_providers:
            raise PluginError(f"{self.manifest.name}: auth provider already "
                              f"registered: {name}")
        self.record.auth_providers[str(name)] = obj

    def register_secret_provider(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "resolve"):
            raise PluginError(f"{self.manifest.name}: secret provider needs "
                              "resolve(ref) or callable")
        if name in self.record.secret_providers:
            raise PluginError(f"{self.manifest.name}: secret provider already "
                              f"registered: {name}")
        self.record.secret_providers[str(name)] = obj

    def register_cache_store(self, name: str, obj: Any) -> None:
        if not hasattr(obj, "read") and not hasattr(obj, "load"):
            raise PluginError(f"{self.manifest.name}: cache store needs "
                              "read()/write() or load()/store()")
        if name in self.record.cache_stores:
            raise PluginError(f"{self.manifest.name}: cache store already "
                              f"registered: {name}")
        self.record.cache_stores[str(name)] = obj

    def register_state_store(self, name: str, obj: Any) -> None:
        if not hasattr(obj, "get") or not hasattr(obj, "set"):
            raise PluginError(f"{self.manifest.name}: state store needs "
                              "get/set")
        if name in self.record.state_stores:
            raise PluginError(f"{self.manifest.name}: state store already "
                              f"registered: {name}")
        self.record.state_stores[str(name)] = obj

    def register_notifier(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "notify"):
            raise PluginError(f"{self.manifest.name}: notifier needs "
                              "notify(event, payload) or callable")
        if name in self.record.notifiers:
            raise PluginError(f"{self.manifest.name}: notifier already "
                              f"registered: {name}")
        self.record.notifiers[str(name)] = obj

    def register_approval_channel(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "request"):
            raise PluginError(f"{self.manifest.name}: approval channel needs "
                              "request(payload) or callable")
        if name in self.record.approval_channels:
            raise PluginError(f"{self.manifest.name}: approval channel "
                              f"already registered: {name}")
        self.record.approval_channels[str(name)] = obj

    def register_exporter(self, name: str, obj: Any) -> None:
        if not (callable(obj) or hasattr(obj, "export")
                or hasattr(obj, "write")):
            raise PluginError(f"{self.manifest.name}: exporter needs "
                              "export(row) or write(row)")
        self.record.exporters.append((str(name), obj))

    def register_tenant_resolver(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "resolve"):
            raise PluginError(f"{self.manifest.name}: tenant resolver needs "
                              "resolve(headers, identity) or callable")
        self.record.tenant_resolvers.append((str(name), obj))

    def register_widget(self, widget: Dict[str, Any]) -> None:
        if not isinstance(widget, dict) or not widget.get("name"):
            raise PluginError(f"{self.manifest.name}: widget needs a name")
        self.record.widgets.append(dict(widget))

    def register_adapter(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "probes"):
            raise PluginError(f"{self.manifest.name}: adapter needs callable "
                              "or probes(spec)")
        if name in self.record.adapters:
            raise PluginError(f"{self.manifest.name}: adapter already "
                              f"registered: {name}")
        self.record.adapters[str(name)] = obj

    def register_sandbox_runtime(self, name: str, factory: Any) -> None:
        """Register a sandbox backend factory (alias for register_backend)."""
        self.register_backend(name, factory)

    def register_policy_engine(self, name: str, obj: Any) -> None:
        if not callable(obj) and not hasattr(obj, "evaluate"):
            raise PluginError(f"{self.manifest.name}: policy engine needs "
                              "evaluate(request) or callable")
        self.record.policy_engines.append((str(name), obj))

    def register_middleware(self, stage: str, fn: Any, *, priority: int = 100,
                            scope: str = "instance", mode: str = "observe",
                            name: Optional[str] = None) -> None:
        if not callable(fn) and not hasattr(fn, "run"):
            raise PluginError(f"{self.manifest.name}: middleware needs a "
                              "callable or run()")
        if mode not in ("observe", "transform", "veto"):
            raise PluginError(f"{self.manifest.name}: middleware mode must "
                              "be observe, transform or veto")
        self.record.middlewares.append({
            "plugin": self.manifest.name, "stage": str(stage), "fn": fn,
            "priority": int(priority), "scope": str(scope), "mode": mode,
            "name": str(name or getattr(fn, "__name__", "middleware"))})

    def on(self, event: str, fn: Any) -> None:
        """Register an observe hook for a named lifecycle event."""
        if not callable(fn) and not hasattr(fn, "handle"):
            raise PluginError(f"{self.manifest.name}: event hook must be "
                              "callable")
        self._events.append((str(event), fn))
        self.record.middlewares.append({
            "plugin": self.manifest.name, "stage": f"event:{event}",
            "fn": fn, "priority": 100, "scope": "instance",
            "mode": "observe", "name": f"on:{event}"})
