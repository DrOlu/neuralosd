"""`neuralosd metrics` — the Prometheus text, locally or from a server."""
import urllib.error
import urllib.request


def run(a):
    if getattr(a, "url", None):
        from ..urls import require_http_url
        try:
            base = require_http_url(a.url, "metrics --url")
        except ValueError as exc:
            print(f"error: {exc}")
            return 1
        req = urllib.request.Request(base.rstrip("/") + "/v1/metrics")
        if getattr(a, "api_key", None):
            req.add_header("Authorization", f"Bearer {a.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=a.timeout) as resp:
                print(resp.read().decode())
                return 0
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            print(f"error: {exc}")
            return 1
    from .. import metrics
    print(metrics.get().render(), end="")
    return 0
