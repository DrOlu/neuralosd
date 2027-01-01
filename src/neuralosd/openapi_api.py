"""The OpenAPI 3.1 contract for the first-class HTTP API.

`ROUTES` is the single source of truth: the server dispatches on it and the
spec is generated from it, so a path cannot exist in one and not the other.
"""
from . import __version__

# (method, path template, tag, summary)
ROUTES = [
    ("GET", "/healthz", "health", "Liveness (no auth)"),
    ("GET", "/v1/version", "discovery", "Runtime version and engine metadata"),
    ("GET", "/v1/instances", "instances", "List loaded instances"),
    ("GET", "/v1/instances/{instance}", "instances",
     "Instance metadata and status"),
    ("GET", "/v1/instances/{instance}/health", "instances",
     "Instance health and readiness"),
    ("GET", "/v1/instances/{instance}/capabilities", "discovery",
     "What this instance can do"),
    ("GET", "/v1/instances/{instance}/menu", "discovery",
     "Full probe menu"),
    ("GET", "/v1/instances/{instance}/menu/{probe}", "discovery",
     "One probe's schema and metadata"),
    ("GET", "/v1/instances/{instance}/gate", "discovery",
     "Refusal gate version, reasons and rules"),
    ("GET", "/v1/instances/{instance}/model", "discovery",
     "On-device model metadata"),
    ("GET", "/v1/instances/{instance}/golden", "discovery",
     "Golden routing cases"),
    ("GET", "/v1/instances/{instance}/config", "instances",
     "Redacted instance configuration"),
    ("GET", "/v1/instances/{instance}/stats", "instances",
     "Counts: probes, plans, refusals, audit rows"),
    ("POST", "/v1/instances/{instance}/ask", "ask",
     "Ask a natural-language question"),
    ("POST", "/v1/instances/{instance}/confirm/{token}", "ask",
     "Complete a pending HITL confirmation"),
    ("POST", "/v1/confirm/{token}", "ask",
     "Complete a pending HITL confirmation (single-instance shorthand)"),
    ("POST", "/v1/instances/{instance}/probes/{probe}/run", "probes",
     "Run one typed probe with explicit arguments"),
    ("POST", "/v1/instances/{instance}/validate", "agent",
     "Validate a question or probe arguments (no execution)"),
    ("GET", "/v1/instances/{instance}/agent/plans", "agent",
     "List durable agent loop plans"),
    ("POST", "/v1/instances/{instance}/agent/plan", "agent",
     "Create and validate an agent loop plan"),
    ("GET", "/v1/instances/{instance}/agent/plans/{plan_id}", "agent",
     "Get one agent loop plan"),
    ("POST", "/v1/instances/{instance}/agent/plans/{plan_id}/edit", "agent",
     "Edit and revalidate an agent loop plan"),
    ("POST", "/v1/instances/{instance}/agent/plans/{plan_id}/approve", "agent",
     "Approve or reject an agent loop plan"),
    ("POST", "/v1/instances/{instance}/agent/plans/{plan_id}/run", "agent",
     "Start a durable run from an approved plan"),
    ("GET", "/v1/instances/{instance}/agent/runs", "agent",
     "List durable agent loop runs"),
    ("POST", "/v1/instances/{instance}/agent/runs", "agent",
     "Start a durable agent loop run"),
    ("GET", "/v1/instances/{instance}/agent/runs/{run_id}", "agent",
     "Get a run timeline and status"),
    ("GET", "/v1/instances/{instance}/agent/runs/{run_id}/events", "agent",
     "Run events (JSON, NDJSON or SSE)"),
    ("GET", "/v1/instances/{instance}/agent/runs/{run_id}/wait", "agent",
     "Long-poll a run until terminal or timeout"),
    ("POST", "/v1/instances/{instance}/agent/runs/{run_id}/cancel", "agent",
     "Cancel a queued/running/awaiting-approval run"),
    ("POST", "/v1/instances/{instance}/agent/runs/{run_id}/resume", "agent",
     "Resume a durable run from its checkpoint"),
    ("GET", "/v1/instances/{instance}/agent/approvals", "agent",
     "List durable approvals"),
    ("GET", "/v1/instances/{instance}/agent/approvals/{token}", "agent",
     "Get one approval"),
    ("POST", "/v1/instances/{instance}/agent/approvals/{token}/decide", "agent",
     "Approve or reject a pending action"),
    ("GET", "/v1/instances/{instance}/agent/tools", "agent",
     "Task-scoped compact/full tool bundle (probe selection + token estimate)"),
    ("GET", "/v1/instances/{instance}/agent/trace", "agent",
     "Sanitized trace export of agent loops and ask traces"),
    ("GET", "/v1/instances/{instance}/agent/explain/{ident}", "agent",
     "Explain a run, plan, approval, refusal or audit id"),
    ("GET", "/v1/instances/{instance}/requests/{request_id}", "ask",
     "Retrieve a prior ask/probe result"),
    ("GET", "/v1/instances/{instance}/requests/{request_id}/envelope", "ask",
     "Retrieve the signed envelope"),
    ("GET", "/v1/instances/{instance}/plans", "plans", "List plans"),
    ("GET", "/v1/instances/{instance}/plans/{plan_id}", "plans",
     "Get one plan"),
    ("POST", "/v1/instances/{instance}/plans/{plan_id}/apply", "plans",
     "Apply a proposed plan"),
    ("POST", "/v1/instances/{instance}/plans/{plan_id}/undo", "plans",
     "Undo an applied plan"),
    ("GET", "/v1/instances/{instance}/plans/{plan_id}/events", "plans",
     "Plan lifecycle events"),
    ("GET", "/v1/instances/{instance}/plans/{plan_id}/diff", "plans",
     "One plan's risk diff and before/after"),
    ("GET", "/v1/instances/{instance}/exceptions", "plans",
     "Open write exceptions"),
    ("POST", "/v1/instances/{instance}/exceptions/{plan_id}/ack", "plans",
     "Acknowledge one write exception"),
    ("GET", "/v1/instances/{instance}/audit", "audit", "API audit rows"),
    # Static before parameterised: /audit/verify must not match {event_id}.
    ("GET", "/v1/instances/{instance}/audit/verify", "audit",
     "Verify the audit chain"),
    ("GET", "/v1/instances/{instance}/audit/{event_id}", "audit",
     "One audit row"),
    ("GET", "/v1/instances/{instance}/refusals", "audit",
     "Recent refusals with reasons"),
    ("POST", "/v1/instances/{instance}/reload", "admin",
     "Reload menu/model/config (mutating)"),
    ("GET", "/v1/instances/{instance}/metrics", "admin",
     "Prometheus-style metrics"),
    ("GET", "/v1/metrics", "admin",
     "Process metrics in Prometheus text format"),
    # Maintenance and operator reads (fixed allowlist; typed, not a shell).
    ("GET", "/v1/instances/{instance}/lint", "discovery",
     "Trigger-collision lint"),
    ("GET", "/v1/instances/{instance}/gaps", "discovery",
     "Mine gated/fuzzy questions from the ask ledger"),
    ("POST", "/v1/instances/{instance}/golden/run", "discovery",
     "Replay the golden bank (self-test ledger)"),
    ("GET", "/v1/instances/{instance}/shadow", "discovery",
     "Shadowed metrics report"),
    ("POST", "/v1/instances/{instance}/shadow/{name}/evaluate", "discovery",
     "Evaluate one shadowed metric against its oracle"),
    ("POST", "/v1/instances/{instance}/shadow/{name}/promote", "admin",
     "Promote a shadowed metric after agreement"),
    ("POST", "/v1/instances/{instance}/mothball", "admin",
     "Demote stale probes (dry-run unless apply=true)"),
    ("GET", "/v1/instances/{instance}/synonyms", "discovery",
     "Propose synonym triggers from refusals"),
    ("POST", "/v1/instances/{instance}/synonyms/apply", "admin",
     "Apply approved synonym proposals"),
    ("POST", "/v1/instances/{instance}/calibrate", "admin",
     "Fit refusal thresholds from golden/trap banks"),
    ("GET", "/v1/instances/{instance}/catalog", "discovery",
     "What this instance can answer (Markdown)"),
    ("GET", "/v1/instances/{instance}/openapi", "discovery",
     "The probe-level OpenAPI 3.1 document"),
    ("GET", "/v1/instances/{instance}/slo", "discovery",
     "Refusal SLO over a window"),
    ("GET", "/v1/instances/{instance}/snapshots", "discovery",
     "Pinned observation snapshots"),
    ("POST", "/v1/instances/{instance}/snapshot", "admin",
     "Pin a snapshot under a label"),
    ("GET", "/v1/plugins", "plugins",
     "Plugin inventory across loaded instances"),
    ("GET", "/v1/instances/{instance}/plugins", "plugins",
     "List plugins configured/loaded for an instance"),
    ("GET", "/v1/instances/{instance}/plugins/{plugin}", "plugins",
     "Inspect one plugin"),
    ("GET", "/v1/instances/{instance}/plugins/{plugin}/health", "plugins",
     "Plugin health"),
    ("POST", "/v1/instances/{instance}/plugins/{plugin}/reload", "plugins",
     "Reload plugins for an instance (mutating)"),
    ("PATCH", "/v1/instances/{instance}/plugins/{plugin}", "plugins",
     "Update plugin enabled/quarantined/config (mutating)"),
    ("DELETE", "/v1/instances/{instance}/plugins/{plugin}", "plugins",
     "Disable a plugin (mutating)"),
    ("GET", "/v1/instances/{instance}/sbom", "plugins",
     "Plugin supply-chain SBOM"),
    ("GET", "/v1/instances/{instance}/compliance", "plugins",
     "Compliance evidence pack"),
    ("POST", "/v1/instances/{instance}/legal-hold", "plugins",
     "Set/clear legal hold on audit retention (mutating)"),
    ("GET", "/v1/system/backends", "admin",
     "Available sandbox backends"),
    ("GET", "/v1/system/doors", "admin",
     "Registered sandbox doors"),
    ("POST", "/v1/instances/{instance}/mesh/discover", "admin",
     "Discover mesh peers matching a question"),
    ("POST", "/v1/instances/{instance}/mesh/preflight", "admin",
     "Local would-you-answer preflight (signed)"),
    ("POST", "/v1/instances/{instance}/mesh/delegate", "admin",
     "Delegate a question to a mesh peer"),
    # Legacy raw-envelope route, kept for the existing HTTP clients/smoke
    # suite. On a loopback server with no explicitly configured key it stays
    # open, matching the pre-3.2 contract; the /v1 surface is always
    # authenticated.
    ("POST", "/ask", "ask", "Legacy raw-envelope ask"),
    ("GET", "/openapi.json", "discovery", "This document (no auth)"),
    ("GET", "/docs", "discovery", "Self-contained HTML reference (no auth)"),
]

