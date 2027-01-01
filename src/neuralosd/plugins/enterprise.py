"""First-party enterprise capability helpers for plugin authors.

These are stdlib-only building blocks that implement the plugin API v2
contracts (auth_provider, tenant_resolver, policy_engine, secret_provider,
cache_store, state_store, notifier, approval_channel, exporter, transformer,
retriever, validator). They are importable, testable and used by the shipped
example plugin, so an operator can compose enterprise controls without a
third-party dependency; heavier systems (Vault, OIDC, Splunk) plug in through
the same small interfaces.
"""
import hashlib
import hmac
import json
import os
import threading
import urllib.request
from typing import Any, Dict, List, Optional

from ..urls import require_http_url
from .manifest import PluginError


def _validated_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    out = {}
    for key, value in dict(headers or {}).items():
        k, v = str(key), str(value)
        if not k or any(ch in k + v for ch in ("\r", "\n", "\x00")):
            raise PluginError("invalid HTTP header")
        out[k] = v
    return out


# ── identity / tenancy ─────────────────────────────────────────────────────
class StaticAuthProvider:
    """Token -> identity map (for tests and small deployments)."""

    def __init__(self, tokens: Dict[str, Dict[str, Any]]):
        self.tokens = dict(tokens or {})

    def authenticate(self, headers: Dict[str, str], token: str):
        for expected, identity in self.tokens.items():
            if token and hmac.compare_digest(str(token).encode(),
                                             str(expected).encode()):
                out = dict(identity or {})
                out.setdefault("subject", out.get("user") or "api")
                out.setdefault("key_id", hashlib.sha256(
                    str(token).encode("utf-8")).hexdigest()[:12])
                return out
        return None


class HashedKeyAuthProvider:
    """Token -> identity map storing only SHA-256 hashes of keys."""

    def __init__(self, keys: Dict[str, Dict[str, Any]]):
        self.keys = {str(h).lower(): dict(v or {}) for h, v in
                     (keys or {}).items()}

    def authenticate(self, headers: Dict[str, str], token: str):
        if not token:
            return None
        digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
        identity = self.keys.get(digest)
        if identity is None:
            return None
        out = dict(identity)
        out.setdefault("subject", out.get("user") or "api")
        out.setdefault("key_id", digest[:12])
        return out


class TrustedHeaderAuthProvider:
    """SSO gateway integration: trust identity headers from a reverse proxy.

    Intended behind an authenticating proxy (oauth2-proxy, Authentik, Envoy
    ext_authz) that strips client-supplied copies. Header names are
    configurable; missing subject returns None (abstain -> core 401).
    """

    def __init__(self, subject_header: str = "X-Auth-Request-User",
                 roles_header: str = "X-Auth-Request-Groups",
                 tenant_header: str = "X-Auth-Request-Tenant",
                 email_header: str = "X-Auth-Request-Email"):
        self.subject_header = subject_header.lower()
        self.roles_header = roles_header.lower()
        self.tenant_header = tenant_header.lower()
        self.email_header = email_header.lower()

    def authenticate(self, headers: Dict[str, str], token: str = ""):
        lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
        subject = lowered.get(self.subject_header)
        if not subject:
            return None
        roles = []
        raw_roles = lowered.get(self.roles_header) or ""
        for part in str(raw_roles).replace(";", ",").split(","):
            part = part.strip()
            if part:
                roles.append(part)
        out = {"subject": subject.strip(), "roles": roles}
        tenant = lowered.get(self.tenant_header)
        if tenant:
            out["tenant"] = tenant.strip()
        email = lowered.get(self.email_header)
        if email:
            out["email"] = email.strip()
        out["key_id"] = "sso:" + hashlib.sha256(
            subject.encode()).hexdigest()[:10]
        return out


class HeaderTenantResolver:
    """Resolve tenant from an authenticated identity or a trusted header."""

    def __init__(self, header: str = "X-NeuralOS-Tenant",
                 trusted_proxy: bool = False,
                 allowed: Optional[List[str]] = None):
        self.header = str(header)
        self.trusted_proxy = bool(trusted_proxy)
        self.allowed = list(allowed) if allowed else None

    def resolve(self, headers: Dict[str, str], identity: Optional[Dict] = None):
        tenant = None
        if isinstance(identity, dict):
            tenant = identity.get("tenant")
        if tenant is None and self.trusted_proxy:
            lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
            tenant = lowered.get(self.header.lower())
        if tenant is None:
            return None
        tenant = str(tenant).strip()
        if not tenant:
            return None
        if self.allowed is not None and tenant not in self.allowed:
            raise PluginError(f"tenant {tenant!r} is not allowed")
        return tenant


