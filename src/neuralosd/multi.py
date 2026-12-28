"""Multi-instance serving — ONE process, MANY instances, routed by path.

The current architecture runs one `neuralosd serve` process per instance.
At 3 instances that's annoying. At 30 it's an operational nightmare. At 300
it's impossible. And the biggest loss: cross-instance queries are impossible
because instances live in separate processes that don't know about each other.

This module provides:

  MultiInstanceServer — ONE process that lazy-loads instances on demand,
                        routes by path prefix, and isolates per-instance state.

  Routing:
    GET  /healthz                → overall server health
    GET  /instances               → JSON list of registered instances
    GET  /{name}/healthz         → instance-specific health
    GET  /{name}/ready           → instance readiness (runs a probe)
    GET  /{name}/openapi.json    → instance OpenAPI spec
    POST /{name}/ask             → route through that instance's router
    POST /{name}/confirm/{token} → complete a pending confirmation

  Unified discovery / call surface (agent loops):
    GET  /capabilities           → cross-instance capability catalog/search
                                   (?q=&detail=compact|full&instance=&limit=)
    POST /ask                    → fan-out or instance-routed ask with
                                   provenance ({question, instance?})
    POST /validate               → validate a question/probe across instances
                                   without executing
  Role headers (X-NeuralOS-Role) select the role-scoped instance per instance,
  preserving per-instance RBAC; the global auth token still guards every route.

  Lazy loading: instances load on FIRST request, not at server startup.
  A bad instance doesn't kill the server; it just refuses for that instance.
  New instances are picked up automatically when their directory appears.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple

from .hitl import ConfirmStore
from .router import NoResults, refusal_body


class MultiInstanceServer:
    """ONE process serving MANY instances, routed by URL path prefix.

    Instances are LAZY-LOADED: the server starts in <1 second with no
    instances loaded. Each instance loads on its first request. A bad
    instance doesn't kill the server; it just refuses for that instance.

    Thread-safe: the instances dict is protected by a lock so concurrent
    requests don't race on lazy loading.
    """

    def __init__(self, instances_dir: str = None,
                 loader: Callable[[str], Any] = None, auto_config=None,
                 strict: bool = False):
        self._instances_dir = instances_dir
        self.strict = bool(strict)
        self._loader = loader
        self._loaded: Dict[str, Any] = {}
        self._errors: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._scanning = False
        self.auto_config = auto_config
        self._extenders: Dict[Any, Any] = {}
        # role -> role-scoped instance, built once per server (RBAC parity
        # with the single-instance service; multi used to bypass it).
        self.role_cache: Dict[str, Any] = {}
        # Pending confirmations for confirm=True/write probes across all
        # instances served by this process (parity with service.serve).
        self.confirm_store = ConfirmStore()

    def extender_for(self, name: str, inst: Any):
        """The AutoExtender for an instance when multi autopilot is on."""
        if self.auto_config is None:
            return None
        from .autopilot import AutoExtender
        key = (name, id(inst))
        ext = self._extenders.get(key)
        if ext is None or ext.instance is not inst:
            ext = AutoExtender(inst, getattr(inst, "state_dir", None),
                               self.auto_config)
            self._extenders[key] = ext
        return ext

    def register(self, name: str, instance: Any) -> None:
        """Explicitly register an instance (skips directory scanning)."""
        router = getattr(instance, "router", None)
        if router is not None:
            router.confirm_store = self.confirm_store
        with self._lock:
            self._loaded[name] = instance

    @property
    def names(self) -> List[str]:
        """Instance names currently loaded or discoverable on disk."""
        loaded = set(self._loaded) - set(self._errors)
        on_disk = self._scan_dirs() if self._instances_dir else set()
        return sorted(loaded | on_disk)

    def _scan_dirs(self) -> set:
        if not self._instances_dir or not os.path.isdir(self._instances_dir):
            return set()
        return {d for d in os.listdir(self._instances_dir)
                if os.path.isdir(os.path.join(self._instances_dir, d))
                and (os.path.isfile(os.path.join(self._instances_dir, d, "probes.py"))
                     or os.path.isfile(os.path.join(self._instances_dir, d, "needle_menu.json")))}

    def get(self, name: str) -> Optional[Any]:
        """Lazy-load an instance by name. Returns None if not found."""
        if not isinstance(name, str) or not name or name in (".", "..") \
                or "/" in name or "\\" in name \
                or os.path.basename(name) != name:
            return None
        with self._lock:
            if name in self._loaded:
                return self._loaded[name]
            if name in self._errors:
                return None
            # try to load
            if self._instances_dir:
                d = os.path.join(self._instances_dir, name)
                if os.path.commonpath([os.path.abspath(self._instances_dir),
                                       os.path.abspath(d)]) != \
                        os.path.abspath(self._instances_dir):
                    return None
                if os.path.isdir(d):
                    try:
                        if self._loader:
                            inst = self._loader(name, d)
                        else:
                            from ._cmd._common import load_instance
                            inst = load_instance(d)
                        router = getattr(inst, "router", None)
                        if router is not None:
                            router.confirm_store = self.confirm_store
                        if self.strict:
                            if router is not None:
                                router.strict_discards = True
                        self._loaded[name] = inst
                        return inst
                    except (Exception, SystemExit) as e:  # noqa: BLE001
                        self._errors[name] = str(e)
                        return None
            return None

    def _load_error(self, name: str) -> Optional[str]:
        return self._errors.get(name)


class _PathRouter:
    """Parses /{instance}/{action} from the URL path and dispatches."""

    @staticmethod
    def parse(path: str) -> Tuple[Optional[str], str]:
        """Returns (instance_name, action) from a path like /bxclinic/ask."""
        parts = path.strip("/").split("/", 1)
        if len(parts) == 2 and parts[0]:
            return parts[0], "/" + parts[1]
        if len(parts) == 1 and parts[0]:
            return parts[0], "/"
        return None, path


def make_handler(server: MultiInstanceServer, auth_token: str = None):
    """Creates an HTTP request handler that routes by path to instances.

    With auth_token set, every route except the liveness/readiness probes
    (/healthz, /{name}/healthz, /{name}/ready) requires credentials —
    `Authorization: Bearer <token>` or `X-API-Token: <token>` — the same
    contract as single-instance `neuralosd serve` (see service.serve).
    v2.9.4 and earlier accepted --auth-token on the CLI and silently
    dropped it here, serving every instance with no auth and no warning.
    """
    from .service import _token_ok
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        # slowloris: a stalled connection must not pin a worker thread.
        timeout = 30

        def _authorized(self) -> bool:
            if not auth_token:
                return True
            auth = self.headers.get("Authorization") or ""
            if auth.startswith("Bearer ") and _token_ok(
                    auth[len("Bearer "):], auth_token):
                return True
            return _token_ok(self.headers.get("X-API-Token"), auth_token)

        def _open_path(self) -> bool:
            # liveness/readiness stay open (orchestrator probes carry no
            # credentials); everything else — /instances, /ask, /menu,
            # /openapi.json, /query — is locked when a token is configured.
            p = self.path.split("?", 1)[0].rstrip("/") or "/"
            return (p == "/healthz" or p.endswith("/healthz")
                    or p.endswith("/ready"))

        def _reject(self):
            self._send(401, {"error": "unauthorized: pass Authorization: "
                                       "Bearer <token> or X-API-Token"})

        def log_message(self, *a):
            pass

        def _send(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _role_target(self, name, inst):
            """Return (target, role, error_code). Preserves per-instance RBAC."""
            role = self.headers.get("X-NeuralOS-Role") or None
            if not role:
                return inst, None, None
            from .service import resolve_role_instance
            target, err = resolve_role_instance(
                role, inst, getattr(inst, "state_dir", ""),
                server.role_cache)
            if err:
                return None, role, 403
            if target is not None:
                _r = getattr(target, "router", None)
                if _r is not None:
                    _r.confirm_store = server.confirm_store
                    if getattr(server, "strict", False):
                        _r.strict_discards = True
            return target, role, None

        def _shape(self, env, options):
            from .agentloop import LoopError, apply_response_options
            if not options:
                return env
            try:
                return apply_response_options(env, env, options)
            except LoopError as exc:
                return {"error": str(exc), "code": exc.code, **exc.extra}

        def _query_options(self, query, payload=None):
            src = payload or {}
            out = {}
            for k in ("detail", "fields", "limit", "cursor", "explain_cost"):
                if k in src and src.get(k) is not None:
                    out[k] = src.get(k)
                elif k in query and query.get(k) not in (None, [""]):
                    v = query[k][0]
                    if k == "explain_cost":
                        v = str(v).lower() in ("1", "true", "yes", "on")
                    out[k] = v
            return out

        def _handle_capabilities(self, query, single=None):
            from urllib.parse import parse_qs
            from .agentloop import compact_menu
            detail = (query.get("detail") or ["compact"])[0]
            if detail not in ("compact", "full"):
                self._send(400, {"error": "detail must be compact or full"})
                return
            q = (query.get("q") or query.get("query") or [""])[0].strip()
            terms = [t for t in q.lower().split() if t]
            try:
                limit = int((query.get("limit") or ["100"])[0])
            except (TypeError, ValueError):
                self._send(400, {"error": "limit must be an integer"})
                return
            limit = max(1, min(limit, 500))
            names = [single] if single else server.names
            caps, skipped = [], {}
            for name in names:
                inst = server.get(name)
                if inst is None:
                    skipped[name] = server._load_error(name) or "not found"
                    continue
                target, role, err = self._role_target(name, inst)
                if err:
                    self._send(403, {"error": f"unknown role: {role}"})
                    return
                if target is None:
                    skipped[name] = "no target for role"
                    continue
                try:
                    metas = getattr(getattr(target, "router", target),
                                    "metas", []) or []
                    entries = compact_menu(metas, detail=detail)
                except Exception as exc:  # noqa: BLE001
                    skipped[name] = str(exc)[:200]
                    continue
                for entry in entries:
                    hay = " ".join([str(entry.get("name") or ""),
                                    str(entry.get("description") or ""),
                                    " ".join(map(str, entry.get("triggers") or []))]).lower()
                    score = sum(1 for t in terms if t in hay)
                    if terms and score == 0:
                        continue
                    row = dict(entry)
                    row["instance"] = name
                    row["role"] = role or "default"
                    if terms:
                        row["score"] = score
                    caps.append(row)
            if terms:
                caps.sort(key=lambda r: (-r.get("score", 0),
                                         r["instance"], r["name"]))
            else:
                caps.sort(key=lambda r: (r["instance"], r["name"]))
            self._send(200, {
                "ok": True, "query": q, "detail": detail,
                "count": len(caps), "capabilities": caps[:limit],
                "truncated": len(caps) > limit,
                "instances": names, "skipped": skipped,
            })

        def _handle_unified_ask(self, query, payload, q):
            from . import identity
            from .hitl import ConfirmRequired, ConfirmStore
            from .router import NoResults, refusal_body
            opts = self._query_options(query, payload)
            inst_name = payload.get("instance", payload.get("target"))
            if inst_name is not None and (not isinstance(inst_name, str)
                                          or not inst_name.strip()):
                self._send(400, {"error": "instance must be a non-empty string"})
                return
            if inst_name:
                names = [inst_name.strip()]
                fanout = False
            else:
                names = server.names
                fanout = True
            answers = []
            for name in names:
                inst = server.get(name)
                if inst is None:
                    if not fanout:
                        self._send(404, {"error": f"instance {name!r} not found"})
                        return
                    answers.append({"instance": name, "ok": False,
                                    "mode": "error",
                                    "error": server._load_error(name) or "not found"})
                    continue
                target, role, err = self._role_target(name, inst)
                if err:
                    if not fanout:
                        self._send(403, {"error": f"unknown role: {role}"})
                    else:
                        answers.append({"instance": name, "ok": False,
                                        "mode": "error",
                                        "error": f"unknown role: {role}"})
                    continue
                try:
                    ext = (server.extender_for(name, target)
                           if not role else None)
                    with identity.bound(role):
                        env = ext.ask(q) if ext is not None else target.ask(q)
                    env = self._shape(env, opts)
                    is_refused = (isinstance(env, dict)
                                  and str(env.get("mode") or "").endswith("-error"))
                    prov = {"instance": name, "role": role or "default",
                            "surface": "multi/ask",
                            "menu_version": getattr(
                                getattr(target, "router", None),
                                "menu_version", None),
                            "probe": (env.get("probe") if isinstance(env, dict)
                                      else None)}
                    if fanout:
                        answers.append({"instance": name, "role": role or "default",
                                        "ok": not is_refused,
                                        "mode": env.get("mode"),
                                        "env": env, "provenance": prov})
                    else:
                        out = dict(env) if isinstance(env, dict) else {"result": env}
                        out.setdefault("ok", not is_refused)
                        out["provenance"] = prov
                        self._send(200 if not is_refused else 422, out)
                        return
                except NoResults as exc:
                    body = refusal_body(exc)
                    body["refusal"] = exc.refusal if hasattr(exc, "refusal") else (
                        exc.to_envelope() if hasattr(exc, "to_envelope") else {})
                    prov = {"instance": name, "role": role or "default",
                            "surface": "multi/ask", "probe": None}
                    if fanout:
                        answers.append({"instance": name, "role": role or "default",
                                        "ok": False, "mode": "refused",
                                        "env": body, "provenance": prov})
                    else:
                        try:
                            from .agentic import refusal_contract
                            body["refusal"] = refusal_contract(
                                body.__dict__ if hasattr(body, "__dict__")
                                else {"refusal": body.get("refusal")})
                        except Exception:  # noqa: BLE001
                            pass
                        body["provenance"] = prov
                        self._send(422, body)
                        return
                except ConfirmRequired as exc:
                    body = {"mode": "pending_confirmation",
                            "confirm_token": exc.token,
                            "probe": exc.probe_name,
                            "reason": exc.reason,
                            "plan_id": getattr(exc, "plan_id", ""),
                            "expires_in": server.confirm_store.ttl}
                    prov = {"instance": name, "role": role or "default",
                            "surface": "multi/ask", "probe": exc.probe_name}
                    if fanout:
                        answers.append({"instance": name, "role": role or "default",
                                        "ok": False, "mode": "pending_confirmation",
                                        "env": body, "provenance": prov})
                    else:
                        body["provenance"] = prov
                        self._send(409, body)
                        return
                except Exception as exc:  # noqa: BLE001
                    if not fanout:
                        self._send(500, {"error": str(exc)[:300],
                                         "provenance": {"instance": name,
                                                        "role": role or "default"}})
                        return
                    answers.append({"instance": name, "role": role or "default",
                                    "ok": False, "mode": "error",
                                    "error": str(exc)[:300]})
            if not fanout:
                return
            answered = [a for a in answers if a.get("ok")]
            # Deterministic winner: highest reported confidence, then name.
            selected = None
            if answered:
                selected = sorted(
                    answered,
                    key=lambda a: (-float((a.get("env") or {}).get(
                        "confidence") or 0), a["instance"]))[0]["instance"]
            self._send(200, {
                "ok": True, "question": q, "answers": answers,
                "count": len(answers), "answered": len(answered),
                "selected": selected,
                "provenance": [a.get("provenance") or {
                    "instance": a.get("instance"), "role": a.get("role"),
                    "surface": "multi/ask"} for a in answers],
            })

        def _handle_unified_validate(self, query, payload):
            from .agentloop import LoopError, validate_request
            inst_name = payload.get("instance", payload.get("target"))
            names = [inst_name.strip()] if isinstance(inst_name, str) and inst_name.strip() \
                else ([] if inst_name else server.names)
            if isinstance(inst_name, str) and inst_name.strip():
                if server.get(names[0]) is None:
                    self._send(404, {"error": f"instance {names[0]!r} not found"})
                    return
            results = []
            for name in names:
                inst = server.get(name)
                if inst is None:
                    results.append({"instance": name, "ok": False,
                                    "error": server._load_error(name) or "not found"})
                    continue
                target, role, err = self._role_target(name, inst)
                if err:
                    self._send(403, {"error": f"unknown role: {role}"})
                    return
                try:
                    body = {k: payload[k] for k in ("question", "probe", "args")
                            if k in payload}
                    res = validate_request(target, body)
                    res["instance"] = name
                    res["role"] = role or "default"
                    results.append(res)
                except LoopError as exc:
                    results.append({"instance": name, "ok": False,
                                    "code": exc.code, "error": str(exc),
                                    **exc.extra})
            if isinstance(inst_name, str) and inst_name.strip():
                self._send(200, results[0])
            else:
                self._send(200, {"ok": True, "results": results,
                                 "count": len(results)})

        def do_GET(self):
            if not self._authorized() and not self._open_path():
                self._reject()
                return
            # F7: /healthz?lb=1 and /instances/ are the same routes; the
            # open-path check already normalized, so the dispatch must too.
            from urllib.parse import parse_qs
            raw_path, _, raw_query = self.path.partition("?")
            path = raw_path.rstrip("/") or "/"
            query = parse_qs(raw_query)
            if path == "/healthz":
                self._send(200, {"ok": True, "server": "neuralosd-multi"})
                return
            if path == "/instances":
                self._send(200, {"instances": server.names,
                                 "errors": server._errors})
                return
            if path == "/capabilities":
                self._handle_capabilities(query)
                return

            name, action = _PathRouter.parse(path)
            if name is None:
                self._send(404, {"error": "not found"})
                return
            inst = server.get(name)
            if inst is None:
                err = server._load_error(name)
                self._send(404, {"error": f"instance {name!r} not found" +
                                         (f": {err}" if err else "")})
                return

            if action == "/healthz":
                self._send(200, {"ok": True, "instance": inst.name})
            elif action == "/openapi.json":
                self._send(200, inst.openapi(title=inst.name))
            elif action == "/menu":
                self._send(200, inst.menu)
            elif action == "/capabilities":
                self._handle_capabilities(query, single=name)
            else:
                self._send(404, {"error": f"unknown action {action!r} "
                                          f"for instance {name!r}"})

        def do_POST(self):
            if not self._authorized():
                self._reject()
                return
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            name, action = _PathRouter.parse(path)
            if name is None:
                self._send(404, {"error": "not found"})
                return

            if action.startswith("/confirm/"):
                token = action[len("/confirm/"):].strip("/")
                if not token or "/" in token:
                    self._send(400, {"error": "invalid confirm token"})
                    return
                inst = server.get(name)
                if inst is None:
                    self._send(404, {"error": f"instance {name!r} not found"})
                    return
                result = server.confirm_store.confirm(token)
                from .oracles import error_message
                if isinstance(result, dict) and result.get("mode") == "refused":
                    self._send(409, result)
                elif (isinstance(result, dict)
                      and error_message(result.get("error"))):
                    self._send(404, result)
                else:
                    out = (dict(result) if isinstance(result, dict)
                           else {"result": result})
                    out.setdefault("ok", True)
                    out["content_trust"] = "untrusted"
                    self._send(200, out)
                return

            # F7: mirror the single-instance contract (service.serve) rather
            # than coercing. `{"question": 42}` used to become the string
            # "42" and `{"question": ""}` a real ask — malformed input
            # answered as if it were a question, and empty asks inflated the
            # refusal-rate denominator.
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                self._send(411, {"error": "Transfer-Encoding is not "
                                          "supported; send Content-Length"})
                return
            try:
                raw_len = self.headers.get("Content-Length")
                n = int(raw_len) if raw_len is not None else 0
            except (ValueError, TypeError):
                self.close_connection = True
                self._send(400, {"error": "bad Content-Length"})
                return
            if n < 0 or n > 1_048_576:
                self.close_connection = True
                self._send(413, {"error": "request body too large "
                                          "(max 1 MiB)"})
                return
            try:
                payload = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, TypeError) as exc:
                self._send(400, {"error": f"bad request: malformed JSON "
                                          f"({exc})"})
                return
            if not isinstance(payload, dict):
                self._send(400, {"error": "bad request: body must be a JSON "
                                          "object with a \"question\" key"})
                return
            q = payload.get("question")
            if q is None:
                q = ""
            if not isinstance(q, str):
                self._send(400, {"error": f"bad request: question must be a "
                                          f"string, got {type(q).__name__}"})
                return
            q = q.strip()
            if not q and path not in ("/validate",):
                self._send(400, {"error": "empty question"})
                return
            from urllib.parse import parse_qs
            raw_path, _, raw_query = self.path.partition("?")
            clean_path = raw_path.rstrip("/") or "/"
            if clean_path == "/ask":
                self._handle_unified_ask(parse_qs(raw_query), payload, q)
                return
            if clean_path == "/validate":
                self._handle_unified_validate(parse_qs(raw_query), payload)
                return

            inst = server.get(name)
            if inst is None:
                self._send(404, {"error": f"instance {name!r} not found"})
                return

            role = self.headers.get("X-NeuralOS-Role") or None
            target = inst
            if role:
                from .service import resolve_role_instance
                target, err = resolve_role_instance(
                    role, inst, getattr(inst, "state_dir", ""),
                    server.role_cache)
                if err:
                    self._send(403, {"error": f"unknown role: {role}"})
                    return
                if target is not None:
                    _r = getattr(target, "router", None)
                    if _r is not None:
                        _r.confirm_store = server.confirm_store
                        if getattr(server, "strict", False):
                            _r.strict_discards = True

            if action == "/ask":
                try:
                    from . import identity
                    from .hitl import ConfirmRequired
                    # Do not rebuild the menu for a role-scoped view: a
                    # reload would lose the role's allow-list/row filter.
                    ext = (server.extender_for(name, target)
                           if not role else None)
                    with identity.bound(role):
                        env = ext.ask(q) if ext is not None else target.ask(q)
                    self._send(200, env)
                except NoResults as exc:
                    self._send(422, refusal_body(exc))
                except ConfirmRequired as exc:
                    self._send(409, {"mode": "pending_confirmation",
                                     "confirm_token": exc.token,
                                     "probe": exc.probe_name,
                                     "reason": exc.reason,
                                     "plan_id": getattr(exc, "plan_id", ""),
                                     "expires_in": server.confirm_store.ttl})
                except Exception as exc:          # noqa: BLE001
                    self._send(500, {"error": str(exc)[:300]})
            else:
                self._send(404, {"error": f"unknown action {action!r} "
                                          f"for instance {name!r}"})

    return Handler


def serve_multi(server: MultiInstanceServer, host: str = "127.0.0.1",
                port: int = 8877, auth_token: str = None,
                unix_path: str = None, no_tcp: bool = False):
    """Start the multi-instance HTTP server. Blocks.

    auth_token: optional bearer token; when set, all routes except the
    liveness/readiness probes require Authorization: Bearer <token> (or
    X-API-Token) — same contract as service.serve for single instances.

    unix_path: also serve the same API on a Unix domain socket.
    no_tcp: do not open the TCP door (requires unix_path).
    """
    if host not in ("127.0.0.1", "localhost", "::1") and not auth_token:
        raise SystemExit(
            f"error: refusing to bind {host} without a credential — pass "
            f"--auth-token (or $NEURALOSD_API_TOKEN) or bind 127.0.0.1")
    if no_tcp and not unix_path:
        raise SystemExit(
            "error: --no-tcp needs --unix-socket (there would be no door)")
    handler = make_handler(server, auth_token=auth_token)

    # AF_UNIX: client_address is a string (often ""), not (host, port).
    # The TCP handler's logging used to index it and kill the response.
    def _unix_peer(self):
        addr = self.client_address
        if isinstance(addr, str):
            return addr or "unix"
        return super(handler, self).address_string()

    unix_handler = type("UnixMultiHandler", (handler,),
                        {"address_string": _unix_peer})

    from .api import UnixServer
    httpd = None if no_tcp else ThreadingHTTPServer((host, port), handler)
    unixd = UnixServer(unix_path, unix_handler, None) if unix_path else None
    if not no_tcp:
        print(f"neuralosd multi-instance server -> http://{host}:{port} "
              f"({len(server.names)} instances)"
              + ("  [token auth ON]" if auth_token else "  [NO AUTH]"),
              flush=True)
    else:
        print(f"neuralosd multi-instance server -> unix only "
              f"({len(server.names)} instances)"
              + ("  [token auth ON]" if auth_token else "  [NO AUTH]"),
              flush=True)
    if unixd is not None:
        print(f"  unix socket : {unix_path}", flush=True)
        threading.Thread(target=unixd.serve_forever, daemon=True,
                         name="neuralosd-uds").start()
    try:
        if httpd is not None:
            httpd.serve_forever()
        else:
            unixd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if httpd is not None:
            httpd.server_close()
        if unixd is not None:
            unixd.server_close()