TAGS = [
    {"name": "health", "description": "Liveness and readiness."},
    {"name": "instances", "description": "Instance metadata and status."},
    {"name": "discovery", "description": "Version, menu, gate, model, golden."},
    {"name": "ask", "description": "Natural-language ask and request replay."},
    {"name": "probes", "description": "Typed probe execution."},
    {"name": "agent", "description": "Durable agent loops, plans, runs and approvals."},
    {"name": "plans", "description": "Proposed/applied/undone plan lifecycle."},
    {"name": "audit", "description": "Audit rows, chain verification, refusals."},
    {"name": "admin", "description": "Reload and operational metrics."},
    {"name": "plugins", "description": "Plugin lifecycle, inventory, SBOM and compliance."},
]


def route_paths():
    return {path for _method, path, _tag, _summary in ROUTES}


def _ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def _json(schema):
    return {"application/json": {"schema": _ref(schema)}}


def _responses(ok="Answer", ok_schema="AskResponse", codes=(200, 400, 401,
                                                          403, 404, 409,
                                                          410, 411, 413,
                                                          422, 500, 503,
                                                          504)):
    out = {}
    for code in codes:
        if code == 200:
            out["200"] = {"description": ok,
                          "content": _json(ok_schema)}
        else:
            out[str(code)] = {
                "description": {
                    400: "Invalid request",
                    401: "Unauthorized",
                    403: "Forbidden (read-only mode or unsafe install)",
                    404: "Instance/probe/plan/request not found",
                    409: "Illegal plan transition, concurrent apply, or "
                         "HITL confirmation required",
                    410: "Plan expired",
                    411: "Chunked body sent without a Content-Length",
                    413: "Request body too large",
                    422: "Refused by the gate (refusal_reason in the body)",
                    500: "Internal error",
                    503: "Instance not ready / worker capacity exhausted",
                    504: "Call timed out",
                }[code],
                "content": _json("Error"),
            }
    return out