# ── policy as code (JSON rules) ────────────────────────────────────────────
class JsonPolicyEngine:
    """Declarative allow/deny rules evaluated in order.

    Rule keys: effect (`deny`/`allow`), probe (exact or glob `*`), role,
    tenant, question_contains (string or list), args (dict of equals),
    kind (`ask`/`probe`), reason. First matching rule wins; no match ->
    abstain (core default allow) unless `default_deny` is set.
    """

    def __init__(self, rules: Optional[List[Dict[str, Any]]] = None,
                 default_deny: bool = False):
        self.rules = list(rules or [])
        self.default_deny = bool(default_deny)

    @staticmethod
    def _glob(pattern: str, value: str) -> bool:
        import fnmatch
        return fnmatch.fnmatchcase(value, pattern)

    def _matches(self, rule: Dict[str, Any], req: Dict[str, Any]) -> bool:
        if "kind" in rule and rule["kind"] != req.get("kind"):
            return False
        if "probe" in rule:
            patterns = rule["probe"]
            if isinstance(patterns, str):
                patterns = [patterns]
            probe = str(req.get("probe") or "")
            if not any(self._glob(str(p), probe) for p in patterns):
                return False
        if "role" in rule:
            roles = rule["role"]
            if isinstance(roles, str):
                roles = [roles]
            if req.get("role") not in roles:
                return False
        if "tenant" in rule:
            tenants = rule["tenant"]
            if isinstance(tenants, str):
                tenants = [tenants]
            if req.get("tenant") not in tenants:
                return False
        if "question_contains" in rule:
            terms = rule["question_contains"]
            if isinstance(terms, str):
                terms = [terms]
            q = str(req.get("question") or "").lower()
            if not all(str(t).lower() in q for t in terms):
                return False
        if "args" in rule and isinstance(rule["args"], dict):
            actual = req.get("args") or {}
            for k, want in rule["args"].items():
                if actual.get(k) != want:
                    return False
        return True

    def evaluate(self, request: Dict[str, Any]):
        for rule in self.rules:
            if not isinstance(rule, dict) or not self._matches(rule, request):
                continue
            effect = str(rule.get("effect")
                         or ("allow" if rule.get("allow") is True
                             else "deny")).lower()
            if effect == "allow":
                return {"allow": True, "rule": rule.get("id")}
            reason = str(rule.get("reason") or rule.get("id")
                         or "policy_denied")
            return {"allow": False, "reason": reason, "rule": rule.get("id")}
        if self.default_deny:
            return {"allow": False, "reason": "policy_default_deny"}
        return None


# ── secrets ────────────────────────────────────────────────────────────────
class EnvSecretProvider:
    def __init__(self, prefix: str = ""):
        self.prefix = str(prefix)

    def resolve(self, ref: str) -> Optional[str]:
        key = str(ref)
        if key.startswith("env:"):
            key = key[4:]
        return os.environ.get(self.prefix + key)


class MappingSecretProvider:
    def __init__(self, values: Dict[str, str]):
        self.values = dict(values or {})

    def resolve(self, ref: str) -> Optional[str]:
        return self.values.get(str(ref))


# ── stores ─────────────────────────────────────────────────────────────────
class MemoryCacheStore:
    def __init__(self):
        self._data: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def read(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def write(self, data: Dict[str, Any]) -> None:
        with self._lock:
            self._data = json.loads(json.dumps(data or {}))

    def load(self):
        return self.read()

    def store(self, data):
        return self.write(data)


class FileCacheStore:
    """Shared JSON cache document with atomic replace."""

    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.Lock()

    def read(self) -> Dict[str, Any]:
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    data = json.load(fh)
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                return {}

    def write(self, data: Dict[str, Any]) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data or {}, fh)
            os.replace(tmp, self.path)

    def load(self):
        return self.read()

    def store(self, data):
        return self.write(data)


class MemoryStateStore:
    def __init__(self):
        self._data: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(str(key), default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[str(key)] = value

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(str(key), None)

    def keys(self) -> List[str]:
        with self._lock:
            return list(self._data)


class FileStateStore:
    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.Lock()

    def _load(self) -> Dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.path)

    def get(self, key: str, default=None):
        with self._lock:
            return self._load().get(str(key), default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            data = self._load()
            data[str(key)] = value
            self._save(data)

    def delete(self, key: str) -> None:
        with self._lock:
            data = self._load()
            data.pop(str(key), None)
            self._save(data)

    def keys(self) -> List[str]:
        with self._lock:
            return list(self._load())


# ── notifications / approvals ──────────────────────────────────────────────
class RecordingNotifier:
    def __init__(self):
        self.events: List[tuple] = []

    def notify(self, event: str, payload: Dict[str, Any]) -> None:
        self.events.append((str(event), dict(payload or {})))


class WebhookNotifier:
    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None,
                 timeout: float = 5.0):
        self.url = require_http_url(url, "webhook URL")
        self.headers = _validated_headers(headers)
        self.timeout = float(timeout)

    def notify(self, event: str, payload: Dict[str, Any]) -> None:
        body = json.dumps({"event": event, "payload": payload or {}},
                          default=str).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": "application/json", **self.headers})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            resp.read()


