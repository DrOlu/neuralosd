"""First-class HTTP API for neuralOSd.

A small stdlib server (no new runtime dependency) that exposes the instance
surface over `/v1`, preserving the refusal gate, the signed envelope and the
plan/apply/undo gate. The model routes; it never applies an action.

The route table lives in :mod:`neuralosd.openapi_api`; the server dispatches
on it and the OpenAPI document is generated from it, so a path cannot exist
in one and not the other.
"""
import collections
import contextlib
import contextvars
import hashlib
import hmac
import io
import json
import logging
import os
import re
import socket
import ssl
import tempfile
import threading
import time
import types
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from . import __version__
from .actuate import _plan_state, _read_journal, actuate
from .agentic import refusal_contract
from .agentloop import (AgentLoop, AgentLoopStore, LoopError,
                        apply_response_options, compact_menu, explain,
                        export_trace, tool_bundle, validate_request)
from .hitl import ConfirmRequired, ConfirmStore
from .openapi_api import ROUTES, build_spec
from .probe import iso8601_timestamp, normalize_args, validate_args
from .router import (GATE_VERSION, NoResults, REFUSAL_REASONS,
                     _cap_result_bytes, _cap_result_rows, audit_fields,
                     audit_source, jsonable, mask_pii)

LOG = logging.getLogger("neuralosd.api")

MAX_BODY = 1 << 20          # 1 MiB
MAX_OUTPUT = 8 << 20        # 8 MiB
DEFAULT_API_KEY = "neuralosd"
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class ApiState:
    """Per-instance state: the loaded instance, caches, locks and audit."""

    def __init__(self, name, path, inst, extender=None):
        self.name = name
        self.path = os.path.abspath(path)
        self.inst = inst
        self.extender = extender
        self.lock = threading.RLock()
        self.audit_lock = threading.Lock()
        self.requests = collections.OrderedDict()
        self.idem = collections.OrderedDict()
        self.audit_path = os.path.join(self.path, "audit.jsonl")
        self.confirm = ConfirmStore()
        self.loop_store = AgentLoopStore(self.path)
        _router = getattr(inst, "router", inst)
        _router.confirm_store = self.confirm


def _reload_instance(old_inst, path, confirm_store=None):
    """Reload an instance while preserving runtime configuration/plugins."""
    from ._cmd._common import load_instance
    old_router = getattr(old_inst, "router", old_inst)
    inst = load_instance(
        path,
        with_model=getattr(old_router, "model_fallback", None) is not None,
        model_provider=getattr(old_inst, "_model_provider", None),
        plugin_dirs=getattr(old_inst, "_plugin_dirs", None))
    try:
        from .plugins.loader import close_bundle
        close_bundle(getattr(old_inst, "plugins", None))
    except Exception:                                      # noqa: BLE001
        pass
    router = getattr(inst, "router", inst)
    # Runtime policy/config survives a reload; plugin-derived capability sets
    # come from the freshly loaded bundle (otherwise a plugin edit/reload
    # would silently keep the old hooks/sinks/provenance).
    for attr in ("confirm_store", "model_fallback", "strict_discards",
                 "pii_mask", "ttl", "audit_file", "audit_source",
                 "max_rows", "max_result_bytes", "min_question_coverage",
                 "floor", "margin", "refuse_stale", "cache_when_stale"):
        if hasattr(old_router, attr):
            setattr(router, attr, getattr(old_router, attr))
    # Keep runtime/operator hooks that were attached directly, while taking
    # the fresh plugin-derived hooks from the reloaded bundle. Old plugin
    # hooks are dropped so a disabled/edited plugin cannot keep hooking.
    _old_plugin_hooks = list(getattr(old_router, "_plugin_policy_hooks", []) or [])
    _old_plugin_sinks = list(getattr(old_router, "_plugin_audit_sinks", []) or [])
    _custom_hooks = [h for h in getattr(old_router, "policy_hooks", [])
                     if h not in _old_plugin_hooks]
    _custom_sinks = [h for h in getattr(old_router, "audit_sinks", [])
                     if h not in _old_plugin_sinks]
    if _custom_hooks:
        for h in _custom_hooks:
            if h not in router.policy_hooks:
                router.policy_hooks.append(h)
    if _custom_sinks:
        for h in _custom_sinks:
            if h not in router.audit_sinks:
                router.audit_sinks.append(h)
    if confirm_store is not None:
        router.confirm_store = confirm_store
    return inst


class _HttpError(Exception):
    def __init__(self, status, code, message, extra=None, headers=None):
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}
        self.headers = dict(headers or {})
        super().__init__(message)


def _problem(status, code, message, request_id, extra=None):
    """Uniform error body: legacy fields plus additive RFC 7807-like keys."""
    titles = {
        "invalid_request": "Bad Request", "unauthorized": "Unauthorized",
        "forbidden": "Forbidden", "not_found": "Not Found",
        "method_not_allowed": "Method Not Allowed",
        "conflict": "Conflict", "gone": "Gone",
        "length_required": "Length Required",
        "payload_too_large": "Payload Too Large",
        "refused": "Refused", "rate_limited": "Too Many Requests",
        "timeout": "Gateway Timeout", "internal": "Internal Server Error",
    }
    return {
        "ok": False, "code": code, "error": message,
        "request_id": request_id,
        "type": f"https://drolu.github.io/neuralosd/errors/{code}",
        "title": titles.get(code, code.replace("_", " ").title()),
        "status": int(status), "detail": message,
        **(extra or {}),
    }


def _match(template, path):
    """Match a path template; return params or None."""
    t = template.strip("/").split("/")
    p = path.strip("/").split("/")
    if len(t) != len(p) and not (template == "/healthz"):
        # the root templates have no variables; exact segment count is right
        return None
    if len(t) != len(p):
        return None
    params = {}
    for want, got in zip(t, p):
        if want.startswith("{") and want.endswith("}"):
            params[want[1:-1]] = got
        elif want != got:
            return None
    return params


