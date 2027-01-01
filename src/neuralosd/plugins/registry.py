"""The plugin registry — one place where capabilities, providers and adapters
are collected, namespaced and attributed.

The core still owns routing, the refusal gate, the signed envelope and the
audit chain. The registry only lets a plugin ADD capabilities; it can never
remove or override a core one.
"""
import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .manifest import PluginError, PluginManifest


@dataclass
class PluginRecord:
    manifest: PluginManifest
    probes: List[Callable] = field(default_factory=list)
    providers: Dict[str, Any] = field(default_factory=dict)
    sources: Dict[str, Any] = field(default_factory=dict)
    backends: Dict[str, Callable] = field(default_factory=dict)
    audit_sinks: List[Any] = field(default_factory=list)
    policy_hooks: List[Any] = field(default_factory=list)
    transformers: List[tuple] = field(default_factory=list)
    validators: List[tuple] = field(default_factory=list)
    retrievers: List[tuple] = field(default_factory=list)
    auth_providers: Dict[str, Any] = field(default_factory=dict)
    secret_providers: Dict[str, Any] = field(default_factory=dict)
    cache_stores: Dict[str, Any] = field(default_factory=dict)
    state_stores: Dict[str, Any] = field(default_factory=dict)
    notifiers: Dict[str, Any] = field(default_factory=dict)
    approval_channels: Dict[str, Any] = field(default_factory=dict)
    exporters: List[tuple] = field(default_factory=list)
    tenant_resolvers: List[tuple] = field(default_factory=list)
    widgets: List[Dict[str, Any]] = field(default_factory=list)
    adapters: Dict[str, Any] = field(default_factory=dict)
    policy_engines: List[tuple] = field(default_factory=list)
    middlewares: List[Dict[str, Any]] = field(default_factory=list)

    def kinds_registered(self) -> List[str]:
        out = []
        if self.probes:
            out.append("probes")
        if self.providers:
            out.append("model_provider")
        if self.sources:
            out.append("source")
        if self.backends:
            out.append("backend")
        if self.audit_sinks:
            out.append("audit_sink")
        if self.policy_hooks:
            out.append("policy_hook")
        if self.transformers:
            out.append("transformer")
        if self.validators:
            out.append("validator")
        if self.retrievers:
            out.append("retriever")
        if self.auth_providers:
            out.append("auth_provider")
        if self.secret_providers:
            out.append("secret_provider")
        if self.cache_stores:
            out.append("cache_store")
        if self.state_stores:
            out.append("state_store")
        if self.notifiers:
            out.append("notifier")
        if self.approval_channels:
            out.append("approval_channel")
        if self.exporters:
            out.append("exporter")
        if self.tenant_resolvers:
            out.append("tenant_resolver")
        if self.widgets:
            out.append("widget")
        if self.adapters:
            out.append("adapter")
        if self.policy_engines:
            out.append("policy_engine")
        return out

    @property
    def name(self) -> str:
        return self.manifest.name

    @property
    def digest(self) -> str:
        """A stable digest of the plugin's declared identity + code location."""
        blob = json.dumps({
            "manifest": self.manifest.to_dict(),
            "path": self.manifest.path}, sort_keys=True).encode()
        return hashlib.sha256(blob).hexdigest()


