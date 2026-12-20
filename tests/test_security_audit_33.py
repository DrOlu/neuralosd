"""Security hardening tests for the 3.11.34 audit.

Covers URL scheme validation, connector path encoding, XML entity rejection,
backup archive/manifest containment, plugin-name path traversal, secret-ref
parse validation, SQL identifier escaping and CLI URL/token handling.
"""
import hashlib
import io
import json
import os
import sqlite3
import tarfile

import pytest

from neuralosd.urls import quote_path_value, require_http_url


def test_require_http_url_rejects_file_credentials_and_control_chars():
    assert require_http_url("http://127.0.0.1:11434", "x") == \
        "http://127.0.0.1:11434"
    assert require_http_url("https://example.com/api", "x") == \
        "https://example.com/api"
    for bad in ("file:///etc/passwd", "ftp://example.com/x", "not-a-url",
                "http://user:pass@example.com/x", "http://example.com/\r\nX",
                "http://", ""):
        with pytest.raises(ValueError):
            require_http_url(bad, "test url")
    assert require_http_url("https://u:p@example.com/x", "x",
                            allow_credentials=True).startswith("https://")
    assert quote_path_value("a/b?c=d&e") == "a%2Fb%3Fc%3Dd%26e"


def test_http_connector_quotes_path_values_and_rejects_file_urls():
    from neuralosd.connectors import http as http_mod
    from neuralosd.connectors.base import ConnectorError
    with pytest.raises(ValueError):
        http_mod.HTTPConnector("x", "file:///etc", {})
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return Resp()

    cp = http_mod.HTTPConnector(
        "api", "https://api.example.com/v1",
        {"get": {"path": "/users/{user_id}", "method": "GET"}})
    import urllib.request
    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        cp.read("get", {"user_id": "../../admin?x=1"})
    finally:
        urllib.request.urlopen = orig
    assert seen["url"] == \
        "https://api.example.com/v1/users/..%2F..%2Fadmin%3Fx%3D1"
    with pytest.raises(ConnectorError):
        cp.read("missing", {})


def test_webhook_sink_and_providers_require_http_urls():
    from neuralosd.connectors.sinks import WebhookSink
    with pytest.raises(ValueError):
        WebhookSink("file:///tmp/x")
    from neuralosd.plugins import providers
    with pytest.raises(providers.ProviderError):
        providers.provider_from_spec("openai:file:///tmp/x:m")
    from neuralosd.plugins.providers import OpenAICompatProvider
    with pytest.raises(ValueError):
        OpenAICompatProvider("m", base_url="file:///tmp/x")


def test_wevt_xml_rejects_dtd_entity_and_still_parses_events():
    from neuralosd.logsources import parse_wevt_xml
    evil = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;">]><Events>'
            '<Event><System><Provider Name="x"/><EventID>1</EventID>'
            '<TimeCreated SystemTime="2026-01-01T00:00:00Z"/>'
            '<Computer>h</Computer><Level>4</Level></System></Event></Events>')
    assert parse_wevt_xml(evil) == []
    good = ('<Event><System><Provider Name="p"/><EventID>7</EventID>'
            '<TimeCreated SystemTime="2026-01-01T00:00:00Z"/>'
            '<Computer>h</Computer><Level>4</Level></System></Event>')
    rows = parse_wevt_xml(good)
    assert rows and rows[0]["event_id"] == "7" and rows[0]["app"] == "p"


def test_log_tool_arguments_reject_option_injection():
    from neuralosd import logsources
    with pytest.raises(SystemExit):
        logsources.wevt_rows("/f:Text", cap=1)
    with pytest.raises(SystemExit):
        logsources.wevt_rows("Security\r\nX", cap=1)
    with pytest.raises(SystemExit):
        logsources.journal_rows(cap=1, unit="-u something")


def _add_member(tar, name, data, *, kind=tarfile.REGTYPE, linkname=""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)


def test_backup_verify_rejects_bad_manifests_and_restore_skips_extras(tmp_path):
    from neuralosd.backup import BackupError, restore, verify

    def make_tar(path, manifest):
        with tarfile.open(path, "w:gz") as tar:
            _add_member(tar, "manifest.json",
                        json.dumps(manifest).encode())
            _add_member(tar, "golden.json", b'{"items": []}\n')
            _add_member(tar, "probes.py", b"print('EVIL EXTRA')\n")
            _add_member(tar, "../escape.txt", b"escape\n")

    payload = b'{"items": []}\n'
    good = {"version": 1, "files": {
        "golden.json": {"sha256": hashlib.sha256(payload).hexdigest()}}}
    p1 = tmp_path / "extra.tar.gz"
    make_tar(p1, good)
    out = restore(str(p1), str(tmp_path / "restored"))
    assert out["files"] == 1
    assert (tmp_path / "restored" / "golden.json").is_file()
    assert not (tmp_path / "restored" / "probes.py").exists()
    assert not (tmp_path / "escape.txt").exists()

    for bad_manifest in (
            {"files": ["not-a-dict"]},
            {"files": {"../escape.txt": {"sha256": "x"}}},
            {"files": {"/etc/passwd": {"sha256": "x"}}},
            {"files": {"probes.py": {"sha256": "x"}}}):
        p = tmp_path / ("bad%d.tar.gz" % abs(hash(json.dumps(
            bad_manifest, sort_keys=True))))
        make_tar(p, bad_manifest)
        with pytest.raises(BackupError):
            verify(str(p))
    bad_json = tmp_path / "badjson.tar.gz"
    with tarfile.open(bad_json, "w:gz") as tar:
        _add_member(tar, "manifest.json", b"[]")
    with pytest.raises(BackupError):
        verify(str(bad_json))