def build_spec(host: str = "127.0.0.1", port: int = 9998) -> dict:
    spec = {
        "openapi": "3.1.0",
        "info": {
            "title": "neuralOSd HTTP API",
            "version": __version__,
            "description": (
                "The authenticated HTTP surface of the deterministic-first "
                "agentic runtime. Every answer comes from an allowlisted "
                "probe; a refusal is returned with its reason, never "
                "translated into a guess. The model routes; it never applies "
                "an action."),
            "license": {"name": "MIT"},
        },
        "servers": [{
            "url": "http://{host}:{port}",
            "description": "The neuralOSd API server",
            "variables": {
                "host": {"default": host},
                "port": {"default": str(port)},
            },
        }],
        "tags": TAGS,
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
                "apiKeyAuth": {"type": "apiKey", "in": "header",
                               "name": "X-API-Key"},
            },
            "schemas": _schemas(),
            "examples": _examples(),
        },
        "paths": {},
        "x-neuralosd-gate-version": 1,
        "x-neuralosd-menu-version":
            "per instance: GET /v1/instances/{instance}/menu",
    }
    for method, path, tag, summary in ROUTES:
        operation = {
            "tags": [tag],
            "summary": summary,
            "operationId": f"{method.lower()}_{path.strip('/').replace('/', '_').replace('{', '').replace('}', '')}",
            "responses": _responses(ok_schema=_ok_schema(path)),
        }
        # Content types match what the handler actually serves.
        if path.endswith("/metrics"):
            operation["responses"]["200"]["content"] = {
                "text/plain": {"schema": {"type": "string"}}}
        elif path.endswith("/docs"):
            operation["responses"]["200"]["content"] = {
                "text/html": {"schema": {"type": "string"}}}
        if "{" in path:
            operation["parameters"] = [
                {"name": name, "in": "path", "required": True,
                 "schema": {"type": "string"}}
                for name in _params(path)
            ]
        if method in ("POST", "PATCH"):
            body_schema, example = _post_body(path)
            operation["requestBody"] = {
                "required": False,
                "content": {"application/json": {
                    "schema": _ref(body_schema),
                    "example": example}},
            }
        if method == "POST" and path.endswith(("/apply", "/undo", "/reload")):
            operation["parameters"] = operation.get("parameters", []) + [{
                "name": "Idempotency-Key", "in": "header", "required": False,
                "schema": {"type": "string"}}]
        if path not in ("/healthz", "/openapi.json", "/docs"):
            operation["security"] = [{"bearerAuth": []}, {"apiKeyAuth": []}]
        else:
            operation["security"] = []
        if path == "/ask":
            # Legacy: open ONLY on a loopback server with no configured key.
            operation["security"] = [{}, {"bearerAuth": []},
                                     {"apiKeyAuth": []}]
            operation["description"] = (
                "Pre-3.2 raw-envelope ask. Open on a loopback server with no "
                "explicitly configured key; requires auth on any other "
                "server.")
        spec["paths"].setdefault(path, {})[method.lower()] = operation
    return spec