class Registry:
    def __init__(self):
        self.records: Dict[str, PluginRecord] = {}
        self._probe_owner: Dict[str, str] = {}
        self._providers: Dict[str, tuple] = {}
        self._sources: Dict[str, tuple] = {}
        self._backends: Dict[str, Callable] = {}
        self._sinks: List[tuple] = []
        self._hooks: List[tuple] = []
        self._transformers: List[tuple] = []
        self._validators: List[tuple] = []
        self._retrievers: List[tuple] = []
        self._auth: Dict[str, tuple] = {}
        self._secrets: Dict[str, tuple] = {}
        self._caches: Dict[str, tuple] = {}
        self._states: Dict[str, tuple] = {}
        self._notifiers: Dict[str, tuple] = {}
        self._approval_channels: Dict[str, tuple] = {}
        self._exporters: List[tuple] = []
        self._tenant_resolvers: List[tuple] = []
        self._widgets: List[tuple] = []
        self._adapters: Dict[str, tuple] = {}
        self._policy_engines: List[tuple] = []
        self._middlewares: List[tuple] = []

    # -- registration -----------------------------------------------------
    def add(self, record: PluginRecord) -> PluginRecord:
        if record.name in self.records:
            raise PluginError(f"plugin already registered: {record.name}")
        # Transactional: a failure halfway through registration must leave the
        # registry exactly as it was, never a half-added plugin.
        snapshot = {
            k: (dict(v) if isinstance(v, dict) else list(v))
            for k, v in self.__dict__.items()
            if isinstance(v, (dict, list))}
        try:
            self._add_unchecked(record)
        except Exception:
            for k, v in snapshot.items():
                setattr(self, k, v)
            raise
        return record

    def _add_unchecked(self, record: PluginRecord) -> PluginRecord:
        self.records[record.name] = record
        for fn in record.probes:
            self.register_probe(record, fn)
        for name, provider in record.providers.items():
            self.register_provider(record, name, provider)
        for name, source in record.sources.items():
            self.register_source(record, name, source)
        for name, backend in record.backends.items():
            self.register_backend(record, name, backend)
        for sink in record.audit_sinks:
            self._sinks.append((record.name, sink))
        for hook in record.policy_hooks:
            self._hooks.append((record.name, hook))
        for name, fn in record.transformers:
            self._transformers.append((record.name, name, fn))
        for name, fn in record.validators:
            self._validators.append((record.name, name, fn))
        for name, fn in record.retrievers:
            self._retrievers.append((record.name, name, fn))
        for name, obj in record.auth_providers.items():
            self._auth[name] = (record.name, obj)
        for name, obj in record.secret_providers.items():
            self._secrets[name] = (record.name, obj)
        for name, obj in record.cache_stores.items():
            self._caches[name] = (record.name, obj)
        for name, obj in record.state_stores.items():
            self._states[name] = (record.name, obj)
        for name, obj in record.notifiers.items():
            self._notifiers[name] = (record.name, obj)
        for name, obj in record.approval_channels.items():
            self._approval_channels[name] = (record.name, obj)
        for name, obj in record.exporters:
            self._exporters.append((record.name, name, obj))
        for name, obj in record.tenant_resolvers:
            self._tenant_resolvers.append((record.name, name, obj))
        for widget in record.widgets:
            self._widgets.append((record.name, widget))
        for name, obj in record.adapters.items():
            self._adapters[name] = (record.name, obj)
        for name, obj in record.policy_engines:
            self._policy_engines.append((record.name, name, obj))
        for mw in record.middlewares:
            self._middlewares.append((record.name, mw))
        return record

    def register_probe(self, record: PluginRecord, fn: Callable) -> None:
        meta = getattr(fn, "_probe", None)
        if meta is None:
            raise PluginError(f"{record.name}: registered object is not a probe")
        owner = self._probe_owner.get(meta.name)
        if owner and owner != record.name:
            raise PluginError(
                f"probe {meta.name!r} is already provided by {owner!r}")
        self._probe_owner[meta.name] = record.name
        if fn not in record.probes:
            record.probes.append(fn)

    def register_provider(self, record, name, provider):
        if name in self._providers:
            raise PluginError(f"model provider already registered: {name}")
        self._providers[name] = (record.name, provider)
        record.providers[name] = provider

    def register_source(self, record, name, source):
        if name in self._sources:
            raise PluginError(f"source already registered: {name}")
        self._sources[name] = (record.name, source)
        record.sources[name] = source

    def register_backend(self, record, name, backend):
        if name in self._backends:
            raise PluginError(f"backend already registered: {name}")
        self._backends[name] = backend
        record.backends[name] = backend

    # -- capability registration (API v2) ---------------------------------
    def _register_named(self, table, record, name, obj, what):
        if not isinstance(name, str) or not name.strip():
            raise PluginError(f"{record.name}: {what} needs a name")
        if name in table:
            raise PluginError(f"{record.name}: {what} already registered: {name}")
        table[name] = (record.name, obj)

    def register_transformer(self, record, name, fn):
        if not callable(fn) and not hasattr(fn, "transform"):
            raise PluginError(f"{record.name}: transformer needs a callable "
                              "or transform(value, context)")
        record.transformers.append((name, fn))
        self._transformers.append((record.name, name, fn))

    def register_validator(self, record, name, fn):
        if not callable(fn) and not hasattr(fn, "validate"):
            raise PluginError(f"{record.name}: validator needs a callable "
                              "or validate(question, probe, args, context)")
        record.validators.append((name, fn))
        self._validators.append((record.name, name, fn))

    def register_retriever(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "rerank"):
            raise PluginError(f"{record.name}: retriever needs a callable or "
                              "rerank(question, metas, k, context)")
        record.retrievers.append((name, obj))
        self._retrievers.append((record.name, name, obj))

    def register_auth_provider(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "authenticate"):
            raise PluginError(f"{record.name}: auth provider needs "
                              "authenticate(headers, token) or callable")
        record.auth_providers[name] = obj
        self._register_named(self._auth, record, name, obj, "auth provider")

    def register_secret_provider(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "resolve"):
            raise PluginError(f"{record.name}: secret provider needs "
                              "resolve(ref) or callable")
        record.secret_providers[name] = obj
        self._register_named(self._secrets, record, name, obj, "secret provider")

    def register_cache_store(self, record, name, obj):
        if not hasattr(obj, "read") and not hasattr(obj, "load"):
            raise PluginError(f"{record.name}: cache store needs "
                              "read()/write() or load()/store()")
        record.cache_stores[name] = obj
        self._register_named(self._caches, record, name, obj, "cache store")

    def register_state_store(self, record, name, obj):
        if not hasattr(obj, "get") or not hasattr(obj, "set"):
            raise PluginError(f"{record.name}: state store needs get/set")
        record.state_stores[name] = obj
        self._register_named(self._states, record, name, obj, "state store")

    def register_notifier(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "notify"):
            raise PluginError(f"{record.name}: notifier needs notify(event, "
                              "payload) or callable")
        record.notifiers[name] = obj
        self._register_named(self._notifiers, record, name, obj, "notifier")

    def register_approval_channel(self, record, name, obj):
        if not hasattr(obj, "request") and not callable(obj):
            raise PluginError(f"{record.name}: approval channel needs "
                              "request(payload) or callable")
        record.approval_channels[name] = obj
        self._register_named(self._approval_channels, record, name, obj,
                             "approval channel")

    def register_exporter(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "export") and not hasattr(
                obj, "write"):
            raise PluginError(f"{record.name}: exporter needs export(row) or "
                              "write(row)")
        record.exporters.append((name, obj))
        self._exporters.append((record.name, name, obj))

    def register_tenant_resolver(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "resolve"):
            raise PluginError(f"{record.name}: tenant resolver needs "
                              "resolve(headers, identity) or callable")
        record.tenant_resolvers.append((name, obj))
        self._tenant_resolvers.append((record.name, name, obj))

    def register_widget(self, record, widget):
        if not isinstance(widget, dict) or not widget.get("name"):
            raise PluginError(
                f"{record.name}: widget needs a dict with a name")
        record.widgets.append(dict(widget))
        self._widgets.append((record.name, dict(widget)))

    def register_adapter(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "probes"):
            raise PluginError(f"{record.name}: adapter needs callable or "
                              "probes(spec)")
        record.adapters[name] = obj
        self._register_named(self._adapters, record, name, obj, "adapter")

    def register_policy_engine(self, record, name, obj):
        if not callable(obj) and not hasattr(obj, "evaluate"):
            raise PluginError(f"{record.name}: policy engine needs "
                              "evaluate(request) or callable")
        record.policy_engines.append((name, obj))
        self._policy_engines.append((record.name, name, obj))

    def register_middleware(self, record, stage, fn, priority=100,
                            scope="instance", mode="observe", name=None):
        if not callable(fn) and not hasattr(fn, "run"):
            raise PluginError(f"{record.name}: middleware needs callable or run()")
        spec = {"plugin": record.manifest.name, "stage": str(stage),
                "fn": fn, "priority": int(priority), "scope": str(scope),
                "mode": str(mode), "name": str(name or getattr(fn, "__name__",
                                                               "middleware"))}
        record.middlewares.append(spec)
        self._middlewares.append((record.name, spec))

    # -- lookup -----------------------------------------------------------
    def probes(self) -> List[Callable]:
        return [fn for record in self.records.values()
                for fn in record.probes]

    def providers(self) -> Dict[str, Any]:
        return {name: provider for name, (_owner, provider)
                in self._providers.items()}

    def provider(self, name: str):
        item = self._providers.get(name)
        return item[1] if item else None

    def source(self, name: str):
        item = self._sources.get(name)
        return item[1] if item else None

    def source_owner(self, name: str):
        item = self._sources.get(name)
        return self.records.get(item[0]) if item else None

    def backend(self, name: str):
        return self._backends.get(name)

    def provenance(self, probe_name: str) -> Optional[Dict[str, str]]:
        owner = self._probe_owner.get(probe_name)
        if not owner:
            return None
        record = self.records[owner]
        return {"plugin": record.name,
                "plugin_version": record.manifest.version,
                "plugin_digest": record.digest}

    def menu_extra(self) -> List[Dict[str, str]]:
        """Plugin identity goes into menu_version, so caches and signed
        envelopes reflect the capability set, not only the core probes."""
        return [{"name": r.name, "version": r.manifest.version,
                 "digest": r.digest} for r in self.records.values()]

    def source_names(self) -> List[str]:
        return sorted(self._sources)

    def backend_names(self) -> List[str]:
        return sorted(self._backends)

    def audit_sinks(self) -> List[Any]:
        return [sink for _owner, sink in self._sinks]

    def policy_hooks(self) -> List[Any]:
        return [hook for _owner, hook in self._hooks]

    def provider_names(self) -> List[str]:
        return sorted(self._providers)

    # -- middleware and API v2 lookups ------------------------------------
    def middlewares(self, stage=None):
        rows = [(owner, mw) for owner, mw in self._middlewares
                if stage is None or mw.get("stage") == stage]
        rows.sort(key=lambda item: (int(item[1].get("priority") or 100),
                                    item[1].get("name") or ""))
        return rows

    def transformers(self):
        return list(self._transformers)

    def validators(self):
        return list(self._validators)

    def retrievers(self):
        return list(self._retrievers)

    def policy_engines(self):
        return list(self._policy_engines)

    def exporters(self):
        return list(self._exporters)

    def notifiers(self):
        return [(owner, obj) for owner, (_n, obj) in self._notifiers.items()]

    def approval_channels(self):
        return [(owner, obj) for owner, (_n, obj)
                in self._approval_channels.items()]

    def tenant_resolvers(self):
        return list(self._tenant_resolvers)

    def auth_provider(self, name):
        item = self._auth.get(name)
        return item[1] if item else None

    def auth_providers(self):
        return {name: obj for name, (_owner, obj) in self._auth.items()}

    def secret_provider(self, name):
        item = self._secrets.get(name)
        return item[1] if item else None

    def secret_providers(self):
        return {name: obj for name, (_owner, obj) in self._secrets.items()}

    def cache_store(self, name=None):
        if name:
            item = self._caches.get(name)
            return item[1] if item else None
        for _name, (_owner, obj) in self._caches.items():
            return obj
        return None

    def state_store(self, name=None):
        if name:
            item = self._states.get(name)
            return item[1] if item else None
        for _name, (_owner, obj) in self._states.items():
            return obj
        return None

    def adapters(self):
        return list(self._adapters)

    def widgets(self):
        return [dict(w) for _owner, w in self._widgets]

    def capabilities(self) -> Dict[str, Any]:
        """Inventory used by API/CLI/SBOM for plugin capability reporting."""
        return {
            "probes": [p._probe.name for r in self.records.values()
                       for p in r.probes],
            "providers": self.provider_names(),
            "sources": self.source_names(),
            "backends": self.backend_names(),
            "auth_providers": sorted(self._auth),
            "secret_providers": sorted(self._secrets),
            "cache_stores": sorted(self._caches),
            "state_stores": sorted(self._states),
            "notifiers": sorted(self._notifiers),
            "approval_channels": sorted(self._approval_channels),
            "transformers": [n for _o, n, _f in self._transformers],
            "validators": [n for _o, n, _f in self._validators],
            "retrievers": [n for _o, n, _f in self._retrievers],
            "exporters": [n for _o, n, _f in self._exporters],
            "tenant_resolvers": [n for _o, n, _f in self._tenant_resolvers],
            "policy_engines": [n for _o, n, _f in self._policy_engines],
            "middlewares": [mw["name"] for _o, mw in self._middlewares],
            "widgets": [w.get("name") for w in self.widgets()],
            "adapters": sorted(self._adapters),
        }
