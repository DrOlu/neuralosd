"""The neuralOSd plugin system (API v2).

Capabilities (probes, sources, model providers, sandbox backends, audit
sinks/exporters, policy hooks/engines, transformers, validators, retrievers,
auth/secret/tenant providers, cache/state stores, notifiers, approval
channels, widgets, adapters and middleware) share one versioned manifest and
one registry. The core keeps ownership of the refusal gate, the signed
envelope and the audit chain: plugins may add capabilities, never bypass those.
"""
from .manifest import (KINDS, MANIFEST_NAME, PLUGIN_API, PLUGIN_SCHEMA,
                       SUPPORTED_PLUGIN_APIS, PluginError, PluginManifest,
                       check_compatible, load_manifest, validate_manifest)
from .registry import PluginRecord, Registry

__all__ = [
    "KINDS", "MANIFEST_NAME", "PLUGIN_API", "PLUGIN_SCHEMA",
    "SUPPORTED_PLUGIN_APIS",
    "PluginError", "PluginManifest", "PluginRecord", "Registry",
    "check_compatible", "load_manifest", "validate_manifest",
]