def _params(path):
    out, rest = [], path
    while "{" in rest:
        start = rest.index("{")
        end = rest.index("}", start)
        out.append(rest[start + 1:end])
        rest = rest[end + 1:]
    return out


def _ok_schema(path):
    if path == "/ask":
        return "Envelope"
    if path.endswith("/ask") or "/probes/" in path:
        return "AskResponse"
    if path.endswith("/plans") or path.endswith("/plans/{plan_id}"):
        return "PlanList" if path.endswith("/plans") else "Plan"
    if path.endswith("/audit") or path.endswith("/refusals"):
        return "AuditList"
    if path.endswith("/menu") or path.endswith("/capabilities"):
        return "MenuList"
    if path.endswith("/instances"):
        return "InstanceList"
    if path == "/v1/plugins" or path.endswith("/plugins"):
        return "PluginList"
    if path.endswith("/sbom"):
        return "SBOM"
    if path.endswith("/compliance"):
        return "Compliance"
    if path.endswith("/metrics"):
        return "Metrics"
    if path.endswith("/docs"):
        return "Html"
    if path.endswith("/openapi.json"):
        return "Spec"
    return "Generic"


def _post_body(path):
    if path.endswith("/ask"):
        return "AskRequest", {"question": "is the estate healthy",
                              "options": {"include_envelope": True,
                                          "max_results": 10,
                                          "timeout_ms": 30000}}
    if "/probes/" in path:
        return "ProbeRunRequest", {"args": {"host": "WS1"},
                                   "include_envelope": True}
    if path.endswith("/apply"):
        return "ApplyRequest", {"reason": "operator approved",
                                "dry_run": False}
    if path.endswith("/undo"):
        return "UndoRequest", {"reason": "rollback", "dry_run": False}
    if "/plugins/" in path and path.endswith("}") and \
            not path.endswith("/health"):
        return "PluginPatchRequest", {"enabled": True, "config": {}}
    if path.endswith("/legal-hold"):
        return "LegalHoldRequest", {"enabled": True, "reason": "audit",
                                    "by": "operator"}
    return "Generic", {}


