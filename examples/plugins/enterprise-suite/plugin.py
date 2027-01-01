"""Reference enterprise-suite plugin (plugin API v2).

Composes built-in controls without touching the core gates:
  * StaticAuthProvider — token -> identity (roles, tenant)
  * HeaderTenantResolver — trusted X-NeuralOS-Tenant when enabled
  * JsonPolicyEngine — declarative allow/deny rules
  * WormExporter — write-once hash-chained audit export
  * RedactTransformer — key-based redaction of result rows
"""
import os

from neuralosd.plugins.enterprise import (HeaderTenantResolver,
                                          JsonPolicyEngine,
                                          RedactTransformer,
                                          StaticAuthProvider,
                                          WormExporter)


def register(ctx):
    cfg = ctx.config
    ctx.register_auth_provider(
        "static", StaticAuthProvider(cfg.get("tokens") or {}))
    ctx.register_tenant_resolver(
        "header", HeaderTenantResolver(
            trusted_proxy=bool(cfg.get("trusted_proxy", False))))
    ctx.register_policy_engine(
        "rules", JsonPolicyEngine(cfg.get("rules") or [],
                                  default_deny=bool(cfg.get("default_deny",
                                                            False))))
    worm_dir = cfg.get("worm_dir") or os.path.join(ctx.instance_dir,
                                                    "worm_audit")
    ctx.register_exporter("worm", WormExporter(worm_dir))
    ctx.register_transformer(
        "redact", RedactTransformer(keys=list(cfg.get("redact_keys") or [])))
