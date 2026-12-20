"""HTTP/JSON connector (3.11.17).

Every REST system is the same shape: a base URL, a named endpoint map, an auth
reference and JSON bodies. The path is a template over NAMED arguments (never a
question), the body is the remaining arguments, and a write carries the caller's
idempotency key so the target can dedupe it.
"""
import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from ..urls import require_http_url, quote_path_value
from .base import Connector, ConnectorError


class HTTPConnector(Connector):
    kind = "http"

    def __init__(self, name: str, base_url: str,
                 endpoints: Dict[str, Dict[str, Any]],
                 auth_ref: Optional[str] = None,
                 token: Optional[str] = None,
                 timeout: float = 10.0,
                 rate: Optional[float] = None,
                 burst: Optional[int] = None):
        super().__init__(rate=rate, burst=burst)
        self.name = name
        self.base_url = require_http_url(base_url, "HTTP connector base URL"
                                         ).rstrip("/")
        self.endpoints = dict(endpoints)
        self.auth_ref = auth_ref
        self._token = token
        self.timeout = timeout

    def _auth(self) -> Optional[str]:
        if self._token:
            return self._token
        if not self.auth_ref:
            return None
        from ..apisources import resolve_secret
        self._token = resolve_secret(self.auth_ref)
        return self._token

    def _call(self, action: str, args: Dict[str, Any],
              method: Optional[str] = None,
              idempotency_key: Optional[str] = None) -> Any:
        spec = self.endpoints.get(action)
        if not spec:
            raise ConnectorError(f"no endpoint {action!r}")
        path = str(spec.get("path") or "")
        try:
            path = path.format(**{k: quote_path_value(v)
                                  for k, v in args.items()
                                  if "{" + k + "}" in path})
        except KeyError as exc:
            raise ConnectorError(f"{action} is missing path argument {exc}")
        body = {k: v for k, v in args.items()
                if "{" + k + "}" not in path}
        url = self.base_url + path
        data = json.dumps(body, ensure_ascii=False).encode() \
            if body else None
        req = urllib.request.Request(
            url, data=data, method=(method or spec.get("method") or "GET"),
            headers={"Content-Type": "application/json"})
        token = self._auth()
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if idempotency_key:
            req.add_header("Idempotency-Key", idempotency_key)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise ConnectorError(f"{action}: HTTP {exc.code}")
        except (urllib.error.URLError, ValueError) as exc:
            raise ConnectorError(f"{action}: {exc}")

    def read(self, action: str, args: Dict[str, Any],
             identity: Optional[Dict[str, Any]] = None) -> Any:
        return self._call(action, args, method="GET")

    def write(self, action: str, args: Dict[str, Any],
              identity: Optional[Dict[str, Any]] = None,
              idempotency_key: Optional[str] = None) -> Any:
        return self._call(action, args, idempotency_key=idempotency_key)

    def undo(self, action: str, args: Dict[str, Any],
             identity: Optional[Dict[str, Any]] = None) -> Any:
        spec = self.endpoints.get(action)
        if not spec:
            raise ConnectorError(f"no endpoint {action!r}")
        return self._call(action, args, method=spec.get("undo_method"))

    def preflight(self, action: str, args: Dict[str, Any],
                  identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        spec = self.endpoints.get(action)
        if not spec:
            return {"ok": True, "checks": []}
        return {"ok": True, "checks": [{"action": action,
                                        "path": spec.get("path")}]}