def envelope_properties():
    """Additive envelope fields exposed in OpenAPI schemas (T1/T3/T4/T5/T8)."""
    return {
        "ask_id": {"type": "string"},
        "ts": {"type": "number"},
        "ts_utc": {"type": "string", "description": "UTC ISO-8601 Z"},
        "checked_utc": {"type": "string", "description": "UTC ISO-8601 Z"},
        "checked_at": {"type": "string", "description": "UTC ISO-8601 Z"},
        "question": {"type": "string"},
        "normalized": {"type": "string"},
        "probe": {"type": ["string", "null"]},
        "menu_version": {"type": "string"},
        "code_hash": {"type": "string",
                      "description": "sha256 fingerprint of the instance's "
                                     "probe Python sources; part of the ask "
                                     "cache key"},
        "mode": {"type": "string"},
        "confidence": {"type": ["number", "null"]},
        "latency_ms": {"type": "integer"},
        "results": {},
        "refusal_reason": {
            "type": ["string", "null"],
            "description": "Bare refusal token; includes 'stale_data' when "
                           "--refuse-stale blocks a stale answer."},
        "stale_probe": {"type": ["string", "null"],
                        "description": "Probe whose answer was refused as "
                                       "stale (refusal_reason=stale_data)."},
        "data_as_of": {"type": "string",
                       "description": "ISO-8601 data timestamp with offset"},
        "freshness": {"$ref": "#/components/schemas/Freshness"},
        "summary": {"type": "string", "maxLength": 240},
        "headline": {"type": "object", "additionalProperties": True},
        "audit": {"$ref": "#/components/schemas/AuditRef"},
        "verification": {"type": "object", "additionalProperties": True,
                         "properties": {
                             "level": {"type": "string"},
                             "executed": {"type": "boolean"},
                             "results_gate": {"type": "string"},
                             "freshness_gate": {"type": "string",
                                                "enum": ["passed", "stale",
                                                         "unknown"]}}},
        "cached": {"type": "boolean"},
        "cached_at": {"type": "string"},
        "age_s": {"type": "integer"},
        "timeout": {"type": "boolean"},
        "warnings": {"type": "array", "items": {"type": "object"}},
        "suggestions": {"type": "array", "items": _ref("Suggestion")},
        "plugin_effects": {"type": "array", "items": {"type": "object"},
                           "description": "Recorded middleware/transformer "
                                          "effects (plugin, stage, name, "
                                          "action)"},
        "lineage": {"type": "object", "additionalProperties": True,
                    "description": "Probe/plugin/code provenance for the "
                                   "answer"},
    }