def _int(value, default, lo, hi):
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _num(value, default, lo, hi):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _body_bool(value, default=False):
    """Parse a JSON/HTTP boolean without bool("false") == True surprises."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


def _validate_args(meta, args):
    """Strict form of probe.validate_args — the by-name run path.

    A programmatic caller naming an argument explicitly gets exactly what the
    menu declares: enum membership, pattern and range are all enforced, with
    no lenient coercion. The model path uses the lenient form, because the
    selector copies spans from the question and a valid period the enum does
    not list ("nov 2026") must still run.
    """
    return validate_args(meta, args, lenient=False)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    MAX_WORKERS = 64

    def __init__(self, addr, handler, api, ssl_context=None):
        self.api = api
        self._slots = threading.BoundedSemaphore(self.MAX_WORKERS)
        super().__init__(addr, handler)
        if ssl_context is not None:
            self.socket = ssl_context.wrap_socket(self.socket,
                                                  server_side=True)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Api:
    def __init__(self, states, api_keys, read_only=False, timeout=300,
                 max_body=MAX_BODY, max_output=MAX_OUTPUT, audit=True,
                 plan_ttl=86400, quiet=False, host="127.0.0.1", port=9998,
                 legacy_open=False, allow_mesh=False, mesh_transport=None,
                 auto_timeout=None, rate_limit=0, rate_window=60):
        self.states = {s.name: s for s in states}
        self.api_keys = list(dict.fromkeys(k for k in api_keys if k))
        self.legacy_open = bool(legacy_open)
        self.allow_mesh = bool(allow_mesh)
        self.mesh_transport = mesh_transport
        self.read_only = read_only
        self.timeout = max(1, int(timeout))
        self.max_body = max(1, int(max_body))
        self.max_output = max(1, int(max_output))
        self.audit_enabled = bool(audit)
        self.plan_ttl = max(0, int(plan_ttl))
        self.quiet = quiet
        self.host = host
        self.port = port
        self.auto_timeout = auto_timeout
        self.started = time.time()
        self.rate_limit = max(0, int(rate_limit or 0))
        self.rate_window = max(1, int(rate_window or 60))
        self._rate_lock = threading.Lock()
        self._rate_events = collections.defaultdict(collections.deque)

    # -- plugin-provided enterprise capabilities -------------------------
    def plugin_registries(self):
        out = []
        for state in self.states.values():
            router = getattr(state.inst, "router", state.inst)
            reg = getattr(router, "plugin_registry", None)
            if reg is None:
                bundle = getattr(state.inst, "plugins", None)
                reg = getattr(bundle, "registry", None)
            if reg is not None:
                out.append((state.name, reg))
        return out

    def auth_providers(self):
        out = []
        for _sname, reg in self.plugin_registries():
            for name, provider in reg.auth_providers().items():
                out.append((name, provider))
        return out

    def tenant_resolvers(self):
        out = []
        for _sname, reg in self.plugin_registries():
            out.extend(reg.tenant_resolvers())
        return out

    def check_rate_limit(self, key_id, tenant=None):
        """Return (allowed, retry_after_seconds, remaining)."""
        if self.rate_limit <= 0:
            return True, 0, None
        now = time.time()
        bucket = (key_id or "anon", tenant or "-")
        with self._rate_lock:
            cutoff = now - self.rate_window
            if len(self._rate_events) > 256:
                for key in [k for k, dq in self._rate_events.items()
                            if not dq or dq[-1] <= cutoff]:
                    self._rate_events.pop(key, None)
            q = self._rate_events[bucket]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.rate_limit:
                retry = max(1, int(self.rate_window - (now - q[0]) + 0.999))
                return False, retry, 0
            q.append(now)
            return True, 0, max(0, self.rate_limit - len(q))

    # -- helpers --------------------------------------------------------
    def state(self, name):
        st = self.states.get(name)
        if st is None:
            raise _HttpError(404, "not_found", f"unknown instance: {name}")
        return st

    def primary(self):
        if not self.states:
            raise _HttpError(503, "internal", "no instance configured")
        return next(iter(self.states.values()))

    def key_id(self, key):
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


class Handler(BaseHTTPRequestHandler):
    timeout = 310
    protocol_version = "HTTP/1.1"

    def address_string(self):
        # AF_UNIX: client_address is a string (often ""), not (host, port).
        # Indexing it with [0] raised IndexError and killed the response
        # before any byte was written.
        addr = self.client_address
        if isinstance(addr, str):
            return addr or "unix"
        return super().address_string()

    @property
    def api(self):
        return self.server.api

    # -- transport ------------------------------------------------------
    def _send(self, status, payload, request_id, content_type="application/json",
              extra=None):
        if isinstance(payload, (dict, list)):
            body = json.dumps(payload, ensure_ascii=False, default=str).encode()
        elif isinstance(payload, bytes):
            body = payload
        else:
            body = str(payload).encode()
        if len(body) > self.api.max_output:
            status = 500
            body = json.dumps({
                "ok": False, "code": "internal",
                "error": "response exceeds the output cap",
                "request_id": request_id}).encode()
            content_type = "application/json"
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Request-Id", request_id)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if not getattr(self, "_head_only", False):
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _error(self, status, code, message, request_id, headers=None):
        self._send(status, _problem(status, code, message, request_id),
                   request_id, extra=headers or {})

    def _request_id(self):
        supplied = self.headers.get("X-Request-Id")
        if supplied and re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", supplied):
            return supplied
        return "req_" + uuid.uuid4().hex[:20]

    def _presented_key(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[len("Bearer "):]
        return self.headers.get("X-API-Key") or ""

    def _authenticate(self):
        key = self._presented_key()
        self.identity = None
        self.identity_role = None
        self.subject = None
        if key:
            for expected in self.api.api_keys:
                if hmac.compare_digest(key.encode(), expected.encode()):
                    self.key_id = self.api.key_id(key)
                    self.identity = {"subject": f"api-key:{self.key_id}",
                                     "key_id": self.key_id, "roles": []}
                    self.subject = self.identity["subject"]
                    return
        headers_dict = {str(k): v for k, v in self.headers.items()}
        for name, provider in self.api.auth_providers():
            try:
                if hasattr(provider, "authenticate"):
                    ident = provider.authenticate(headers_dict, key)
                elif callable(provider):
                    try:
                        ident = provider(headers_dict, key)
                    except TypeError:
                        ident = provider(key)
                else:
                    ident = None
            except Exception:                              # noqa: BLE001
                ident = None
            if isinstance(ident, dict) and ident:
                self.identity = dict(ident)
                self.key_id = str(ident.get("key_id") or
                                  self.api.key_id(key))
                self.subject = ident.get("subject") or ident.get("user")
                roles = ident.get("roles") or []
                if isinstance(roles, str):
                    roles = [roles]
                self.identity_role = (ident.get("role")
                                      or (roles[0] if roles else None))
                return
        if not key:
            raise _HttpError(401, "unauthorized",
                             "missing bearer token or X-API-Key",
                             headers={"WWW-Authenticate": "Bearer"})
        raise _HttpError(401, "unauthorized", "invalid API key",
                         headers={"WWW-Authenticate": "Bearer"})

    def _read_body(self):
        # We do not decode chunked framing. Silently treating it as an empty
        # body turned `apply {"dry_run": true}` into a REAL apply; require a
        # length instead of guessing.
        if self.headers.get("Transfer-Encoding"):
            raise _HttpError(411, "length_required",
                             "chunked bodies are not supported; send a "
                             "Content-Length")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            raise _HttpError(400, "invalid_request", "invalid Content-Length")
        if n < 0:
            raise _HttpError(400, "invalid_request", "invalid Content-Length")
        if n > self.api.max_body:
            remaining = min(n, 8 << 20)
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
            self.close_connection = True
            raise _HttpError(413, "invalid_request", "request body too large")
        raw = self.rfile.read(n) or b"{}"
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise _HttpError(400, "invalid_request",
                             f"malformed JSON: {exc}")
        if not isinstance(payload, dict):
            raise _HttpError(400, "invalid_request",
                             "body must be a JSON object")
        return payload

    def _drain_request_body(self):
        """Consume a small unread body; otherwise close the connection.

        Leaving a GET/DELETE body on the socket made the next keep-alive
        request parse its bytes off the front of the request line.
        """
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self.close_connection = True
            return
        if n <= 0:
            return
        if n > 65536:
            self.close_connection = True
            return
        remaining = n
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                self.close_connection = True
                break
            remaining -= len(chunk)

    def _call(self, fn, timeout):
        # A daemon thread, not a ThreadPoolExecutor: a timed-out worker cannot
        # be cancelled, and executor threads are joined at interpreter exit,
        # so a slow probe could hang shutdown (and leak an executor per call).
        box = {}
        done = threading.Event()
        ctx = contextvars.copy_context()

        def runner():
            try:
                box["value"] = ctx.run(fn)
            except BaseException as exc:          # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=runner, daemon=True,
                                  name="neuralosd-api-call")
        thread.start()
        if not done.wait(timeout):
            raise _HttpError(504, "timeout", "call timed out")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    # -- dispatch -------------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_HEAD(self):
        self._head_only = True
        try:
            self._dispatch("GET")
        finally:
            self._head_only = False

    def do_OPTIONS(self):
        path = self.path.split("?", 1)[0] or "/"
        allowed = sorted({m for m, t, _tag, _summary in ROUTES
                          if _match(t, path) is not None})
        rid = self._request_id()
        if not allowed:
            self._error(404, "not_found", "not found", rid)
            return
        self._send(204, b"", rid, content_type="text/plain", extra={
            "Allow": ", ".join(allowed + ["OPTIONS", "HEAD"])})

    def _dispatch(self, method):
        original_method = getattr(self, "command", method) or method
        lookup_method = "GET" if method == "HEAD" else method
        path = self.path.split("?", 1)[0] or "/"
        query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        request_id = self._request_id()
        start = time.time()
        opened = {"key_id": None, "probe": None, "plan_id": None,
                  "outcome": "error", "refusal_reason": None,
                  "question_sha256": None, "instance": None,
                  "tenant": None, "subject": None}
        meta = {}
        body_read = False
        headers_extra = {}
        self.tenant = None
        self.role = None
        try:
            template = None
            params = None
            allowed_methods = set()
            for m, t, _tag, _summary in ROUTES:
                candidate = _match(t, path)
                if candidate is None:
                    continue
                allowed_methods.add(m)
                if m != lookup_method:
                    continue
                if template is None:
                    template, params = t, candidate
            if template is None:
                if allowed_methods and lookup_method != "OPTIONS":
                    allow = ", ".join(sorted(allowed_methods | {"HEAD",
                                                                  "OPTIONS"}))
                    raise _HttpError(
                        405, "method_not_allowed",
                        f"method {original_method} not allowed for {path}",
                        headers={"Allow": allow})
                raise _HttpError(404, "not_found", "not found")
            # The route itself names the instance: audit coverage must not
            # depend on a handler happening to put a string in its payload.
            opened["instance"] = params.get("instance")
            open_paths = {"/healthz", "/openapi.json", "/docs"}
            if self.api.legacy_open:
                # Pre-3.2 compatibility: a loopback server with no explicit
                # key kept /ask open. The /v1 surface is always authenticated.
                open_paths.add("/ask")
            if template not in open_paths:
                self._authenticate()
                opened["key_id"] = self.key_id
                opened["subject"] = getattr(self, "subject", None)
                identity = getattr(self, "identity", None) or {}
                tenant = identity.get("tenant") if isinstance(identity, dict) else None
                # Plugin tenant resolvers can override/provide the tenant from
                # trusted headers or the authenticated identity.
                for _owner, name, resolver in self.api.tenant_resolvers():
                    try:
                        if hasattr(resolver, "resolve"):
                            resolved = resolver.resolve(
                                {str(k): v for k, v in self.headers.items()},
                                identity)
                        elif callable(resolver):
                            try:
                                resolved = resolver(
                                    {str(k): v for k, v in self.headers.items()},
                                    identity)
                            except TypeError:
                                resolved = resolver(identity)
                        else:
                            resolved = None
                    except Exception as exc:               # noqa: BLE001
                        raise _HttpError(
                            403, "forbidden",
                            f"tenant resolution failed: {exc}")
                    if resolved:
                        tenant = str(resolved)
                if tenant is not None:
                    tenant_s = str(tenant)
                    if (not tenant_s.strip() or len(tenant_s) > 128 or
                            any(ord(ch) < 32 or ord(ch) == 127
                                for ch in tenant_s)):
                        raise _HttpError(400, "invalid_request",
                                         "invalid tenant identifier")
                self.tenant = str(tenant) if tenant else None
                opened["tenant"] = self.tenant
                self.role = (self.headers.get("X-NeuralOS-Role")
                             or getattr(self, "identity_role", None))
                if self.api.rate_limit > 0:
                    allowed, retry, remaining = self.api.check_rate_limit(
                        opened["key_id"], self.tenant)
                    if not allowed:
                        raise _HttpError(
                            429, "rate_limited",
                            f"rate limit exceeded ({self.api.rate_limit} "
                            f"requests per {self.api.rate_window}s)",
                            headers={
                                "Retry-After": str(retry),
                                "X-RateLimit-Limit": str(self.api.rate_limit),
                                "X-RateLimit-Remaining": "0",
                            })
                    headers_extra["X-RateLimit-Limit"] = str(
                        self.api.rate_limit)
                    headers_extra["X-RateLimit-Remaining"] = str(remaining)
            handler = self._ops().get((lookup_method, template))
            if handler is None:
                raise _HttpError(404, "not_found", "not found")
            body = {}
            if lookup_method in ("POST", "PATCH", "PUT"):
                body = self._read_body()
                body_read = True
            from . import identity as _identity
            with _identity.tenant_scope(self.tenant), \
                    _identity.subject_scope(getattr(self, "subject", None)), \
                    _identity.bound(self.role):
                status, payload, meta = handler(params, body, query,
                                                request_id)
        except _HttpError as exc:
            if original_method in ("POST", "PATCH", "PUT") and not body_read:
                self.close_connection = True
            status = exc.status
            payload = _problem(status, exc.code, exc.message, request_id,
                               exc.extra)
            headers_extra.update(exc.headers)
            meta = {}
        except LoopError as exc:
            if original_method in ("POST", "PATCH", "PUT") and not body_read:
                self.close_connection = True
            status = exc.status
            payload = _problem(status, exc.code, str(exc), request_id,
                               exc.extra)
            meta = {}
        except SystemExit as exc:
            # load_instance signals a missing/broken instance with SystemExit
            # (a BaseException): it used to escape and drop the connection
            # with no JSON error at all.
            if original_method in ("POST", "PATCH", "PUT") and not body_read:
                self.close_connection = True
            LOG.warning("instance exit while handling %s %s: %s",
                        original_method, path, exc)
            status = 500
            payload = _problem(500, "internal", "internal server error",
                               request_id)
            meta = {}
        except Exception:  # noqa: BLE001 — the surface must not crash
            if original_method in ("POST", "PATCH", "PUT") and not body_read:
                self.close_connection = True
            LOG.exception("unhandled API error for %s %s (request_id=%s)",
                          original_method, path, request_id)
            status = 500
            payload = _problem(500, "internal", "internal server error",
                               request_id)
            meta = {}
        duration = (time.time() - start) * 1000.0
        if isinstance(payload, dict) and not meta.get("no_request_id"):
            payload.setdefault("request_id", request_id)
            payload.pop("_audit", None)
        # Strong ETags + If-None-Match for stable read resources (REST).
        etag_routes = {
            "/v1/instances", "/v1/instances/{instance}",
            "/v1/instances/{instance}/menu",
            "/v1/instances/{instance}/plugins",
            "/v1/instances/{instance}/plugins/{plugin}",
        }
        if (lookup_method == "GET" and status == 200 and
                template in etag_routes and isinstance(payload, dict)):
            stable = {k: v for k, v in payload.items()
                      if k != "request_id"}
            canonical = json.dumps(stable, sort_keys=True,
                                   separators=(",", ":"),
                                   default=str).encode("utf-8")
            etag = '"' + hashlib.sha256(canonical).hexdigest()[:32] + '"'
            if self.headers.get("If-None-Match") in (etag, "W/" + etag,
                                                     "*"):
                status = 304
                payload = b""
                headers_extra["ETag"] = etag
            else:
                headers_extra["ETag"] = etag
        # Audit BEFORE the response: the row must be durable by the time the
        # caller has the answer (a consumer may read the ledger immediately).
        # The block is exception-safe, so a logging failure cannot turn an
        # answer into an error.
        try:
            instance = opened.get("instance") or meta.get("instance")
            if instance is None and isinstance(payload, dict):
                instance = payload.get("instance")
            state = (self.api.states.get(instance)
                     if isinstance(instance, str) and instance else None)
            if self.api.audit_enabled and state is not None and status != 401:
                _api_ts = time.time()
                row = {
                    "event_id": "evt_" + uuid.uuid4().hex[:16],
                    "ts": _api_ts,
                    "ts_utc": iso8601_timestamp(_api_ts),
                    "request_id": request_id,
                    "remote": self.address_string(),
                    "key_id": opened["key_id"],
                    "subject": opened.get("subject"),
                    "tenant": opened.get("tenant"),
                    "role": self.role,
                    "method": original_method, "path": path,
                    "instance": state.name,
                    "probe": meta.get("probe"),
                    "plan_id": meta.get("plan_id"),
                    "outcome": ("refused" if meta.get("refusal_reason")
                                else "answered" if status < 400
                                else "error"),
                    "status": status,
                    "duration_ms": round(duration, 1),
                    "refusal_reason": meta.get("refusal_reason"),
                    "question_sha256": meta.get("question_sha256"),
                }
                self._audit_append(state, row)
        except Exception:
            pass
        if not body_read:
            if lookup_method in ("POST", "PATCH", "PUT"):
                self.close_connection = True
            else:
                self._drain_request_body()
        self._send(status, payload, request_id,
                   content_type=meta.get("content_type", "application/json"),
                   extra=headers_extra)

    def _audit_append(self, state, row):
        with state.audit_lock:
            prev = "00"
            try:
                with open(state.audit_path, encoding="utf-8") as fh:
                    last = None
                    for line in fh:
                        if line.strip():
                            last = line
                if last:
                    prev = json.loads(last).get("hash") or "00"
            except (OSError, ValueError):
                prev = "00"
            row = {**row, "prev": prev}
            canonical = json.dumps(row, sort_keys=True,
                                   separators=(",", ":")).encode()
            row["hash"] = hashlib.sha256(prev.encode() + canonical).hexdigest()
            try:
                with open(state.audit_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError:
                pass

    # -- operation table ------------------------------------------------
    def _ops(self):
        return {
            ("GET", "/healthz"): self._h_healthz,
            ("GET", "/openapi.json"): self._h_openapi,
            ("GET", "/docs"): self._h_docs,
            ("POST", "/ask"): self._h_ask_legacy,
            ("GET", "/v1/version"): self._h_version,
            ("GET", "/v1/instances"): self._h_instances,
            ("GET", "/v1/instances/{instance}"): self._h_instance,
            ("GET", "/v1/instances/{instance}/health"): self._h_health,
            ("GET", "/v1/instances/{instance}/capabilities"): self._h_caps,
            ("GET", "/v1/instances/{instance}/menu"): self._h_menu,
            ("GET", "/v1/instances/{instance}/menu/{probe}"): self._h_menu_probe,
            ("GET", "/v1/instances/{instance}/gate"): self._h_gate,
            ("GET", "/v1/instances/{instance}/model"): self._h_model,
            ("GET", "/v1/instances/{instance}/golden"): self._h_golden,
            ("GET", "/v1/instances/{instance}/config"): self._h_config,
            ("GET", "/v1/instances/{instance}/stats"): self._h_stats,
            ("POST", "/v1/instances/{instance}/ask"): self._h_ask,
            ("POST", "/v1/instances/{instance}/confirm/{token}"): self._h_confirm,
            ("POST", "/v1/confirm/{token}"): self._h_confirm_primary,
            ("POST", "/v1/instances/{instance}/probes/{probe}/run"): self._h_probe_run,
            ("POST", "/v1/instances/{instance}/validate"): self._h_validate,
            ("GET", "/v1/instances/{instance}/agent/plans"): self._h_agent_plans,
            ("POST", "/v1/instances/{instance}/agent/plan"): self._h_agent_plan,
            ("GET", "/v1/instances/{instance}/agent/plans/{plan_id}"): self._h_agent_plan_get,
            ("POST", "/v1/instances/{instance}/agent/plans/{plan_id}/edit"): self._h_agent_plan_edit,
            ("POST", "/v1/instances/{instance}/agent/plans/{plan_id}/approve"): self._h_agent_plan_approve,
            ("POST", "/v1/instances/{instance}/agent/plans/{plan_id}/run"): self._h_agent_plan_run,
            ("GET", "/v1/instances/{instance}/agent/runs"): self._h_agent_runs,
            ("POST", "/v1/instances/{instance}/agent/runs"): self._h_agent_run_create,
            ("GET", "/v1/instances/{instance}/agent/runs/{run_id}"): self._h_agent_run_get,
            ("GET", "/v1/instances/{instance}/agent/runs/{run_id}/events"): self._h_agent_run_events,
            ("GET", "/v1/instances/{instance}/agent/runs/{run_id}/wait"): self._h_agent_run_wait,
            ("POST", "/v1/instances/{instance}/agent/runs/{run_id}/cancel"): self._h_agent_run_cancel,
            ("POST", "/v1/instances/{instance}/agent/runs/{run_id}/resume"): self._h_agent_run_resume,
            ("GET", "/v1/instances/{instance}/agent/approvals"): self._h_agent_approvals,
            ("GET", "/v1/instances/{instance}/agent/approvals/{token}"): self._h_agent_approval_get,
            ("POST", "/v1/instances/{instance}/agent/approvals/{token}/decide"): self._h_agent_approval_decide,
            ("GET", "/v1/instances/{instance}/agent/tools"): self._h_agent_tools,
            ("GET", "/v1/instances/{instance}/agent/trace"): self._h_agent_trace,
            ("GET", "/v1/instances/{instance}/agent/explain/{ident}"): self._h_agent_explain,
            ("GET", "/v1/instances/{instance}/requests/{request_id}"): self._h_request,
            ("GET", "/v1/instances/{instance}/requests/{request_id}/envelope"): self._h_request_env,
            ("GET", "/v1/instances/{instance}/plans"): self._h_plans,
            ("GET", "/v1/instances/{instance}/plans/{plan_id}"): self._h_plan,
            ("POST", "/v1/instances/{instance}/plans/{plan_id}/apply"): self._h_apply,
            ("POST", "/v1/instances/{instance}/plans/{plan_id}/undo"): self._h_undo,
            ("GET", "/v1/instances/{instance}/plans/{plan_id}/diff"): self._h_plan_diff,
            ("GET", "/v1/instances/{instance}/exceptions"): self._h_exceptions,
            ("POST", "/v1/instances/{instance}/exceptions/{plan_id}/ack"): self._h_exception_ack,
            ("GET", "/v1/metrics"): self._h_metrics_global,
            ("GET", "/v1/instances/{instance}/plans/{plan_id}/events"): self._h_events,
            ("GET", "/v1/instances/{instance}/audit"): self._h_audit,
            ("GET", "/v1/instances/{instance}/audit/{event_id}"): self._h_audit_event,
            ("GET", "/v1/instances/{instance}/audit/verify"): self._h_audit_verify,
            ("GET", "/v1/instances/{instance}/refusals"): self._h_refusals,
            ("POST", "/v1/instances/{instance}/reload"): self._h_reload,
            ("GET", "/v1/instances/{instance}/metrics"): self._h_metrics,
            ("GET", "/v1/instances/{instance}/lint"): self._h_lint,
            ("GET", "/v1/instances/{instance}/gaps"): self._h_gaps,
            ("POST", "/v1/instances/{instance}/golden/run"): self._h_golden_run,
            ("GET", "/v1/instances/{instance}/shadow"): self._h_shadow,
            ("POST", "/v1/instances/{instance}/shadow/{name}/evaluate"): self._h_shadow_eval,
            ("POST", "/v1/instances/{instance}/shadow/{name}/promote"): self._h_shadow_promote,
            ("POST", "/v1/instances/{instance}/mothball"): self._h_mothball,
            ("GET", "/v1/instances/{instance}/synonyms"): self._h_synonyms,
            ("POST", "/v1/instances/{instance}/synonyms/apply"): self._h_synonyms_apply,
            ("POST", "/v1/instances/{instance}/calibrate"): self._h_calibrate,
            ("GET", "/v1/instances/{instance}/catalog"): self._h_catalog,
            ("GET", "/v1/instances/{instance}/openapi"): self._h_openapi_probe,
            ("GET", "/v1/instances/{instance}/slo"): self._h_slo,
            ("GET", "/v1/instances/{instance}/snapshots"): self._h_snapshots,
            ("POST", "/v1/instances/{instance}/snapshot"): self._h_snapshot,
            ("GET", "/v1/plugins"): self._h_plugins,
            ("GET", "/v1/instances/{instance}/plugins"): self._h_instance_plugins,
            ("GET", "/v1/instances/{instance}/plugins/{plugin}"): self._h_instance_plugin,
            ("GET", "/v1/instances/{instance}/plugins/{plugin}/health"): self._h_instance_plugin_health,
            ("POST", "/v1/instances/{instance}/plugins/{plugin}/reload"): self._h_instance_plugin_reload,
            ("PATCH", "/v1/instances/{instance}/plugins/{plugin}"): self._h_instance_plugin_patch,
            ("DELETE", "/v1/instances/{instance}/plugins/{plugin}"): self._h_instance_plugin_delete,
            ("GET", "/v1/instances/{instance}/sbom"): self._h_sbom,
            ("GET", "/v1/instances/{instance}/compliance"): self._h_compliance,
            ("POST", "/v1/instances/{instance}/legal-hold"): self._h_legal_hold,
            ("GET", "/v1/system/backends"): self._h_backends,
            ("GET", "/v1/system/doors"): self._h_doors,
            ("POST", "/v1/instances/{instance}/mesh/discover"): self._h_mesh_discover,
            ("POST", "/v1/instances/{instance}/mesh/preflight"): self._h_mesh_preflight,
            ("POST", "/v1/instances/{instance}/mesh/delegate"): self._h_mesh_delegate,
        }

    # -- discovery ------------------------------------------------------
    def _h_healthz(self, params, body, query, rid):
        return 200, {"ok": True, "request_id": rid}, {}

    def _h_openapi(self, params, body, query, rid):
        host = self.headers.get("Host") or f"{self.api.host}:{self.api.port}"
        # The document is a specification, not an API response: it must not
        # gain a request_id field (that invalidates the root schema).
        return (200, build_spec(host.split(":")[0], self.api.port),
                {"no_request_id": True})

    def _h_docs(self, params, body, query, rid):
        return 200, _docs_html(), {"content_type": "text/html"}

    def _h_version(self, params, body, query, rid):
        model = {"name": "needle-3", "params": 121_000_000,
                 "quantization": "2-bit"}
        try:
            import needle
            model["available"] = True
            model["version"] = getattr(needle, "__version__", None)
        except Exception:
            model["available"] = False
        loaded = any(getattr(getattr(s.inst, "router", s.inst),
                             "model_fallback", None)
                     for s in self.api.states.values())
        model["loaded"] = bool(loaded)
        return 200, {"ok": True, "version": __version__,
                     "gate_version": GATE_VERSION, "model": model,
                     "instances": {
                         s.name: getattr(s.inst, "router", s.inst).menu_version
                         for s in self.api.states.values()}}, {}

    def _h_instances(self, params, body, query, rid):
        return 200, {"ok": True, "instances": [
            self._instance_dict(s) for s in self.api.states.values()]}, {}

    def _instance_dict(self, s):
        router = getattr(s.inst, "router", s.inst)
        try:
            from .instances import instance_health
            fleet = instance_health(s.path, router=router)
        except Exception:                          # noqa: BLE001
            fleet = {}
        _bundle = getattr(s.inst, "plugins", None)
        _plugins = len(getattr(getattr(_bundle, "registry", None),
                               "records", {}) or {})
        return {"name": s.name, "path": s.path,
                "probes": len(getattr(router, "metas", [])),
                "probe_count": len(getattr(router, "metas", [])),
                "plugins": _plugins,
                "menu_version": router.menu_version,
                "gate_version": GATE_VERSION,
                "model_loaded": getattr(router, "model_fallback", None)
                is not None,
                "read_only": self.api.read_only,
                "health": fleet.get("health", "unknown"),
                "data_as_of": fleet.get("data_as_of"),
                "freshness": fleet.get("freshness"),
                "last_checked_at": fleet.get("last_checked_at")}

    def _h_instance(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        return 200, {"ok": True, "instance": self._instance_dict(s)}, {}

    def _h_health(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        ready, error, degraded = False, None, False
        budget = _num((query.get("timeout_s") or ["10"])[0], 10, 1, 120)
        try:
            menu = router.menu()
            if menu and menu[0].get("triggers"):
                with audit_source("watchdog"):
                    try:
                        self._call(lambda: s.inst.ask(menu[0]["triggers"][0],
                                                      use_cache=True), budget)
                    except NoResults:
                        # The gate answered with a refusal. That is the
                        # runtime working, not the instance being down: a
                        # first trigger that needs arguments must not turn
                        # a healthy instance into a 503.
                        pass
                    except _HttpError as exc:
                        # A slow live source (cloud APIs on a cold start) is
                        # degraded, not down: the menu, gate and model are
                        # loaded and cached answers still work.
                        if exc.status != 504:
                            raise
                        degraded, error = True, "call timed out"
            ready = True
        except Exception as exc:
            error = str(exc)[:200]
        status = 200 if ready else 503
        return status, {"ok": ready, "ready": ready, "degraded": degraded,
                        "instance": s.name,
                        "probes": len(getattr(router, "metas", [])),
                        **({"error": error} if error else {})}, {}

    def _h_caps(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        return 200, {"ok": True, "capabilities": [
            {"name": m.name, "description": m.description,
             "triggers": list(m.triggers or [])}
            for m in router.metas]}, {}

    def _h_menu(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        detail = (query.get("detail") or ["full"])[0]
        if detail not in ("compact", "full"):
            raise _HttpError(400, "invalid_request",
                             "detail must be compact or full")
        menu = compact_menu(s.inst.router.metas, detail=detail) \
            if detail == "compact" else s.inst.menu
        return 200, {"ok": True, "menu": menu, "detail": detail,
                     "menu_version": s.inst.router.menu_version}, {}

    def _h_menu_probe(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        name = params["probe"]
        entry = next((m for m in s.inst.menu if m.get("name") == name), None)
        if entry is None:
            raise _HttpError(404, "not_found", f"unknown probe: {name}")
        return 200, {"ok": True, "probe": entry}, {}

    def _h_gate(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        return 200, {"ok": True, "gate_version": GATE_VERSION,
                     "reasons": sorted(REFUSAL_REASONS),
                     "rules": {
                         "floor": getattr(router, "floor", None),
                         "margin": getattr(router, "margin", None),
                         "min_question_coverage": getattr(
                             router, "min_question_coverage", None),
                         "refuse_disjunction": getattr(
                             router, "refuse_disjunction", None)}}, {}

    def _h_model(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        out = {"ok": True, "name": "needle-3", "params": 121_000_000,
               "quantization": "2-bit",
               "loaded": getattr(router, "model_fallback", None) is not None}
        try:
            import needle
            out["available"] = True
            out["version"] = getattr(needle, "__version__", None)
        except Exception:
            out["available"] = False
        return 200, out, {}

    def _h_golden(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        path = os.path.join(s.path, "golden.json")
        try:
            with open(path, encoding="utf-8") as fh:
                bank = json.load(fh)
        except (OSError, ValueError):
            bank = {}
        items = (bank.get("items") or []) if isinstance(bank, dict) else []
        cases = [{"q": it.get("q"), "expect_probe": it.get("expect_probe"),
                  "expect_refusal": bool(it.get("expect_refusal"))}
                 for it in items if isinstance(it, dict)][:1000]
        return 200, {"ok": True, "cases": cases,
                     "count": len(cases),
                     "last_verification": None}, {}

    def _h_config(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        return 200, {"ok": True, "name": s.name, "path": s.path,
                     "read_only": self.api.read_only,
                     "menu_version": router.menu_version,
                     "gate_version": GATE_VERSION,
                     "probes": len(router.metas),
                     "plugins": len(getattr(
                         getattr(getattr(s.inst, "plugins", None), "registry",
                                 None), "records", {}) or {}),
                     "limits": {"timeout": self.api.timeout,
                                "probe_timeout_s": getattr(
                                    router, "probe_timeout_s", None),
                                "max_body": self.api.max_body,
                                "max_output": self.api.max_output,
                                "plan_ttl": self.api.plan_ttl,
                                "rate_limit": self.api.rate_limit,
                                "rate_window": self.api.rate_window}}, {}

    def _h_stats(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        plans = len({p["plan_id"] for p in self._plans_data(s)})
        ask_rows = self._count_lines(getattr(router, "audit_file", ""))
        api_rows = self._count_lines(s.audit_path)
        return 200, {"ok": True, "instance": s.name,
                     "probes": len(router.metas), "plans": plans,
                     "audit_rows": api_rows, "ask_rows": ask_rows}, {}

    @staticmethod
    def _count_lines(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return sum(1 for line in fh if line.strip())
        except OSError:
            return 0

    # -- ask / probes ---------------------------------------------------
    def _ask_for_state(self, s, question, timeout, refresh=False):
        """Ask through the instance (or its autonomous extender)."""
        ext = getattr(s, "extender", None)
        if refresh:
            if ext is not None:
                return self._call(lambda: ext.ask(question, use_cache=False),
                                  timeout)
            return self._call(
                lambda: s.inst.ask(question, use_cache=False), timeout)
        if ext is not None:
            return self._call(lambda: ext.ask(question), timeout)
        return self._call(lambda: s.inst.ask(question), timeout)

    @staticmethod
    def _refresh_flag(body, query, options):
        """True when body.refresh / options.refresh / ?refresh=1 asks for a
        forced cache bypass."""
        for val in (body.get("refresh"), options.get("refresh")
                    if isinstance(options, dict) else None):
            if isinstance(val, bool):
                if val:
                    return True
            elif isinstance(val, str) and val.strip().lower() in (
                    "1", "true", "yes", "on"):
                return True
            elif isinstance(val, (int, float)) and val:
                return True
        qv = (query or {}).get("refresh")
        if isinstance(qv, (list, tuple)):
            qv = qv[0] if qv else None
        if isinstance(qv, str) and qv.strip().lower() in (
                "1", "true", "yes", "on"):
            return True
        return False

    def _h_ask_legacy(self, params, body, query, rid):
        """The pre-3.2 raw-envelope `/ask`, kept for existing clients."""
        s = self.api.primary()
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            raise _HttpError(400, "invalid_request",
                             "question must be a non-empty string")
        qsha = hashlib.sha256(question.encode()).hexdigest()
        refresh = self._refresh_flag(body, query, {})
        with audit_source("serve"):
            try:
                env = self._ask_for_state(s, question,
                                          float(self.api.timeout),
                                          refresh=refresh)
            except NoResults as exc:
                env = dict(exc.envelope)
                env["mode"] = "refused"
                env.setdefault("refusal", refusal_contract(env))
                return 422, env, {"instance": s.name,
                                  "refusal_reason": env.get("refusal_reason"),
                                  "question_sha256": qsha}
            except ConfirmRequired as exc:
                extra = {"confirm_token": exc.token, "probe": exc.probe_name}
                if getattr(exc, "plan_id", ""):
                    extra["plan_id"] = exc.plan_id
                raise _HttpError(409, "conflict",
                                 f"probe requires confirmation "
                                 f"({exc.reason})", extra=extra)
        return 200, env, {"instance": s.name, "probe": env.get("probe"),
                          "question_sha256": qsha}

    def _h_ask(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            raise _HttpError(400, "invalid_request",
                             "question must be a non-empty string")
        options = body.get("options") or {}
        if not isinstance(options, dict):
            raise _HttpError(400, "invalid_request", "options must be an object")
        timeout = min(max(_int(options.get("timeout_ms"),
                              self.api.timeout * 1000, 1, 3_600_000) / 1000.0,
                          0.05), float(self.api.timeout))
        max_results = _int(options.get("max_results"), 1000, 1, 1000)
        include = bool(options.get("include_envelope", False))
        question_sha = hashlib.sha256(question.encode()).hexdigest()
        start = time.time()
        role = (self.headers.get("X-NeuralOS-Role")
                or getattr(self, "role", None))
        refresh = self._refresh_flag(body, query, options)
        with audit_source("serve"), audit_fields(
                agent_id=f"api:{getattr(self, 'key_id', None)}",
                surface="api"):
            try:
                from . import identity as _identity
                with _identity.bound(role):
                    _t = timeout
                    if getattr(s, "extender", None) is not None and \
                            getattr(self.api, "auto_timeout", None):
                        _t = max(_t, float(self.api.auto_timeout))
                    env = self._ask_for_state(s, question, _t,
                                              refresh=refresh)
            except NoResults as exc:
                env = dict(exc.envelope)
                env["mode"] = "refused"
            except ConfirmRequired as exc:
                extra = {"confirm_token": exc.token, "probe": exc.probe_name}
                if getattr(exc, "plan_id", ""):
                    extra["plan_id"] = exc.plan_id
                raise _HttpError(
                    409, "conflict",
                    f"probe requires confirmation ({exc.reason})",
                    extra=extra)
        duration = (time.time() - start) * 1000.0
        refusal = env.get("refusal_reason")
        refused = env.get("mode") == "refused" or (
            env.get("results") is None and refusal)
        results = env.get("results")
        if isinstance(results, list):
            results = results[:max_results]
        gate_version = GATE_VERSION
        menu_version = env.get("menu_version") or s.inst.router.menu_version
        meta = {"instance": s.name, "probe": env.get("probe"),
                "refusal_reason": refusal, "question_sha256": question_sha}
        shape_opts = {}
        for _k in ("detail", "fields", "limit", "cursor", "explain_cost"):
            if _k in options and options.get(_k) is not None:
                shape_opts[_k] = options[_k]
            elif _k in body and body.get(_k) is not None:
                shape_opts[_k] = body[_k]
            elif _k in query and query.get(_k) not in (None, [""]):
                _v = query[_k][0]
                if _k == "explain_cost":
                    _v = str(_v).lower() in ("1", "true", "yes", "on")
                shape_opts[_k] = _v
        if refused:
            out = {"ok": False, "code": "refused", "request_id": rid,
                   "instance": s.name, "refusal_reason": refusal,
                   "message": env.get("error") or "refused",
                   "gate_version": gate_version,
                   "menu_version": menu_version,
                   "refusal": refusal_contract(env)}
            for _k in ("suggestions", "scores", "missing_args", "probe_hint",
                       "audit", "ts_utc", "checked_utc", "checked_at",
                       "freshness", "data_as_of", "cached", "cached_at",
                       "age_s", "timeout", "warnings", "code_hash",
                       "stale_probe", "verification"):
                if env.get(_k) is not None:
                    out[_k] = env[_k]
            if include:
                out["envelope"] = env
            out = apply_response_options(out, env, shape_opts)
            self._store(s, out, env)
            return 422, out, meta
        out = {"ok": True, "request_id": rid, "instance": s.name,
               "probe": env.get("probe"), "mode": env.get("mode"),
               "refusal_reason": None, "results": results,
               "gate_version": gate_version, "menu_version": menu_version,
               "duration_ms": round(duration, 1)}
        # Additive envelope fields pass through to the /v1 response too:
        # freshness, summary/headline, audit linkage, UTC timestamps, cache
        # metadata, warnings and timeout flag.
        for _k in ("ts", "ts_utc", "checked_utc", "checked_at", "data_as_of",
                   "freshness", "verification", "summary", "headline",
                   "audit", "warnings", "timeout", "latency_ms", "cached",
                   "cached_at", "age_s", "probe_cached", "truncated",
                   "discarded", "confidence", "code_hash"):
            if env.get(_k) is not None:
                out[_k] = env[_k]
        if include:
            out["envelope"] = env
        out = apply_response_options(out, env, shape_opts)
        self._store(s, out, env)
        return 200, out, meta

    def _h_confirm(self, params, body, query, rid):
        # A confirm=True probe performs a side effect by definition; the
        # two-step HITL path must not become a read-only bypass.
        self._require_mutable()
        s = self.api.state(params["instance"])
        result = s.confirm.confirm(params["token"])
        if isinstance(result, dict) and result.get("mode") == "refused":
            # A refused APPLY (a change freeze, a cap, a policy hook) is a
            # policy answer, not a missing token — 404 sends the caller to
            # the wrong problem. The envelope carries the bare reason.
            raise _HttpError(
                409, result.get("refusal_reason") or "conflict",
                result.get("error") or "refused",
                extra={"refusal_reason": result.get("refusal_reason"),
                       "write": result.get("write")})
        from .oracles import error_message
        if isinstance(result, dict) and error_message(result.get("error")):
            raise _HttpError(404, "not_found", result["error"])
        result = dict(result) if isinstance(result, dict) else {
            "result": result}
        result["ok"] = True
        result["request_id"] = rid
        return 200, result, {"instance": s.name}

    def _h_confirm_primary(self, params, body, query, rid):
        """The documented shorthand for a single-instance server."""
        return self._h_confirm({"instance": self.api.primary().name,
                                "token": params["token"]}, body, query, rid)

    def _store(self, state, response, envelope):
        try:
            state.requests[response["request_id"]] = {
                "response": response, "envelope": envelope}
            state.requests.move_to_end(response["request_id"])
            while len(state.requests) > 500:
                state.requests.popitem(last=False)
        except Exception:
            pass

    def _h_probe_run(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        name = params["probe"]
        meta = next((m for m in s.inst.router.metas if m.name == name), None)
        if meta is None:
            raise _HttpError(404, "not_found", f"unknown probe: {name}")
        if getattr(meta, "confirm", False) or getattr(meta, "write", False):
            raise _HttpError(409, "conflict",
                             "this probe requires confirmation; ask it "
                             "through /ask")
        args = body.get("args") or {}
        if not isinstance(args, dict):
            raise _HttpError(400, "invalid_request", "args must be an object")
        args, errors = normalize_args(meta, args, lenient=False)
        if errors:
            raise _HttpError(400, "invalid_request", "; ".join(errors))
        if len(json.dumps(args, default=str)) > 100_000:
            raise _HttpError(400, "invalid_request", "args too large")
        router = s.inst.router
        verdict = router.policy_verdict(name, name, args)
        if verdict:
            raise _HttpError(403, "forbidden", verdict,
                             extra={"refusal_reason": verdict})
        include = _body_bool(body.get("include_envelope", False))
        start = time.time()
        from .router import ProbeTimeoutError, _call_probe_timeout
        _ptimeout = (getattr(meta, "timeout_s", None)
                     if getattr(meta, "timeout_s", None) is not None
                     else getattr(router, "probe_timeout_s", 60.0))
        with audit_source("serve"), audit_fields(
                agent_id=f"api:{getattr(self, 'key_id', None)}",
                surface="api"):
            try:
                result = self._call(
                    lambda: _call_probe_timeout(meta.function, args,
                                                _ptimeout, name),
                    float(self.api.timeout))
            except ProbeTimeoutError as exc:
                raise _HttpError(504, "timeout", str(exc),
                                 extra={"timeout": True})
        duration = (time.time() - start) * 1000.0
        if isinstance(result, dict):
            results = [{**result, "_tool": name}]
        elif isinstance(result, list):
            results = result
        else:
            results = None
        results, truncated = _cap_result_rows(
            results, getattr(router, "max_rows", 200) or 200)
        results = jsonable(mask_pii(results))
        results, truncated = _cap_result_bytes(
            results, getattr(router, "max_result_bytes", 1 << 20),
            truncated)
        env = {"ask_id": uuid.uuid4().hex[:12], "ts": time.time(),
               "question": name, "normalized": name, "probe": name,
               "menu_version": s.inst.router.menu_version,
               "mode": "probe", "confidence": None,
               "latency_ms": int(duration), "results": results}
        if truncated:
            env["truncated"] = truncated
        s.inst.router._audit(env)
        out = {"ok": True, "request_id": rid, "instance": s.name,
               "probe": name, "mode": "probe", "refusal_reason": None,
               "results": results, "gate_version": GATE_VERSION,
               "menu_version": env["menu_version"],
               "duration_ms": round(duration, 1)}
        if truncated:
            out["truncated"] = truncated
        if include:
            out["envelope"] = env
        self._store(s, out, env)
        return 200, out, {"instance": s.name, "probe": name}

    # -- agent loop surface --------------------------------------------
    def _agent_loop(self, s):
        loop = getattr(s, "_agent_loop_obj", None)
        if loop is None or getattr(loop, "inst", None) is not s.inst:
            loop = AgentLoop(s.inst, s.path, store=s.loop_store,
                             confirm_store=s.confirm)
            s._agent_loop_obj = loop
        return loop

    def _h_validate(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        result = validate_request(s.inst, body)
        return 200, {"request_id": rid, "instance": s.name, **result}, {
            "instance": s.name}

    def _h_agent_plans(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        loop = self._agent_loop(s)
        limit = _int((query.get("limit") or [100])[0], 100, 1, 1000)
        rows = []
        for row in loop.store.list_plans(limit=limit):
            cur = loop.get_plan(row["plan_id"])
            if cur is not None:
                rows.append(cur)
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "plans": rows}, {"instance": s.name}

    def _h_agent_plan(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        loop = self._agent_loop(s)
        spec = body.get("spec") if isinstance(body.get("spec"), dict) else {
            k: body[k] for k in ("goal", "steps", "budget", "on_failure",
                                 "capabilities") if k in body}
        if not spec and body.get("question"):
            spec = {"goal": body["question"]}
        plan = loop.plan(spec, meta={
            "agent_id": body.get("agent_id"),
            "key_id": getattr(self, "key_id", None)})
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     **plan}, {"instance": s.name,
                               "plan_id": plan.get("plan_id")}

    def _h_agent_plan_get(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        plan = self._agent_loop(s).get_plan(params["plan_id"])
        if plan is None:
            raise _HttpError(404, "not_found", "unknown plan")
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "plan": plan}, {"instance": s.name,
                                     "plan_id": params["plan_id"]}

    def _h_agent_plan_edit(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        spec = body.get("spec") if isinstance(body.get("spec"), dict) else {
            k: body[k] for k in ("goal", "steps", "budget", "on_failure",
                                 "capabilities") if k in body}
        if not spec:
            raise _HttpError(400, "invalid_request",
                             "edit needs spec or goal/steps fields")
        plan = self._agent_loop(s).edit_plan(params["plan_id"], spec)
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     **plan}, {"instance": s.name,
                               "plan_id": plan.get("plan_id")}

    def _h_agent_plan_approve(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        approved = _body_bool(body.get("approve",
                                       body.get("approved", True)), True)
        by = str(body.get("by") or f"api:{getattr(self, 'key_id', None)}")
        plan = self._agent_loop(s).approve_plan(
            params["plan_id"], approved=approved, by=by)
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "plan": plan}, {"instance": s.name,
                                     "plan_id": params["plan_id"]}

    def _start_agent_run(self, s, rid, body, plan_id=None):
        self._require_mutable()
        loop = self._agent_loop(s)
        key = self._idem_key() or body.get("idempotency_key")
        spec = None
        if not plan_id:
            if body.get("plan_id"):
                plan_id = str(body["plan_id"])
            else:
                spec = body.get("spec") if isinstance(
                    body.get("spec"), dict) else {
                    k: body[k] for k in ("goal", "steps", "budget",
                                         "on_failure", "capabilities")
                    if k in body}
                if not spec and body.get("question"):
                    spec = {"goal": body["question"]}
        out = loop.start_run(
            plan_id=plan_id, spec=spec,
            agent_id=body.get("agent_id") or
            f"api:{getattr(self, 'key_id', None)}",
            session_id=body.get("session_id"),
            budget=body.get("budget"),
            capabilities=body.get("capabilities"),
            idempotency_key=key,
            wait=_body_bool(body.get("wait", False), False),
            meta={"key_id": getattr(self, "key_id", None),
                  "role": (self.headers.get("X-NeuralOS-Role")
                           or getattr(self, "role", None))})
        code = 200 if out.get("status") != "queued" or out.get("replayed") \
            else 202
        if _body_bool(body.get("wait", False), False):
            out = {"ok": True, "run_id": out["run_id"],
                   "plan_id": out.get("plan_id"),
                   "run_token": out.get("run_token"),
                   "capabilities": out.get("capabilities"),
                   "run": loop.get_run(out["run_id"])}
        return code, {"request_id": rid, "instance": s.name, **out}, {
            "instance": s.name, "plan_id": plan_id,
            "run_id": out.get("run_id")}

    def _h_agent_plan_run(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        return self._start_agent_run(s, rid, body,
                                     plan_id=params["plan_id"])

    def _h_agent_run_create(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        return self._start_agent_run(s, rid, body)

    def _h_agent_runs(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        limit = _int((query.get("limit") or [100])[0], 100, 1, 1000)
        rows = []
        for run in self._agent_loop(s).store.list_runs(limit=limit):
            run.pop("token_hash", None)
            rows.append(run)
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "runs": rows}, {"instance": s.name}

    def _h_agent_run_get(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        run = self._agent_loop(s).get_run(params["run_id"])
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "run": run}, {"instance": s.name,
                                   "run_id": params["run_id"]}

    def _h_agent_run_events(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        loop = self._agent_loop(s)
        after = _int((query.get("after") or [0])[0], 0, 0, 2 ** 31)
        fmt = str((query.get("format") or ["json"])[0]).lower()
        events = loop.events(params["run_id"], after=after)
        if fmt == "ndjson":
            body_text = "".join(json.dumps(e, ensure_ascii=False,
                                           default=str) + "\n"
                                for e in events)
            return 200, body_text, {
                "instance": s.name, "run_id": params["run_id"],
                "content_type": "application/x-ndjson"}
        if fmt == "sse":
            body_text = "".join(
                f"id: {e['id']}\nevent: {e['type']}\ndata: "
                f"{json.dumps(e, ensure_ascii=False, default=str)}\n\n"
                for e in events)
            return 200, body_text, {
                "instance": s.name, "run_id": params["run_id"],
                "content_type": "text/event-stream"}
        if fmt != "json":
            raise _HttpError(400, "invalid_request",
                             "format must be json, ndjson or sse")
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "run_id": params["run_id"],
                     "events": events}, {"instance": s.name,
                                         "run_id": params["run_id"]}

    def _h_agent_run_wait(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        timeout = _int((query.get("timeout_ms") or [5000])[0],
                       5000, 0, 60000)
        run = self._agent_loop(s).wait(params["run_id"], timeout_ms=timeout)
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "run": run}, {"instance": s.name,
                                   "run_id": params["run_id"]}

    def _run_token(self, body):
        return (self.headers.get("X-Run-Token")
                or (body.get("run_token") if isinstance(body, dict) else None))

    def _h_agent_run_cancel(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        run = self._agent_loop(s).cancel(params["run_id"],
                                         token=self._run_token(body))
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "run": run}, {"instance": s.name,
                                   "run_id": params["run_id"]}

    def _h_agent_run_resume(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        run = self._agent_loop(s).resume(
            params["run_id"], token=self._run_token(body),
            wait=_body_bool(body.get("wait", False), False))
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "run": run}, {"instance": s.name,
                                   "run_id": params["run_id"]}

    def _h_agent_approvals(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        status = (query.get("status") or [None])[0]
        rows = self._agent_loop(s).approvals(status=status)
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "approvals": rows}, {"instance": s.name}

    def _h_agent_approval_get(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        row = self._agent_loop(s).public_approval(params["token"])
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     "approval": row}, {"instance": s.name}

    def _h_agent_approval_decide(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        if "approve" in body:
            approved = _body_bool(body.get("approve"), None)
        elif "approved" in body:
            approved = _body_bool(body.get("approved"), None)
        else:
            approved = None
        if approved is None:
            raise _HttpError(400, "invalid_request",
                             "body needs boolean 'approve'")
        out = self._agent_loop(s).decide_approval(
            params["token"], approved,
            by=str(body.get("by") or f"api:{getattr(self, 'key_id', None)}"),
            note=str(body.get("note") or ""))
        return 200, {"request_id": rid, "ok": True, "instance": s.name,
                     **out}, {"instance": s.name}

    def _h_agent_tools(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        detail = (query.get("detail") or ["compact"])[0]
        if detail not in ("compact", "full"):
            raise _HttpError(400, "invalid_request",
                             "detail must be compact or full")
        raw = query.get("names") or query.get("tools")
        names = None
        if raw:
            names = []
            for item in raw:
                names.extend([x.strip() for x in str(item).split(",")
                              if x.strip()])
        out = tool_bundle(s.inst.router.metas, names=names, detail=detail)
        return 200, {"request_id": rid, "instance": s.name, **out}, {
            "instance": s.name}

    def _h_agent_trace(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        run_id = (query.get("run_id") or [None])[0]
        try:
            limit = int((query.get("limit") or ["200"])[0])
        except (TypeError, ValueError):
            raise _HttpError(400, "invalid_request", "limit must be an integer")
        out = export_trace(self._agent_loop(s), run_id=run_id, limit=limit)
        return 200, {"request_id": rid, "instance": s.name, **out}, {
            "instance": s.name}

    def _h_agent_explain(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        out = explain(self._agent_loop(s), params["ident"])
        return 200, {"request_id": rid, "instance": s.name, **out}, {
            "instance": s.name}

    def _h_request(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        rec = s.requests.get(params["request_id"])
        if rec is None:
            raise _HttpError(404, "not_found", "unknown request")
        return 200, {"ok": True, **rec["response"]}, {}

    def _h_request_env(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        rec = s.requests.get(params["request_id"])
        if rec is None:
            raise _HttpError(404, "not_found", "unknown request")
        return 200, {"ok": True, "request_id": params["request_id"],
                     "envelope": rec["envelope"]}, {}

    # -- plans ----------------------------------------------------------
    @staticmethod
    def _op(entry):
        return entry.get("op") or (
            "dry_run" if entry.get("dry_run")
            else "apply" if entry.get("applied")
            else "undo" if entry.get("undone") else None)

    def _plans_data(self, state):
        entries, error = _read_journal(state.path)
        if error:
            raise _HttpError(500, "internal", error)
        groups = collections.OrderedDict()
        for entry in entries:
            plan_id = entry.get("plan_id")
            if isinstance(plan_id, str):
                groups.setdefault(plan_id, []).append(entry)
        plans = []
        for plan_id, events in groups.items():
            st, identity = _plan_state(events, plan_id)
            if st is None:
                continue
            label = {"dry_run": "proposed", "applied": "applied",
                     "undone": "undone"}[st]

            def ts_of(op, reverse=False):
                seq = reversed(events) if reverse else events
                for entry in seq:
                    if self._op(entry) == op:
                        return entry.get("ts")
                return None

            plans.append({
                "plan_id": plan_id, "state": label,
                "action": identity.get("action") if identity else None,
                "target": identity.get("target") if identity else None,
                "reason": identity.get("reason") if identity else None,
                "operator": identity.get("operator") if identity else None,
                "created_ts": ts_of("dry_run"),
                "applied_ts": ts_of("apply", reverse=True),
                "undone_ts": ts_of("undo", reverse=True),
                "stub": bool(identity.get("stub")) if identity else False,
                "events": events,
            })
        plans.sort(key=lambda p: -(p["created_ts"] or 0))
        return plans

    def _plan_or_error(self, state, plan_id):
        plan = next((p for p in self._plans_data(state)
                     if p["plan_id"] == plan_id), None)
        if plan is None:
            raise _HttpError(404, "not_found", f"unknown plan: {plan_id}")
        if (plan["state"] == "proposed" and self.api.plan_ttl > 0
                and plan.get("created_ts")):
            if time.time() - plan["created_ts"] > self.api.plan_ttl:
                raise _HttpError(410, "gone", "plan expired")
        return plan

    def _h_plans(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        plans = self._plans_data(s)
        status = (query.get("status") or [None])[0]
        if status:
            plans = [p for p in plans if p["state"] == status]
        # Plans are named actions, not probes: the old `?probe=` filter could
        # never match any plan.
        action = (query.get("action") or [None])[0]
        if action:
            plans = [p for p in plans if p.get("action") == action]
        since = (query.get("since") or [None])[0]
        if since:
            try:
                cutoff = float(since)
                plans = [p for p in plans
                         if (p.get("created_ts") or 0) >= cutoff]
            except (TypeError, ValueError):
                raise _HttpError(400, "invalid_request", "invalid since")
        limit = _int((query.get("limit") or ["100"])[0], 100, 1, 1000)
        offset = _int((query.get("cursor") or ["0"])[0], 0, 0, 10_000_000)
        page = plans[offset:offset + limit]
        nxt = str(offset + limit) if offset + limit < len(plans) else None
        return 200, {"ok": True, "plans": page, "next_cursor": nxt}, {}

    def _h_plan(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        plan = self._plan_or_error(s, params["plan_id"])
        return 200, {"ok": True, "plan": plan}, {}

    def _h_events(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        plan = self._plan_or_error(s, params["plan_id"])
        return 200, {"ok": True, "plan_id": plan["plan_id"],
                     "events": plan["events"]}, {}

    def _h_plan_diff(self, params, body, query, rid):
        from . import writes
        s = self.api.state(params["instance"])
        try:
            out = writes.plan_diff(s.path, params["plan_id"])
        except writes.WriteRefused as exc:
            raise _HttpError(404, "not_found", str(exc))
        return 200, {"ok": True, **out}, {"instance": s.name,
                                            "plan_id": params["plan_id"]}

    def _h_exceptions(self, params, body, query, rid):
        from . import writes
        s = self.api.state(params["instance"])
        return 200, {"ok": True,
                     "exceptions": writes.open_exceptions(s.path)}, {
                         "instance": s.name}

    def _h_exception_ack(self, params, body, query, rid):
        from . import writes
        self._require_mutable()
        s = self.api.state(params["instance"])
        by = body.get("by") or f"api:{getattr(self, 'key_id', None)}"
        note = body.get("note") or ""
        row = writes.ack_exception(s.path, params["plan_id"], by=str(by),
                                    note=str(note))
        return 200, {"ok": True, "ack": row}, {"instance": s.name,
                                                  "plan_id": params["plan_id"]}

    def _h_metrics_global(self, params, body, query, rid):
        from . import metrics
        return 200, metrics.get().render(), {
            "content_type": "text/plain; version=0.0.4"}

    def _require_mutable(self):
        if self.api.read_only:
            raise _HttpError(403, "forbidden",
                             "read-only mode refuses mutations")

    def _idem_key(self):
        key = self.headers.get("Idempotency-Key")
        if key and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
            return key
        return None

    def _idem_replay(self, state, key):
        if not key:
            return None
        if key in state.idem:
            status, body = state.idem[key]
            return status, {**body, "replayed": True}
        hit = state.loop_store.idem_get(f"api:{state.name}:{key}")
        if hit:
            status, body = hit.get("status"), hit.get("body") or {}
            return status, {**body, "replayed": True}
        return None

    def _idem_store(self, state, key, status, body):
        if not key:
            return
        state.idem[key] = (status, body)
        try:
            state.loop_store.idem_put(f"api:{state.name}:{key}",
                                      {"status": status, "body": body})
        except Exception:                                  # noqa: BLE001
            pass
        while len(state.idem) > 500:
            state.idem.popitem(last=False)

    def _h_apply(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        plan_id = params["plan_id"]
        reason = body.get("reason") or ""
        if not isinstance(reason, str):
            raise _HttpError(400, "invalid_request", "reason must be a string")
        dry_run = _body_bool(body.get("dry_run", False))
        if not dry_run:
            # A dry-run is a read; only the transition is a mutation.
            self._require_mutable()
        key = self._idem_key()
        if key:
            key = f"apply:{plan_id}:{key}"
        with s.lock:
            replay = self._idem_replay(s, key)
            if replay is not None:
                return replay[0], replay[1], {"instance": s.name,
                                              "plan_id": plan_id}
            plan = self._plan_or_error(s, plan_id)
            if plan["state"] != "proposed":
                raise _HttpError(409, "conflict",
                                 f"plan is {plan['state']}; apply requires a "
                                 f"proposed plan")
            if dry_run:
                out = {"ok": True, "plan_id": plan_id, "state": "proposed",
                       "dry_run": True, "would_apply": True}
                return 200, out, {"instance": s.name, "plan_id": plan_id}
            try:
                report = actuate(
                    plan["action"], plan["target"],
                    reason or plan.get("reason") or "operator approved",
                    f"api:{getattr(self, 'key_id', None) or 'unknown'}",
                    s.path, apply_plan=plan_id, side_effect=None, stub=True)
            except SystemExit as exc:
                message = str(exc)
                code = (404 if "no dry-run" in message
                        else 409)
                raise _HttpError(code, "not_found" if code == 404
                                 else "conflict", message)
            out = {"ok": True, "plan_id": plan_id, "state": "applied",
                   "stub": True, "report": report}
            self._idem_store(s, key, 200, out)
            return 200, out, {"instance": s.name, "plan_id": plan_id}

    def _h_undo(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        plan_id = params["plan_id"]
        reason = body.get("reason") or ""
        if not isinstance(reason, str):
            raise _HttpError(400, "invalid_request", "reason must be a string")
        dry_run = _body_bool(body.get("dry_run", False))
        if not dry_run:
            self._require_mutable()
        key = self._idem_key()
        if key:
            key = f"undo:{plan_id}:{key}"
        with s.lock:
            replay = self._idem_replay(s, key)
            if replay is not None:
                return replay[0], replay[1], {"instance": s.name,
                                              "plan_id": plan_id}
            plan = self._plan_or_error(s, plan_id)
            if plan["state"] != "applied":
                raise _HttpError(409, "conflict",
                                 f"plan is {plan['state']}; undo requires an "
                                 f"applied plan")
            if dry_run:
                out = {"ok": True, "plan_id": plan_id, "state": "applied",
                       "dry_run": True, "would_undo": True}
                return 200, out, {"instance": s.name, "plan_id": plan_id}
            try:
                report = actuate(
                    plan["action"], plan["target"],
                    reason or "rollback",
                    f"api:{getattr(self, 'key_id', None) or 'unknown'}",
                    s.path, undo_plan_id=plan_id, side_effect=None, stub=True)
            except SystemExit as exc:
                raise _HttpError(409, "conflict", str(exc))
            out = {"ok": True, "plan_id": plan_id, "state": "undone",
                   "stub": True, "report": report}
            self._idem_store(s, key, 200, out)
            return 200, out, {"instance": s.name, "plan_id": plan_id}

    # -- audit ----------------------------------------------------------
    def _read_audit_rows(self, state):
        rows = []
        try:
            with open(state.audit_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            return []
        return rows

    def _h_audit(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        rows = self._read_audit_rows(s)
        outcome = (query.get("outcome") or [None])[0]
        if outcome:
            rows = [r for r in rows if r.get("outcome") == outcome]
        since = (query.get("since") or [None])[0]
        if since:
            try:
                cutoff = float(since)
                rows = [r for r in rows if (r.get("ts") or 0) >= cutoff]
            except (TypeError, ValueError):
                raise _HttpError(400, "invalid_request", "invalid since")
        limit = _int((query.get("limit") or ["100"])[0], 100, 1, 1000)
        offset = _int((query.get("cursor") or ["0"])[0], 0, 0, 10_000_000)
        page = rows[offset:offset + limit]
        nxt = str(offset + limit) if offset + limit < len(rows) else None
        return 200, {"ok": True, "rows": page, "next_cursor": nxt}, {}

    def _h_audit_event(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        row = next((r for r in self._read_audit_rows(s)
                    if r.get("event_id") == params["event_id"]), None)
        if row is None:
            raise _HttpError(404, "not_found", "unknown audit event")
        return 200, {"ok": True, "row": row}, {}

    def _h_audit_verify(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        rows = self._read_audit_rows(s)
        prev = "00"
        for index, row in enumerate(rows):
            stored = row.get("hash")
            body_row = {k: v for k, v in row.items() if k != "hash"}
            canonical = json.dumps(body_row, sort_keys=True,
                                   separators=(",", ":")).encode()
            expected = hashlib.sha256(prev.encode() + canonical).hexdigest()
            if row.get("prev") != prev or stored != expected:
                return 200, {"ok": False, "chained": True,
                             "rows": len(rows), "broken_at": index}, {}
            prev = stored or "00"
        return 200, {"ok": True, "chained": True, "rows": len(rows)}, {}

    def _h_refusals(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        rows = []
        try:
            with open(router.audit_file, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if row.get("mode") == "refused" or row.get("refusal_reason"):
                        rows.append({
                            "ts": row.get("ts"),
                            "probe": row.get("probe"),
                            "refusal_reason": row.get("refusal_reason"),
                            "mode": row.get("mode"),
                            "question_sha256": hashlib.sha256(
                                str(row.get("question") or "").encode()
                            ).hexdigest() if row.get("question") else None,
                            "scores": row.get("scores") or [],
                        })
        except OSError:
            rows = []
        reason = (query.get("reason") or [None])[0]
        if reason:
            rows = [r for r in rows if r.get("refusal_reason") == reason]
        limit = _int((query.get("limit") or ["100"])[0], 100, 1, 1000)
        return 200, {"ok": True, "refusals": rows[-limit:]}, {}

    # -- admin ----------------------------------------------------------
    def _reload_state(self, s):
        lock = getattr(s, "lock", None)
        if lock is not None:
            with lock:
                inst = _reload_instance(s.inst, s.path, s.confirm)
                s.inst = inst
                if getattr(s, "extender", None) is not None:
                    s.extender.instance = inst
        else:
            inst = _reload_instance(s.inst, s.path, s.confirm)
            s.inst = inst
            if getattr(s, "extender", None) is not None:
                s.extender.instance = inst
        return inst

    def _h_reload(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        self._reload_state(s)
        return 200, {"ok": True, "instance": s.name,
                     "menu_version": s.inst.router.menu_version}, {
            "instance": s.name}

    # -- plugin management (REST, Enterprise) ---------------------------
    @staticmethod
    def _plugin_entry_from_config(s, name):
        from .plugins.loader import plugin_config
        cfg = plugin_config(s.path)
        for idx, raw in enumerate(cfg.get("plugins") or []):
            entry = {"path": raw} if isinstance(raw, str) else dict(raw)
            path = entry.get("path") or ""
            ename = entry.get("name") or (
                os.path.basename(str(path).rstrip("/")) if path else None)
            if ename == name or entry.get("name") == name:
                return cfg, idx, entry
        return cfg, None, None

    @staticmethod
    def _save_plugin_config(s, cfg):
        path = os.path.join(s.path, "plugins.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)

    def _apply_plugin_config(self, s, cfg):
        """Persist plugins.json and reload; roll back atomically on failure."""
        path = os.path.join(s.path, "plugins.json")
        old_bytes = None
        existed = os.path.exists(path)
        if existed:
            try:
                with open(path, "rb") as fh:
                    old_bytes = fh.read()
            except OSError as exc:
                raise _HttpError(500, "internal",
                                 "cannot read plugin config") from exc
        self._save_plugin_config(s, cfg)
        try:
            self._reload_state(s)
        except Exception:                                  # noqa: BLE001
            LOG.warning("plugin config reload failed for %s; rolling back",
                        s.name, exc_info=True)
            try:
                if existed and old_bytes is not None:
                    tmp = path + ".rollback.tmp"
                    with open(tmp, "wb") as fh:
                        fh.write(old_bytes)
                    os.replace(tmp, path)
                elif not existed and os.path.exists(path):
                    os.unlink(path)
            except OSError:
                LOG.exception("could not restore plugins.json for %s", s.name)
            try:
                self._reload_state(s)
            except Exception:                              # noqa: BLE001
                LOG.exception("could not reload previous plugin config for %s",
                              s.name)
            raise _HttpError(
                400, "invalid_request",
                "plugin configuration failed to load; previous configuration "
                "restored")

    @staticmethod
    def _plugin_row(s, name, entry=None, manifest=None, record=None):
        from .plugins.loader import plugin_config
        from .plugins.manifest import load_manifest, tree_digest, PluginError
        cfg = plugin_config(s.path)
        if entry is None:
            for raw in cfg.get("plugins") or []:
                e = {"path": raw} if isinstance(raw, str) else dict(raw)
                p = e.get("path") or ""
                ename = e.get("name") or (os.path.basename(
                    str(p).rstrip("/")) if p else None)
                if ename == name or e.get("name") == name:
                    entry = e
                    break
        entry = entry or {}
        bundle = getattr(s.inst, "plugins", None)
        registry = getattr(getattr(s.inst, "router", None),
                           "plugin_registry", None) or getattr(
                               bundle, "registry", None)
        if record is None and registry is not None:
            record = registry.records.get(name)
        if manifest is None and record is not None:
            manifest = record.manifest
        path = entry.get("path") or (manifest.path if manifest else None)
        if manifest is None and path:
            try:
                manifest = load_manifest(path)
            except PluginError:
                manifest = None
        process_health = {"ok": bool(record is not None)}
        if bundle is not None:
            for proc in getattr(bundle, "process_plugins", []) or []:
                if getattr(getattr(proc, "manifest", None), "name", None) == name:
                    try:
                        process_health = proc.health()
                    except Exception as exc:               # noqa: BLE001
                        process_health = {"ok": False, "error": str(exc)}
                    break
        kinds_declared = list(getattr(manifest, "kinds", []) or [])
        kinds_registered = record.kinds_registered() if record else []
        caps = {}
        if record is not None:
            if record.probes:
                caps["probes"] = [p._probe.name for p in record.probes]
            if record.providers:
                caps["providers"] = sorted(record.providers)
            if record.sources:
                caps["sources"] = sorted(record.sources)
            if record.backends:
                caps["backends"] = sorted(record.backends)
            for attr in ("transformers", "validators", "retrievers",
                         "exporters", "policy_engines", "tenant_resolvers"):
                if getattr(record, attr, None):
                    caps[attr] = [n for n, _o in getattr(record, attr)]
            for attr in ("auth_providers", "secret_providers", "cache_stores",
                         "state_stores", "notifiers", "approval_channels",
                         "adapters"):
                if getattr(record, attr, None):
                    caps[attr] = sorted(getattr(record, attr))
            if record.middlewares:
                caps["middlewares"] = [m.get("name") for m in
                                       record.middlewares]
            if record.widgets:
                caps["widgets"] = [w.get("name") for w in record.widgets]
        digest = record.digest if record is not None else None
        if digest is None and path:
            try:
                digest = tree_digest(path)
            except Exception:                              # noqa: BLE001
                digest = None
        return {
            "name": name,
            "version": getattr(manifest, "version", None),
            "path": path,
            "loaded": record is not None,
            "enabled": bool(entry.get("enabled", True)),
            "quarantined": bool(entry.get("quarantined")),
            "plugin_api": getattr(manifest, "plugin_api", None),
            "runtime": getattr(manifest, "runtime", None),
            "sandbox": getattr(manifest, "sandbox", None),
            "kinds_declared": kinds_declared,
            "kinds_registered": kinds_registered,
            "permissions": dict(getattr(manifest, "permissions", {}) or {}),
            "depends_on": list(getattr(manifest, "depends_on", []) or []),
            "signature": getattr(manifest, "signature", None),
            "digest": digest,
            "capabilities": caps,
            "health": process_health,
            "config_schema": dict(getattr(manifest, "config_schema", {}) or {}),
        }

    def _plugin_rows(self, s):
        from .plugins.loader import plugin_config
        from .plugins.manifest import PluginError, load_manifest
        rows = []
        seen = set()
        cfg = plugin_config(s.path)
        for raw in cfg.get("plugins") or []:
            entry = {"path": raw} if isinstance(raw, str) else dict(raw)
            path = entry.get("path") or ""
            name = entry.get("name") or (os.path.basename(
                str(path).rstrip("/")) if path else None)
            manifest = None
            if path:
                try:
                    manifest = load_manifest(path)
                    name = manifest.name
                except PluginError:
                    manifest = None
            if not name:
                continue
            seen.add(name)
            row = self._plugin_row(s, name, entry=entry, manifest=manifest)
            row["source"] = "plugins.json"
            rows.append(row)
        bundle = getattr(s.inst, "plugins", None)
        registry = getattr(bundle, "registry", None)
        if registry is not None:
            for name, record in registry.records.items():
                if name in seen:
                    continue
                row = self._plugin_row(s, name, entry={}, record=record)
                row["source"] = "runtime"
                rows.append(row)
        return rows

    def _h_plugins(self, params, body, query, rid):
        out = []
        for s in self.api.states.values():
            for row in self._plugin_rows(s):
                item = dict(row)
                item["instance"] = s.name
                out.append(item)
        return 200, {"ok": True, "plugins": out, "count": len(out)}, {}

    def _h_instance_plugins(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        rows = self._plugin_rows(s)
        kind = (query.get("kind") or [None])[0]
        if kind:
            rows = [r for r in rows if kind in (r.get("kinds_declared") or [])]
        enabled = (query.get("enabled") or [None])[0]
        if enabled is not None:
            want = str(enabled).lower() in ("1", "true", "yes", "on")
            rows = [r for r in rows if bool(r.get("enabled")) is want]
        return 200, {"ok": True, "instance": s.name, "plugins": rows,
                     "count": len(rows)}, {}

    def _h_instance_plugin(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        name = params["plugin"]
        for row in self._plugin_rows(s):
            if row["name"] == name:
                return 200, {"ok": True, "instance": s.name,
                             "plugin": row}, {}
        raise _HttpError(404, "not_found", f"unknown plugin: {name}")

    def _h_instance_plugin_health(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        name = params["plugin"]
        for row in self._plugin_rows(s):
            if row["name"] == name:
                return 200, {"ok": True, "instance": s.name, "name": name,
                             "loaded": row["loaded"],
                             "enabled": row["enabled"],
                             "quarantined": row["quarantined"],
                             "health": row["health"]}, {}
        raise _HttpError(404, "not_found", f"unknown plugin: {name}")

    def _h_instance_plugin_reload(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        name = params["plugin"]
        if not any(r["name"] == name for r in self._plugin_rows(s)):
            raise _HttpError(404, "not_found", f"unknown plugin: {name}")
        self._reload_state(s)
        row = next((r for r in self._plugin_rows(s) if r["name"] == name),
                   None)
        return 200, {"ok": True, "instance": s.name, "reloaded": name,
                     "plugin": row}, {"instance": s.name}

    def _h_instance_plugin_patch(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        name = params["plugin"]
        allowed_keys = {"enabled", "quarantined", "config"}
        bad = set(body) - allowed_keys
        if bad:
            raise _HttpError(400, "invalid_request",
                             "unsupported plugin fields: " +
                             ", ".join(sorted(bad)))
        cfg, idx, entry = self._plugin_entry_from_config(s, name)
        row = next((r for r in self._plugin_rows(s) if r["name"] == name),
                   None)
        if idx is None and row is None:
            raise _HttpError(404, "not_found", f"unknown plugin: {name}")
        if idx is None:
            # runtime-only plugin: persist an entry so the update survives reload
            path = row.get("path") if row else None
            if not path:
                raise _HttpError(409, "conflict",
                                 "plugin has no path to persist")
            entry = {"name": name, "path": path, "enabled": True,
                     "config": {}}
            cfg.setdefault("plugins", []).append(entry)
        else:
            entry = dict(entry)
            cfg["plugins"][idx] = entry
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise _HttpError(400, "invalid_request",
                                 "enabled must be a boolean")
            entry["enabled"] = body["enabled"]
        if "quarantined" in body:
            if not isinstance(body["quarantined"], bool):
                raise _HttpError(400, "invalid_request",
                                 "quarantined must be a boolean")
            entry["quarantined"] = body["quarantined"]
        if "config" in body:
            if not isinstance(body["config"], dict):
                raise _HttpError(400, "invalid_request",
                                 "config must be an object")
            from .plugins.config import validate_config
            from .plugins.manifest import load_manifest, PluginError
            manifest = None
            try:
                record = getattr(getattr(s.inst, "plugins", None), "registry",
                                 None)
                record = record.records.get(name) if record else None
                manifest = (record.manifest if record is not None
                            else load_manifest(entry.get("path")))
            except PluginError as exc:
                raise _HttpError(400, "invalid_request", str(exc))
            new_cfg = {**(entry.get("config") or {}), **body["config"]}
            errors = validate_config(new_cfg, manifest.config_schema, name)
            if errors:
                raise _HttpError(400, "invalid_request", "; ".join(errors))
            entry["config"] = new_cfg
        self._apply_plugin_config(s, cfg)
        new_row = next((r for r in self._plugin_rows(s)
                        if r["name"] == name), None)
        return 200, {"ok": True, "instance": s.name, "plugin": new_row}, {
            "instance": s.name}

    def _h_instance_plugin_delete(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        name = params["plugin"]
        cfg, idx, entry = self._plugin_entry_from_config(s, name)
        if idx is None:
            raise _HttpError(404, "not_found", f"unknown plugin: {name}")
        entry = dict(entry)
        entry["enabled"] = False
        cfg["plugins"][idx] = entry
        self._apply_plugin_config(s, cfg)
        row = next((r for r in self._plugin_rows(s) if r["name"] == name),
                   None)
        return 200, {"ok": True, "instance": s.name, "disabled": name,
                     "plugin": row}, {"instance": s.name}

    def _h_sbom(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        from .plugins.sbom import build_sbom
        return 200, {"ok": True, "instance": s.name,
                     "sbom": build_sbom(s.path, s.name)}, {}

    def _h_compliance(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        from .compliance import compliance_report
        router = getattr(s.inst, "router", s.inst)
        return 200, compliance_report(s.path, router=router), {}

    def _h_legal_hold(self, params, body, query, rid):
        self._require_mutable()
        s = self.api.state(params["instance"])
        if "enabled" not in body or not isinstance(body["enabled"], bool):
            raise _HttpError(400, "invalid_request",
                             "enabled must be a boolean")
        reason = body.get("reason")
        by = body.get("by")
        if reason is not None and (not isinstance(reason, str)
                                   or len(reason) > 1000):
            raise _HttpError(400, "invalid_request",
                             "reason must be a string of at most 1000 chars")
        if by is not None and (not isinstance(by, str) or len(by) > 200):
            raise _HttpError(400, "invalid_request",
                             "by must be a string of at most 200 chars")
        from .compliance import set_legal_hold
        marker = set_legal_hold(
            s.path, body["enabled"], reason=reason, by=by)
        return 200, {"ok": True, "instance": s.name,
                     "legal_hold": marker}, {"instance": s.name}

    def _h_metrics(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        plans = len(self._plans_data(s))
        refusals = sum(1 for r in self._read_audit_rows(s)
                       if r.get("outcome") == "refused")
        lines = [
            f'neuralosd_probes{{instance="{s.name}"}} {len(router.metas)}',
            f'neuralosd_plans{{instance="{s.name}"}} {plans}',
            f'neuralosd_refusals{{instance="{s.name}"}} {refusals}',
            f'neuralosd_audit_rows{{instance="{s.name}"}} '
            f'{self._count_lines(s.audit_path)}',
            f'neuralosd_uptime_seconds {int(time.time() - self.api.started)}',
        ]
        return 200, "\n".join(lines) + "\n", {
            "content_type": "text/plain; version=0.0.4"}

    # -- maintenance allowlist (typed; never a shell) --------------------
    def _h_lint(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        top = _int((query.get("top") or ["8"])[0], 8, 1, 50)
        return 200, {"ok": True, "lint": s.inst.lint(top=top)}, {}

    def _h_gaps(self, params, body, query, rid):
        from . import loop
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        limit = _int((query.get("limit") or ["2000"])[0], 2000, 1, 10000)
        rows = []
        try:
            with open(router.audit_file, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            rows = []
        gaps, seen = [], set()
        for row in rows[-limit:]:
            question = row.get("question") or ""
            key = question.lower()
            if not key or key in seen:
                continue
            reason = row.get("refusal_reason")
            refused = (row.get("results") in (None, [], {})
                       and (reason or row.get("error")))
            discarded = row.get("discarded") or {}
            fuzzy = bool(discarded.get("terms") or discarded.get("filters"))
            if refused:
                seen.add(key)
                gaps.append({"question": question,
                             "probe": row.get("probe"),
                             "reason": reason or "refused"})
            elif fuzzy:
                seen.add(key)
                gaps.append({"question": question,
                             "probe": row.get("probe"),
                             "reason": "partial_answer",
                             "discarded": discarded})
        return 200, {"ok": True, "count": len(gaps), "gaps": gaps,
                     "clusters": loop.cluster_gaps(gaps)}, {}

    def _h_golden_run(self, params, body, query, rid):
        from .instance import selftest_ledger
        self._require_mutable()
        s = self.api.state(params["instance"])
        path = os.path.join(s.path, "golden.json")
        try:
            with open(path, encoding="utf-8") as fh:
                bank = json.load(fh)
        except (OSError, ValueError) as exc:
            raise _HttpError(400, "invalid_request",
                             f"no readable golden.json: {exc}")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), selftest_ledger(s.inst):
            summary = s.inst.golden_run(bank)
        return 200, {"ok": True, "summary": summary}, {"instance": s.name}

    def _h_shadow(self, params, body, query, rid):
        from . import loop
        s = self.api.state(params["instance"])
        return 200, {"ok": True, "shadow": loop.shadow_report(s.path)}, {}

    def _h_shadow_eval(self, params, body, query, rid):
        from . import loop
        # evaluate appends to the agreement log and rewrites derived.json
        self._require_mutable()
        s = self.api.state(params["instance"])
        try:
            result = loop.shadow_evaluate(s.path, params["name"])
        except SystemExit as exc:
            raise _HttpError(404, "not_found", str(exc))
        return 200, {"ok": True, "result": result}, {}

    def _h_shadow_promote(self, params, body, query, rid):
        from . import loop
        self._require_mutable()
        s = self.api.state(params["instance"])
        promoted = loop.shadow_promote(
            s.path, params["name"],
            min_agreement=_num(body.get("min_agreement"), 0.9, 0.0, 1.0),
            min_runs=_int(body.get("min_runs"), 3, 1, 1000),
            max_age_days=_num(body.get("max_age_days"), 14.0, 0.0, 36500.0))
        return 200, {"ok": True, "promoted": bool(promoted),
                     "name": params["name"]}, {}

    def _h_mothball(self, params, body, query, rid):
        from . import loop
        apply = _body_bool(body.get("apply", False))
        if apply:
            self._require_mutable()
        s = self.api.state(params["instance"])
        report = loop.mothball(
            s.path,
            age_days=_num(body.get("age_days"), 180.0, 0.0, 36500.0),
            apply=apply)
        return 200, {"ok": True, "mothball": report}, {}

    def _h_synonyms(self, params, body, query, rid):
        from . import loop
        # propose_synonyms writes synonym_proposals.json and reimports the
        # instance module; it is a mutation despite being a GET.
        self._require_mutable()
        s = self.api.state(params["instance"])
        router = getattr(s.inst, "router", s.inst)
        blob = loop.propose_synonyms(s.path, audit_path=router.audit_file)
        return 200, {"ok": True, "proposals": blob.get("proposals", []),
                     "count": len(blob.get("proposals", []))}, {}

    def _h_synonyms_apply(self, params, body, query, rid):
        from . import loop
        self._require_mutable()
        s = self.api.state(params["instance"])
        path = os.path.join(s.path, "synonym_proposals.json")
        tmp_path = None
        if isinstance(body.get("proposals"), list):
            fd, tmp_path = tempfile.mkstemp(dir=s.path,
                                            prefix=".synonym_api.",
                                            suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"instance": s.path, "proposals":
                           body["proposals"]}, fh)
            path = tmp_path
        try:
            summary = loop.apply_synonyms(s.path, path)
        except (OSError, ValueError) as exc:
            raise _HttpError(400, "invalid_request", str(exc))
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return 200, {"ok": True, **summary}, {}

    def _h_calibrate(self, params, body, query, rid):
        from ._cmd import calibrate
        self._require_mutable()
        s = self.api.state(params["instance"])
        ns = types.SimpleNamespace(
            instance_dir=s.path,
            golden=os.path.join(s.path, "golden.json"),
            traps=os.path.join(s.path, "traps.json"),
            allow_no_traps=_body_bool(body.get("allow_no_traps", False)),
            base=None)
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = calibrate.run(ns)
        except SystemExit as exc:
            raise _HttpError(400, "invalid_request", str(exc))
        if rc:
            raise _HttpError(
                409, "conflict",
                "calibration refused: " + (out.getvalue().strip()[-500:]
                                           or "banks conflict"))
        self._reload_state(s)
        return 200, {"ok": True, "output": out.getvalue()[-4000:]}, {
            "instance": s.name}

    def _h_catalog(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        path = os.path.join(s.path, "CATALOG.md")
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            lines = [f"# {s.name}", ""]
            for meta in s.inst.router.metas:
                lines.append(f"- **{meta.name}** — {meta.description}")
                if meta.triggers:
                    lines.append(f"  - e.g. {meta.triggers[0]!r}")
            text = "\n".join(lines) + "\n"
        return 200, {"ok": True, "catalog": text}, {}

    def _h_openapi_probe(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        return 200, {"ok": True, "openapi": s.inst.openapi()}, {"no_request_id": True}

    def _h_slo(self, params, body, query, rid):
        from . import loop
        s = self.api.state(params["instance"])
        stats = loop.refusal_rate(
            s.path,
            window_hours=_int((query.get("window_hours") or ["24"])[0],
                              24, 1, 24 * 365),
            max_refusal_rate=_num(
                (query.get("max_refusal_rate") or ["0.4"])[0], 0.4, 0.0, 1.0),
            min_asks=_int((query.get("min_asks") or ["10"])[0], 10, 0, 10**6))
        return 200, {"ok": True, "slo": stats}, {}

    def _h_snapshots(self, params, body, query, rid):
        s = self.api.state(params["instance"])
        directory = os.path.join(s.path, "snapshots")
        out = []
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(directory, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    blob = json.load(fh)
            except (OSError, ValueError):
                continue
            out.append({"label": blob.get("label"),
                        "file": name, "ts": blob.get("ts"),
                        "hash": blob.get("hash")})
        return 200, {"ok": True, "snapshots": out}, {}

    def _h_snapshot(self, params, body, query, rid):
        from . import loop
        self._require_mutable()
        s = self.api.state(params["instance"])
        label = body.get("label")
        if not isinstance(label, str) or not label.strip():
            raise _HttpError(400, "invalid_request", "label is required")
        try:
            report = loop.pin_snapshot(s.path, label.strip())
        except SystemExit as exc:
            raise _HttpError(400, "invalid_request", str(exc))
        return 200, {"ok": True, **report}, {}

    def _h_backends(self, params, body, query, rid):
        backends = []
        for name in ("boxlite", "microsandbox"):
            try:
                mod = __import__(name)
                backends.append({"name": name, "available": True,
                                 "version": getattr(mod, "__version__", None)})
            except Exception:
                backends.append({"name": name, "available": False,
                                 "version": None})
        return 200, {"ok": True, "backends": backends}, {}

    def _h_doors(self, params, body, query, rid):
        path = os.path.join(os.path.expanduser("~/.neuralosd"), "doors.json")
        try:
            with open(path, encoding="utf-8") as fh:
                doors = json.load(fh)
        except (OSError, ValueError):
            doors = {}
        return 200, {"ok": True, "doors": doors}, {}

    def _mesh(self, body):
        if not self.api.allow_mesh:
            raise _HttpError(403, "forbidden",
                             "mesh endpoints are disabled; start with "
                             "--allow-mesh")
        transport = self.api.mesh_transport or _mesh_transport(
            body.get("gateway"))
        return transport

    def _h_mesh_discover(self, params, body, query, rid):
        from .synapse import discover_peers
        s = self.api.state(params["instance"])
        transport = self._mesh(body)
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            raise _HttpError(400, "invalid_request", "question is required")
        peers = self._call(lambda: discover_peers(
            transport, question, s.name,
            limit=_int(body.get("limit"), 5, 1, 20),
            preflight=_body_bool(body.get("preflight", False))),
            float(self.api.timeout))
        return 200, {"ok": True, "peers": peers}, {}

    def _h_mesh_preflight(self, params, body, query, rid):
        from .synapse import MeshAgent
        s = self.api.state(params["instance"])
        transport = self._mesh(body)
        question = body.get("question")
        if not isinstance(question, str) or not question.strip():
            raise _HttpError(400, "invalid_request", "question is required")
        agent = MeshAgent(instance_name=s.name, router=s.inst.router,
                          transport=transport)
        report = self._call(lambda: agent.preflight(question),
                            float(self.api.timeout))
        return 200, {"ok": True, "preflight": report}, {}

    def _h_mesh_delegate(self, params, body, query, rid):
        from .synapse import delegate_to_peer, discover_peers
        s = self.api.state(params["instance"])
        transport = self._mesh(body)
        peer_id = body.get("peer")
        question = body.get("question")
        if not peer_id or not isinstance(question, str) or not question.strip():
            raise _HttpError(400, "invalid_request",
                             "peer and question are required")
        peers = self._call(lambda: discover_peers(transport, question, s.name),
                           float(self.api.timeout))
        peer = next((p for p in peers if p.get("agent_id") == peer_id), None)
        if peer is None:
            raise _HttpError(404, "not_found",
                             f"peer not found or does not match: {peer_id}")
        result = self._call(lambda: delegate_to_peer(
            transport, peer, question,
            trust=body.get("trust") or "known"), float(self.api.timeout))
        if result is None:
            raise _HttpError(500, "internal", "delegation returned no result")
        return 200, {"ok": True, "delegation": result}, {}

class UnixHandler(Handler):
    def address_string(self):
        return "unix"


class UnixServer(_Server):
    """The same API over a Unix domain socket (AF_UNIX).

    Used for in-process / same-host embeds that do not want TCP.
    Construction raises on platforms without AF_UNIX (Windows): the
    class itself must stay importable there, or every import of this
    module fails.
    """
    # getattr, not socket.AF_UNIX: a missing attribute at class-body time
    # is an ImportError of the whole module, not a skipped feature.
    address_family = getattr(socket, "AF_UNIX", socket.AF_INET)

    def __init__(self, address, handler, api, ssl_context=None):
        if not hasattr(socket, "AF_UNIX"):
            raise RuntimeError(
                "Unix domain sockets are not available on this platform")
        super().__init__(address, handler, api, ssl_context=ssl_context)

    def server_bind(self):
        path = self.server_address
        if os.path.exists(path):
            os.unlink(path)
        super().server_bind()

    def server_close(self):
        super().server_close()
        try:
            os.unlink(self.server_address)
        except OSError:
            pass




def _mesh_transport(gateway=None):
    from .synapse import SynapseHTTP
    gw = gateway or os.environ.get("REACTORPRO_GATEWAY_URL",
                                   "http://127.0.0.1:3000")
    return SynapseHTTP(gateway=gw)


def _docs_html():
    rows = "".join(
        f"<tr><td><code>{method}</code></td><td><code>{path}</code></td>"
        f"<td>{tag}</td><td>{summary}</td></tr>"
        for method, path, tag, summary in ROUTES)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>neuralOSd HTTP API</title>
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:2rem;
max-width:1100px;color:#1f2328}}
h1{{margin-bottom:.2rem}} .sub{{color:#57606a;margin-top:0}}
table{{border-collapse:collapse;width:100%;margin-top:1.5rem}}
th,td{{text-align:left;padding:.5rem .6rem;border-bottom:1px solid #d0d7de;
vertical-align:top}} th{{background:#f6f8fa}}
code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9em}}
.badge{{display:inline-block;padding:.1rem .45rem;border-radius:6px;
background:#ddf4ff;color:#0969da;font-size:.8rem}}
</style></head><body>
<h1>neuralOSd HTTP API</h1>
<p class="sub">Version {__version__} · OpenAPI 3.1 ·
<span class="badge">authenticated</span> ·
<a href="/openapi.json">/openapi.json</a></p>
<p>Every answer comes from an allowlisted probe. A refusal is returned with
its reason, never translated into a guess. The model routes; it never applies
an action. Mutating plan endpoints are refused in <code>--read-only</code>
mode.</p>
<table><thead><tr><th>Method</th><th>Path</th><th>Tag</th>
<th>Purpose</th></tr></thead><tbody>{rows}</tbody></table>
<p class="sub">Authentication: <code>Authorization: Bearer &lt;key&gt;</code>
or <code>X-API-Key: &lt;key&gt;</code>. /healthz, /openapi.json and /docs are
open.</p>
</body></html>"""