class ApprovalWebhookChannel:
    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None,
                 timeout: float = 5.0):
        self.notifier = WebhookNotifier(url, headers=headers, timeout=timeout)

    def request(self, payload: Dict[str, Any]):
        self.notifier.notify("approval_request", payload)
        return {"sent": True, "channel": self.notifier.url}


# ── audit / telemetry exporters ────────────────────────────────────────────
class JsonlExporter:
    def __init__(self, path: str):
        self.path = os.path.abspath(os.path.expanduser(path))
        self._lock = threading.Lock()

    def export(self, row: Dict[str, Any]) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, default=str) + "\n")

    write = export


class WormExporter:
    """Write-once, tamper-evident audit export (one immutable file per row).

    Files are written exclusively and chmod read-only where supported; a
    hash chain (`prev`/`hash`) is included so truncation or replacement is
    detectable. This is a local WORM-style sink; object-lock cloud storage is
    a deployment adapter.
    """

    def __init__(self, directory: str):
        self.directory = os.path.abspath(os.path.expanduser(directory))
        self._lock = threading.Lock()

    def export(self, row: Dict[str, Any]) -> None:
        with self._lock:
            os.makedirs(self.directory, exist_ok=True)
            seq = int(row.get("seq") or len(os.listdir(self.directory)) + 1)
            prev = "00"
            files = sorted(f for f in os.listdir(self.directory)
                           if f.endswith(".json"))
            if files:
                try:
                    with open(os.path.join(self.directory, files[-1]),
                              encoding="utf-8") as fh:
                        prev = json.load(fh).get("hash") or "00"
                except (OSError, ValueError):
                    prev = "00"
            body = {**dict(row), "prev": prev}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"),
                                   default=str).encode()
            body["hash"] = hashlib.sha256(
                prev.encode() + canonical).hexdigest()
            name = f"{seq:08d}-{body['hash'][:12]}.json"
            path = os.path.join(self.directory, name)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
            try:
                os.write(fd, json.dumps(body, default=str).encode("utf-8"))
            finally:
                os.close(fd)

    write = export


class HttpExporter:
    """POST each audit row to a SIEM/OTLP collector endpoint."""

    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None,
                 timeout: float = 5.0):
        self.url = require_http_url(url, "exporter URL")
        self.headers = _validated_headers(headers)
        self.timeout = float(timeout)

    def export(self, row: Dict[str, Any]) -> None:
        body = json.dumps(row, default=str).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": "application/json", **self.headers})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            resp.read()

    write = export


# ── transformations / validators / retrieval ───────────────────────────────
class RedactTransformer:
    """Redact configured keys or regex patterns from result rows."""

    def __init__(self, keys: Optional[List[str]] = None,
                 patterns: Optional[List[str]] = None,
                 replacement: str = "[redacted]"):
        import re
        self.keys = set(keys or [])
        self.patterns = [re.compile(p) for p in (patterns or [])]
        self.replacement = replacement

    def _clean(self, value):
        if isinstance(value, dict):
            return {k: (self.replacement if k in self.keys
                        else self._clean(v))
                    for k, v in value.items()}
        if isinstance(value, list):
            return [self._clean(v) for v in value]
        if isinstance(value, str):
            out = value
            for pat in self.patterns:
                out = pat.sub(self.replacement, out)
            return out
        return value

    def transform(self, results, context=None):
        return self._clean(results)


class RequiredFieldValidator:
    """Refuse a probe call when a configured arg is missing/forbidden."""

    def __init__(self, probe: str, required: Optional[List[str]] = None,
                 forbidden: Optional[List[str]] = None,
                 reason: str = "validator_blocked"):
        self.probe = probe
        self.required = list(required or [])
        self.forbidden = list(forbidden or [])
        self.reason = reason

    def validate(self, question, probe_name, args, context=None):
        if probe_name != self.probe:
            return None
        for key in self.required:
            if key not in (args or {}):
                return self.reason
        for key in self.forbidden:
            if key in (args or {}):
                return self.reason
        return None


class WeightedRetriever:
    """Boost or demote probes by trigger/name keyword weights."""

    def __init__(self, boosts: Optional[Dict[str, float]] = None):
        self.boosts = {str(k).lower(): float(v)
                       for k, v in (boosts or {}).items()}

    def rerank(self, question, metas, k=8, context=None):
        q = str(question or "").lower()
        scored = []
        for meta in metas:
            bonus = 0.0
            hay = " ".join([meta.name, getattr(meta, "description", "")] +
                           list(getattr(meta, "triggers", []) or [])).lower()
            for term, weight in self.boosts.items():
                if term in q and term in hay:
                    bonus += weight
            scored.append((bonus, meta))
        # Stable sort: only boosts order; core scoring preserved otherwise.
        scored.sort(key=lambda item: -item[0])
        return [meta for _b, meta in scored]