def _schemas():
    return {
        "Freshness": {
            "type": "object",
            "properties": {
                "state": {"type": "string",
                          "enum": ["fresh", "stale", "unknown"]},
                "age_seconds": {"type": ["integer", "null"]},
                "max_age_s": {"type": ["integer", "null"]},
                "grace_s": {"type": "integer",
                            "description": "Day-granularity grace window in "
                                           "seconds (present only when > 0)"},
                "grace_until": {"type": "string",
                                "description": "UTC ISO-8601 Z instant until "
                                               "which yesterday's day bucket "
                                               "stays fresh (only when "
                                               "grace_s > 0)"},
                "checked_at": {"type": "string",
                               "description": "UTC ISO-8601 Z"},
            },
            "required": ["state", "checked_at"],
        },
        "AuditRef": {
            "type": "object",
            "properties": {"seq": {"type": "integer"},
                           "hash": {"type": "string"}},
            "required": ["seq", "hash"],
        },
        "Suggestion": {
            "type": "object",
            "properties": {
                "probe": {"type": "string"},
                "description": {"type": "string"},
                "score": {"type": "number"},
                "trigger_hint": {"type": "string"},
            },
        },
        "Error": {
            "type": "object",
            "required": ["ok", "code", "error", "request_id"],
            "properties": {
                "ok": {"type": "boolean", "const": False},
                "code": {"type": "string", "enum": [
                    "unauthorized", "forbidden", "not_found",
                    "method_not_allowed", "invalid_request", "refused",
                    "conflict", "gone", "length_required", "rate_limited",
                    "timeout", "internal"]},
                "error": {"type": "string"},
                "request_id": {"type": "string"},
                "type": {"type": "string"},
                "title": {"type": "string"},
                "status": {"type": "integer"},
                "detail": {"type": "string"},
                "confirm_token": {"type": "string"},
            },
        },
        "AskRequest": {
            "type": "object",
            "required": ["question"],
            "properties": {
                "question": {"type": "string", "minLength": 1},
                "refresh": {"type": "boolean", "default": False,
                            "description": "Force a cache bypass and re-run "
                                           "the probe (same as ?refresh=1)"},
                "options": {
                    "type": "object",
                    "properties": {
                        "refresh": {"type": "boolean", "default": False},
                        "include_envelope": {"type": "boolean",
                                             "default": False},
                        "max_results": {"type": "integer", "minimum": 1,
                                        "maximum": 1000},
                        "timeout_ms": {"type": "integer", "minimum": 1,
                                       "maximum": 3600000},
                    },
                    "additionalProperties": False,
                },
            },
            "additionalProperties": False,
        },
        "ProbeRunRequest": {
            "type": "object",
            "properties": {
                "args": {"type": "object"},
                "include_envelope": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "AskResponse": {
            "type": "object",
            "required": ["ok", "request_id", "instance"],
            "properties": {
                "ok": {"type": "boolean"},
                "request_id": {"type": "string"},
                "instance": {"type": "string"},
                "probe": {"type": ["string", "null"]},
                "mode": {"type": ["string", "null"]},
                "refusal_reason": {"type": ["string", "null"]},
                "results": {},
                "envelope": {"$ref": "#/components/schemas/Envelope"},
                "gate_version": {"type": "integer"},
                "menu_version": {"type": "string"},
                "code_hash": {"type": "string"},
                "duration_ms": {"type": "number"},
                "code": {"type": "string"},
                "message": {"type": "string"},
                "data_as_of": {"type": ["string", "null"]},
                "freshness": {"$ref": "#/components/schemas/Freshness"},
                "summary": {"type": ["string", "null"]},
                "headline": {"type": "object"},
                "audit": {"$ref": "#/components/schemas/AuditRef"},
                "verification": {"type": "object",
                                 "additionalProperties": True},
                "timeout": {"type": "boolean"},
                "cached": {"type": "boolean"},
                "cached_at": {"type": ["string", "null"]},
                "age_s": {"type": ["integer", "null"]},
                "checked_at": {"type": "string"},
                "ts_utc": {"type": "string"},
                "warnings": {"type": "array", "items": {"type": "object"}},
                "stale_probe": {"type": ["string", "null"]},
                "plugin_effects": {"type": "array",
                                   "items": {"type": "object"}},
                "lineage": {"type": "object", "additionalProperties": True},
                "suggestions": {"type": "array", "items": _ref("Suggestion")},
            },
        },
        "Envelope": {
            "type": "object",
            "description": "The runtime envelope, returned exactly as produced.",
            "additionalProperties": True,
            "properties": envelope_properties(),
        },
        "Plugin": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "version": {"type": ["string", "null"]},
                "path": {"type": ["string", "null"]},
                "loaded": {"type": "boolean"},
                "enabled": {"type": "boolean"},
                "quarantined": {"type": "boolean"},
                "plugin_api": {"type": ["string", "null"]},
                "runtime": {"type": ["string", "null"]},
                "sandbox": {"type": ["string", "null"]},
                "kinds_declared": {"type": "array",
                                   "items": {"type": "string"}},
                "kinds_registered": {"type": "array",
                                     "items": {"type": "string"}},
                "permissions": {"type": "object"},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "signature": {"type": ["string", "null"]},
                "digest": {"type": ["string", "null"]},
                "capabilities": {"type": "object"},
                "health": {"type": "object"},
                "config_schema": {"type": "object"},
                "source": {"type": "string"},
                "instance": {"type": "string"},
            },
        },
        "PluginList": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "count": {"type": "integer"},
                "plugins": {"type": "array", "items": _ref("Plugin")},
            },
        },
        "PluginPatchRequest": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "quarantined": {"type": "boolean"},
                "config": {"type": "object"},
            },
            "additionalProperties": False,
        },
        "LegalHoldRequest": {
            "type": "object",
            "required": ["enabled"],
            "properties": {"enabled": {"type": "boolean"},
                           "reason": {"type": "string"},
                           "by": {"type": "string"}},
            "additionalProperties": False,
        },
        "SBOM": {"type": "object", "additionalProperties": True},
        "Compliance": {"type": "object", "additionalProperties": True},
        "Plan": {
            "type": "object",
            "properties": {
                "plan_id": {"type": "string"},
                "state": {"type": "string", "enum": ["proposed", "applied",
                                                     "undone"]},
                "action": {"type": "string"},
                "target": {"type": "string"},
                "reason": {"type": "string"},
                "operator": {"type": "string"},
                "created_ts": {"type": "number"},
                "applied_ts": {"type": ["number", "null"]},
                "undone_ts": {"type": ["number", "null"]},
                "stub": {"type": "boolean"},
                "events": {"type": "array", "items": {"type": "object"}},
            },
        },
        "PlanList": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "plans": {"type": "array", "items": _ref("Plan")},
                "next_cursor": {"type": ["string", "null"]},
            },
        },
        "ApplyRequest": {
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "UndoRequest": {
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        "AuditRow": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "ts": {"type": "number"},
                "request_id": {"type": "string"},
                "remote": {"type": "string"},
                "key_id": {"type": "string"},
                "method": {"type": "string"},
                "path": {"type": "string"},
                "instance": {"type": "string"},
                "probe": {"type": ["string", "null"]},
                "plan_id": {"type": ["string", "null"]},
                "outcome": {"type": "string"},
                "status": {"type": "integer"},
                "duration_ms": {"type": "number"},
                "refusal_reason": {"type": ["string", "null"]},
                "question_sha256": {"type": ["string", "null"]},
                "prev": {"type": "string"},
                "hash": {"type": "string"},
            },
        },
        "AuditList": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "rows": {"type": "array", "items": _ref("AuditRow")},
                "next_cursor": {"type": ["string", "null"]},
            },
        },
        "MenuEntry": {"type": "object", "additionalProperties": True},
        "MenuList": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "menu": {"type": "array", "items": _ref("MenuEntry")},
            },
        },
        "Instance": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "path": {"type": "string"},
                "probes": {"type": "integer"},
                "probe_count": {"type": "integer"},
                "menu_version": {"type": ["string", "null"]},
                "gate_version": {"type": "integer"},
                "model_loaded": {"type": "boolean"},
                "read_only": {"type": "boolean"},
                "health": {"type": "string",
                           "enum": ["fresh", "stale", "unknown"]},
                "data_as_of": {"type": ["string", "null"]},
                "freshness": {"type": ["object", "null"]},
                "last_checked_at": {"type": ["string", "null"]},
            },
        },
        "InstanceList": {
            "type": "object",
            "properties": {
                "ok": {"type": "boolean"},
                "instances": {"type": "array", "items": _ref("Instance")},
            },
        },
        "Metrics": {"type": "string"},
        "Html": {"type": "string"},
        "Spec": {"type": "object", "additionalProperties": True},
        "Generic": {"type": "object", "additionalProperties": True},
    }