def serve_api(instance_dirs, host="127.0.0.1", port=9998, api_keys=None,
              api_key_file=None, read_only=False, tls_cert=None, tls_key=None,
              timeout=300, max_body=MAX_BODY, max_output=MAX_OUTPUT,
              audit=True, plan_ttl=86400, quiet=False, with_model=False,
              strict=False, allow_mesh=False, mesh_transport=None,
              states=None, model_provider=None, plugin_dirs=None, unix_path=None,
              no_tcp=False, auto_extend=False, auto_write=False,
              auto_model=None, auto_provider=None, auto_timeout=900,
              auto_max_per_hour=6, rate_limit=0, rate_window=60):
    """Load the instances and serve the API. Blocks."""
    from ._cmd._common import load_instance

    names = set()
    auto_enabled = bool(auto_extend) or os.environ.get(
        "NEURALOSD_AUTO_EXTEND", "").lower() in ("1", "true", "yes", "on")
    if read_only and auto_enabled:
        raise SystemExit(
            "error: --read-only conflicts with --auto-extend (autonomous "
            "extension writes probes to the instance)")
    if states is None:
        states = []
        for directory in instance_dirs:
            path = os.path.abspath(os.path.expanduser(directory))
            name = os.path.basename(path.rstrip("/")) or "instance"
            if name in names:
                raise SystemExit(
                    f"error: two instances share the name {name!r}; "
                    f"use distinct directory names")
            names.add(name)
            inst = load_instance(path, with_model=with_model,
                                 model_provider=model_provider,
                                 plugin_dirs=plugin_dirs)
            if strict:
                inst.router.strict_discards = True
            ext = None
            if auto_enabled:
                from .autopilot import AutoExtendConfig, AutoExtender
                cfg = AutoExtendConfig(
                    enabled=True, allow_write=bool(auto_write),
                    model=auto_model, provider=auto_provider,
                    timeout=int(auto_timeout or 900),
                    max_per_hour=int(auto_max_per_hour or 6))
                ext = AutoExtender(inst, path, cfg)
            states.append(ApiState(name, path, inst, extender=ext))
    keys = list(api_keys or [])
    explicit_key = bool(keys)
    if api_key_file:
        explicit_key = True
        try:
            with open(api_key_file, encoding="utf-8") as fh:
                keys.extend(line.strip() for line in fh if line.strip())
        except OSError as exc:
            raise SystemExit(f"error: cannot read --api-key-file: {exc}")
    if not keys:
        keys = [DEFAULT_API_KEY]
    if host not in LOOPBACK and keys == [DEFAULT_API_KEY]:
        raise SystemExit(
            "error: refusing to bind a non-loopback address with the default "
            "lab API key — pass --api-key/--api-key-file (or bind 127.0.0.1)")
    if bool(tls_cert) != bool(tls_key):
        raise SystemExit("error: --tls-cert and --tls-key must be used together")
    if no_tcp and not unix_path:
        raise SystemExit(
            "error: --no-tcp needs --unix-socket (there would be no door)")
    if no_tcp and tls_cert:
        raise SystemExit("error: --no-tcp cannot carry TLS; TLS is a TCP door")

    api = Api(states, keys, read_only=read_only, timeout=timeout,
              max_body=max_body, max_output=max_output, audit=audit,
              plan_ttl=plan_ttl, quiet=quiet, host=host, port=port,
              legacy_open=not explicit_key, allow_mesh=allow_mesh,
              mesh_transport=mesh_transport,
              auto_timeout=auto_timeout if auto_enabled else None,
              rate_limit=rate_limit, rate_window=rate_window)
    context = None
    if tls_cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(tls_cert, tls_key)
    server = None
    if not no_tcp:
        server = _Server((host, port), Handler, api, ssl_context=context)
    unix_server = None
    if unix_path:
        # UnixHandler, not Handler: the TCP handler logs the peer as
        # client_address[0], which is not an address on AF_UNIX.
        unix_server = UnixServer(unix_path, UnixHandler, api)
        unix_thread = threading.Thread(target=unix_server.serve_forever,
                                       daemon=True, name="neuralosd-uds")
        unix_thread.start()
    if not quiet:
        if server is not None:
            print(f"neuralOSd API {__version__} -> "
                  f"{'https' if tls_cert else 'http'}://{host}:{port} "
                  f"({len(states)} instance(s), "
                  f"{'read-only' if read_only else 'mutable'})", flush=True)
        else:
            print(f"neuralOSd API {__version__} -> unix only "
                  f"({len(states)} instance(s), "
                  f"{'read-only' if read_only else 'mutable'})", flush=True)
        if unix_path:
            print(f"  unix socket : {unix_path}", flush=True)
    try:
        if server is not None:
            server.serve_forever()
        else:
            unix_server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            server.server_close()
        if unix_server is not None:
            unix_server.server_close()

