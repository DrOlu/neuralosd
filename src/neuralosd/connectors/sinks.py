"""Exception-queue sinks (3.11.17).

A refusal is only useful if the team sees it. A sink receives the same masked
exception row the journal stores: a file by default, or a webhook into
ServiceNow/Jira/Slack/Teams. A sink never raises into the write path.
"""
import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional


class FileSink:
    def __init__(self, path: str):
        self.path = path

    def __call__(self, row: Dict[str, Any]) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            fh.flush()


class WebhookSink:
    def __init__(self, url: str, token_ref: Optional[str] = None,
                 timeout: float = 5.0):
        from ..urls import require_http_url
        self.url = require_http_url(url, "webhook URL")
        self.token_ref = token_ref
        self.timeout = timeout

    def __call__(self, row: Dict[str, Any]) -> None:
        token = None
        if self.token_ref:
            from ..apisources import resolve_secret
            token = resolve_secret(self.token_ref)
        data = json.dumps(row, ensure_ascii=False, default=str).encode()
        req = urllib.request.Request(
            self.url, data=data, method="POST",
            headers={"Content-Type": "application/json"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            urllib.request.urlopen(req, timeout=self.timeout).read()
        except (urllib.error.URLError, ValueError):
            pass          # a sink never breaks the write path
