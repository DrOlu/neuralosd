"""`neuralosd confirm` — complete a pending confirmation on a running server.

The token lives in the SERVER's memory, so this command must talk to that server:
there is no local store to confirm against. `--url` defaults to the loopback
server; `--api-key` is the server's key (never stored here).
"""
import json
import urllib.error
import urllib.parse
import urllib.request


def run(a):
    from ..urls import require_http_url
    try:
        base = require_http_url(a.url or "http://127.0.0.1:8080",
                                "confirm --url")
    except ValueError as exc:
        print(f"error: {exc}")
        return 1
    token = urllib.parse.quote(str(a.token or ""), safe="")
    url = base.rstrip("/") + "/v1/confirm/" + token
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                   headers={"Content-Type":
                                             "application/json"})
    if getattr(a, "api_key", None):
        req.add_header("Authorization", f"Bearer {a.api_key}")
    try:
        with urllib.request.urlopen(req, timeout=a.timeout) as resp:
            body = resp.read().decode()
            print(body)
            return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode() or f"HTTP {exc.code}")
        return 1
    except urllib.error.URLError as exc:
        print(json.dumps({"error": f"server unreachable: {exc}"}))
        return 1