def _examples():
    return {
        "ask_success": {"summary": "A routed answer",
                        "value": {"ok": True, "request_id": "req_01H...",
                                  "instance": "plasma-estate",
                                  "probe": "health", "mode": "deterministic",
                                  "refusal_reason": None,
                                  "results": [{"healthy": True}],
                                  "gate_version": 1,
                                  "menu_version": "272811b192f4",
                                  "duration_ms": 12}},
        "ask_refusal": {"summary": "A refusal with its reason",
                        "value": {"ok": False, "code": "refused",
                                  "request_id": "req_01H...",
                                  "instance": "plasma-estate",
                                  "refusal_reason": "no_probe_matches",
                                  "message": "no probe matches this question",
                                  "gate_version": 1,
                                  "menu_version": "272811b192f4"}},
        "probe_run": {"summary": "Typed probe execution",
                      "value": {"ok": True, "request_id": "req_01H...",
                                "instance": "plasma-estate", "probe": "health",
                                "mode": "probe", "refusal_reason": None,
                                "results": [{"healthy": True}],
                                "gate_version": 1,
                                "menu_version": "272811b192f4"}},
        "plan_list": {"summary": "Plans", "value": {
            "ok": True, "plans": [{"plan_id": "p_01H...", "state": "proposed",
                                   "action": "block_ip",
                                   "target": "1.2.3.4"}],
            "next_cursor": None}},
        "apply": {"summary": "Apply a proposed plan",
                  "value": {"ok": True, "plan_id": "p_01H...",
                            "state": "applied", "stub": True}},
        "undo": {"summary": "Undo an applied plan",
                 "value": {"ok": True, "plan_id": "p_01H...",
                           "state": "undone", "stub": True}},
        "audit_row": {"summary": "An audit row", "value": {
            "event_id": "evt_01H...", "ts": 1790000000.0,
            "request_id": "req_01H...", "remote": "10.0.0.5",
            "key_id": "9f2c1a7b3d40", "method": "POST",
            "path": "/v1/instances/plasma-estate/ask",
            "instance": "plasma-estate", "probe": "health", "plan_id": None,
            "outcome": "answered", "status": 200, "duration_ms": 12,
            "refusal_reason": None, "question_sha256": "5d4f...",
            "prev": "00", "hash": "ab12..."}},
        "unauthorized": {"summary": "Missing or wrong key", "value": {
            "ok": False, "code": "unauthorized", "error": "unauthorized",
            "request_id": "req_01H..."}},
        "forbidden": {"summary": "Read-only mode", "value": {
            "ok": False, "code": "forbidden",
            "error": "read-only mode refuses mutations",
            "request_id": "req_01H..."}},
        "not_found": {"summary": "Unknown instance/probe/plan", "value": {
            "ok": False, "code": "not_found", "error": "not found",
            "request_id": "req_01H..."}},
        "conflict": {"summary": "Illegal plan transition", "value": {
            "ok": False, "code": "conflict",
            "error": "plan is already applied", "request_id": "req_01H..."}},
        "gone": {"summary": "Expired plan", "value": {
            "ok": False, "code": "gone", "error": "plan expired",
            "request_id": "req_01H..."}},
        "too_large": {"summary": "Oversized body", "value": {
            "ok": False, "code": "invalid_request",
            "error": "request body too large", "request_id": "req_01H..."}},
        "timeout": {"summary": "Call timed out", "value": {
            "ok": False, "code": "timeout", "error": "call timed out",
            "request_id": "req_01H..."}},
    }