def test_plugin_manifest_rejects_path_traversal_names():
    from neuralosd.plugins.manifest import PluginError, validate_manifest
    base = {"schema": "neuralosd.plugin/1", "version": "1.0.0",
            "plugin_api": "1", "kinds": ["probes"],
            "entrypoint": "plugin:register", "runtime": "inprocess"}
    for name in ("../escape", "a/b", "..", ".hidden?", "x" * 100):
        with pytest.raises(PluginError):
            validate_manifest({**base, "name": name})
    assert validate_manifest({**base, "name": "my.plugin-1"}).name == \
        "my.plugin-1"


def test_secret_ref_malformed_scrt_is_a_clean_error(monkeypatch):
    from neuralosd.apisources import resolve_secret
    monkeypatch.delenv("SCRT_PASS", raising=False)
    with pytest.raises(SystemExit) as exc:
        resolve_secret("scrt:onlyonepart")
    assert "scrt:<store-path>:<key>" in str(exc.value)
    with pytest.raises(SystemExit):
        resolve_secret("scrt:store:")


def test_sqlite_profiling_escapes_quoted_table_names(tmp_path):
    from neuralosd._cmd.init import _profile_sqlite
    db = tmp_path / "weird.db"
    conn = sqlite3.connect(str(db))
    conn.execute('CREATE TABLE "bad""name" (id INTEGER, label TEXT)')
    conn.execute('INSERT INTO "bad""name" VALUES (1, "x")')
    conn.commit()
    conn.close()
    prof = _profile_sqlite(str(db))
    assert prof["table"] == 'bad"name'
    assert prof["rows"] == 1
    assert prof["columns"][0]["name"] == "id"


def test_cdc_rejects_injected_watermark_column(tmp_path):
    from neuralosd.cdc import poll
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id INTEGER, updated_at TEXT)")
    with pytest.raises(ValueError):
        poll(conn, "SELECT * FROM t", 'id; DROP TABLE t', None)
    assert poll(conn, "SELECT * FROM t", "id", None)[0] == []


def test_confirm_cli_rejects_file_url_and_quotes_token(monkeypatch, capsys):
    from neuralosd._cmd import confirm as cmd
    from types import SimpleNamespace
    ns = SimpleNamespace(url="file:///etc/passwd", token="x", timeout=1,
                         api_key=None)
    assert cmd.run(ns) == 1
    assert "http:// or https://" in capsys.readouterr().out

    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok":true}'

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        return Resp()

    import urllib.request
    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        ns2 = SimpleNamespace(url="http://127.0.0.1:8080", token="a/b?c",
                              timeout=1, api_key=None)
        assert cmd.run(ns2) == 0
    finally:
        urllib.request.urlopen = orig
    assert seen["url"].endswith("/v1/confirm/a%2Fb%3Fc")


def test_browser_rows_rejects_non_http_urls():
    from neuralosd import websources
    with pytest.raises(SystemExit):
        websources.browser_rows("file:///etc/passwd", runner=lambda *a: "")
    with pytest.raises(SystemExit):
        websources.browser_session_op(session="s", op="open",
                                      url="javascript:alert(1)",
                                      runner=lambda *a: "")


def test_online_read_jsonl_keeps_newest_bounded_rows(tmp_path):
    from neuralosd.online_eval import read_jsonl
    p = tmp_path / "a.jsonl"
    p.write_text("\n".join(json.dumps({"ts": i}) for i in range(10)) + "\n"
                 + "{bad\n", encoding="utf-8")
    rows, malformed = read_jsonl(str(p), max_rows=3)
    assert [r["ts"] for r in rows] == [7, 8, 9]
    assert malformed == 1


def test_judge_rejects_non_finite_rubric_values():
    from neuralosd import judge
    with pytest.raises(judge.JudgeError):
        judge.validate_rubric([{"id": "a", "description": "a",
                                "weight": float("inf")}])
    with pytest.raises(judge.JudgeError):
        judge.validate_rubric([{"id": "a", "description": "a",
                                "min": 0, "max": float("nan")}])
